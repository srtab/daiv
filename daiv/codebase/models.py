import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Self

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from django_extensions.db.models import TimeStampedModel

from codebase.base import AUTHOR_MAX_LENGTH, HistoryState, RepoAccessLevel
from codebase.conf import settings as codebase_settings
from codebase.exceptions import RepositoryNotCataloguedError, SubscriptionRefusedError

if TYPE_CHECKING:
    from accounts.models import User


class PlatformType(models.TextChoices):
    GITLAB = "gitlab", _("GitLab")
    GITHUB = "github", _("GitHub")


# Access tiers have a single source of truth: ``RepoAccessLevel`` in ``codebase.base`` (used by
# the clients, the sync task and the authorization service). The DB field derives its choices
# from it so the two can never silently drift; a new tier without a label here fails loudly.
_ACCESS_LEVEL_LABELS = {RepoAccessLevel.READ: _("Read"), RepoAccessLevel.WRITE: _("Write")}
ACCESS_LEVEL_CHOICES = [(level.value, _ACCESS_LEVEL_LABELS[level]) for level in RepoAccessLevel]

LANGUAGE_MATCH_MIN_SHARE = 10.0


def language_entry(languages: dict[str, float], language: str) -> tuple[str, float] | None:
    """The stored ``(name, share)`` for ``language``, matched case-insensitively."""
    wanted = language.casefold()
    return next(((name, share) for name, share in languages.items() if name.casefold() == wanted), None)


def matches_language(languages: dict[str, float], language: str) -> bool:
    entry = language_entry(languages, language)
    return entry is not None and entry[1] >= LANGUAGE_MATCH_MIN_SHARE


def matched_languages(languages: dict[str, float]) -> list[str]:
    return [name for name, share in languages.items() if share >= LANGUAGE_MATCH_MIN_SHARE]


class MergeMetricQuerySet(models.QuerySet):
    def visible_to(self, user: User) -> MergeMetricQuerySet:
        """Merges on the repositories ``user`` can read; an admin reads them all. SYNC ONLY."""
        if user.is_admin:
            return self.all()
        from codebase.authorization import viewable_repo_ids_subquery

        return self.filter(repo_id__in=viewable_repo_ids_subquery(user))


class MergeMetric(TimeStampedModel):
    """
    Tracks merge metrics for MRs/PRs merged into default branches.

    Records lines added/removed, files changed, and split DAIV/human attribution
    based on per-commit author analysis. Used to measure DAIV's impact on codebases
    and track code velocity over time.

    Note: an MR with no DAIV commit takes its human lines from the MR-level diff stats, so the
    split matches the totals. Otherwise ``daiv_lines_added + human_lines_added`` may not equal
    ``lines_added`` because MR-level diff stats and per-commit stats come from different API
    endpoints that can disagree (e.g. after squash merges or rebases). Commit counts and the split
    cover the first 100 commits on GitLab and 250 on GitHub. When one API call fails, the split
    attribution fields may be zero while totals are populated, or vice versa.
    """

    repo_id = models.CharField(_("repository ID"), max_length=255, db_index=True)
    merge_request_iid = models.PositiveIntegerField(_("merge request IID"))
    title = models.CharField(_("title"), max_length=512, blank=True)
    lines_added = models.PositiveIntegerField(_("lines added"), default=0)
    lines_removed = models.PositiveIntegerField(_("lines removed"), default=0)
    files_changed = models.PositiveIntegerField(_("files changed"), default=0)
    daiv_lines_added = models.PositiveIntegerField(_("DAIV lines added"), default=0)
    daiv_lines_removed = models.PositiveIntegerField(_("DAIV lines removed"), default=0)
    human_lines_added = models.PositiveIntegerField(_("human lines added"), default=0)
    human_lines_removed = models.PositiveIntegerField(_("human lines removed"), default=0)
    total_commits = models.PositiveIntegerField(_("total commits"), default=0)
    daiv_commits = models.PositiveIntegerField(_("DAIV commits"), default=0)
    merged_at = models.DateTimeField(_("merged at"))
    target_branch = models.CharField(_("target branch"), max_length=255)
    source_branch = models.CharField(_("source branch"), max_length=255)
    platform = models.CharField(_("platform"), max_length=10, choices=PlatformType.choices)

    objects = MergeMetricQuerySet.as_manager()

    class Meta:
        verbose_name = _("Merge Metric")
        verbose_name_plural = _("Merge Metrics")
        unique_together = [("repo_id", "merge_request_iid", "platform")]
        indexes = [models.Index(fields=["repo_id", "merged_at"]), models.Index(fields=["merged_at"])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(daiv_commits__lte=models.F("total_commits")), name="daiv_lte_total_commits"
            )
        ]

    def __str__(self) -> str:
        return f"{self.repo_id}!{self.merge_request_iid} ({self.daiv_commits}/{self.total_commits} DAIV)"

    def save(self, *args, **kwargs) -> None:
        if self.title and len(self.title) > 512:
            self.title = self.title[:512]
        super().save(*args, **kwargs)


def _hard_ttl_cutoff():
    """Cutoff for the hard-TTL freshness window shared by RepositoryAccess and RepositoryCatalog:
    a synced row is trusted only while ``synced_at >= _hard_ttl_cutoff()``."""
    return timezone.now() - timedelta(hours=codebase_settings.REPO_ACCESS_HARD_TTL_HOURS)


class RepositoryAccessQuerySet(models.QuerySet):
    """Freshness helpers so the hard-TTL invariant lives on the model, not in each caller.

    Authorization trusts a row only while it is ``fresh()``; the sync task prunes ``stale()``
    rows. Both derive the cutoff from the single ``REPO_ACCESS_HARD_TTL_HOURS`` setting, so no
    consumer can accidentally omit or diverge on the freshness window.
    """

    @staticmethod
    def _cutoff():
        return _hard_ttl_cutoff()

    def fresh(self):
        """Rows synced within the hard TTL — still trusted for authorization decisions."""
        return self.filter(synced_at__gte=self._cutoff())

    def stale(self):
        """Rows aged past the hard TTL — they grant no access and are pruned by the sync task."""
        return self.filter(synced_at__lt=self._cutoff())


class RepositoryAccess(models.Model):
    """
    Mirror of a platform user's effective access to a repository.

    Populated by the periodic sync task (one member-list call per bot-visible repo).
    Keyed by platform identity — rows exist for every member of every bot-visible repo,
    including platform users with no DAIV account, so a first OAuth login needs no sync.
    Absence of a row means no access — as does a row older than the hard TTL, which
    authorization treats as expired (see ``RepositoryAccessQuerySet.fresh``).
    """

    provider = models.CharField(_("provider"), max_length=10, choices=PlatformType.choices)
    uid = models.CharField(_("platform user ID"), max_length=191)
    username = models.CharField(_("platform username"), max_length=255, blank=True)
    repo_id = models.CharField(_("repository ID"), max_length=255)
    access_level = models.CharField(_("access level"), max_length=10, choices=ACCESS_LEVEL_CHOICES)
    synced_at = models.DateTimeField(_("synced at"))

    objects = RepositoryAccessQuerySet.as_manager()

    class Meta:
        verbose_name = _("Repository Access")
        verbose_name_plural = _("Repository Accesses")
        constraints = [models.UniqueConstraint(fields=["provider", "uid", "repo_id"], name="repo_access_unique")]
        indexes = [models.Index(fields=["provider", "uid"]), models.Index(fields=["provider", "repo_id"])]

    def __str__(self) -> str:
        return f"{self.provider}:{self.uid} -> {self.repo_id} ({self.access_level})"


class RepositoryAccessSyncState(models.Model):
    """Singleton bookkeeping row for the access sync's liveness and observability.

    Tracks scheduler liveness (``last_started_at``, which drives the backstop enqueue) and the
    last fully clean run (``last_success_at`` / ``status``, observability only). It does NOT gate
    access: the hard-TTL access decision is per-row (see ``RepositoryAccessQuerySet.fresh``).
    """

    SINGLETON_PK = 1

    class Status(models.TextChoices):
        NEVER = "never", _("Never synced")
        OK = "ok", _("OK")
        FAILED = "failed", _("Failed")

    last_started_at = models.DateTimeField(_("last started at"), null=True, blank=True)
    last_success_at = models.DateTimeField(_("last success at"), null=True, blank=True)
    status = models.CharField(_("status"), max_length=10, choices=Status.choices, default=Status.NEVER)

    class Meta:
        verbose_name = _("Repository Access Sync State")
        verbose_name_plural = _("Repository Access Sync States")

    def __str__(self) -> str:
        return f"repository access sync: {self.status} (last success: {self.last_success_at})"


class RepositoryCatalogQuerySet(models.QuerySet):
    """Freshness helper mirroring RepositoryAccess: only rows synced within the hard TTL are
    trusted, so a dead sync eventually stops surfacing a stale catalog."""

    def fresh(self):
        return self.filter(synced_at__gte=_hard_ttl_cutoff())


class RepositoryCatalog(models.Model):
    """Local mirror of the bot-visible repository catalog.

    Upserted by the access sync (which already lists the universe each cycle). Repository
    *listings* (pickers, search, MCP) are served from here as local DB joins instead of live
    platform fetches. What a person may *view* is still gated by ``RepositoryAccess``; this table
    supplies repo metadata and the admin-visible universe, which is also where admins may run
    (``codebase.authorization.runnable_repo_ids``). Its fresh rows bound service accounts: one
    reaches a repository on its ``ServiceAccountRepository`` list only while a fresh row holds it.
    """

    provider = models.CharField(_("provider"), max_length=10, choices=PlatformType.choices)
    slug = models.CharField(_("repository slug"), max_length=255)
    name = models.CharField(_("name"), max_length=255, blank=True)
    default_branch = models.CharField(_("default branch"), max_length=255, blank=True)
    html_url = models.CharField(_("HTML URL"), max_length=512, blank=True)
    topics = models.JSONField(_("topics"), default=list, blank=True)
    languages = models.JSONField(_("languages"), default=dict, blank=True)
    activity_at = models.DateTimeField(_("last activity at"), null=True, blank=True)
    languages_synced_at = models.DateTimeField(_("languages synced at"), null=True, blank=True)
    languages_activity_at = models.DateTimeField(_("languages activity at"), null=True, blank=True)
    synced_at = models.DateTimeField(_("synced at"))

    objects = RepositoryCatalogQuerySet.as_manager()

    class Meta:
        verbose_name = _("Repository Catalog")
        verbose_name_plural = _("Repository Catalog")
        # The unique constraint's backing index already serves the ``provider`` + ``slug`` lookups
        # (equality and the ``provider``-prefixed ``slug__in``/``icontains`` scans), so no separate
        # index is declared — unlike ``RepositoryAccess``, whose indexes cover different prefixes
        # than its unique key.
        constraints = [models.UniqueConstraint(fields=["provider", "slug"], name="repo_catalog_unique")]

    def __str__(self) -> str:
        return f"{self.provider}:{self.slug}"

    @property
    def primary_language(self) -> str:
        return max(self.languages, key=self.languages.__getitem__, default="")

    def language_label(self, language: str = "") -> str:
        """``"Python 41%"`` when ``language`` matches, else the primary language."""
        entry = language_entry(self.languages, language) if language else None
        if entry and entry[1] >= LANGUAGE_MATCH_MIN_SHARE:
            return f"{entry[0]} {round(entry[1])}%"
        return self.primary_language

    def needs_languages_refresh(self, activity_at: datetime | None) -> bool:
        """Whether the platform reports activity since the languages were last fetched (or never were)."""
        return self.languages_synced_at is None or activity_at != self.languages_activity_at


class ServiceAccountRepositoryQuerySet(models.QuerySet):
    def on_platform(self) -> ServiceAccountRepositoryQuerySet:
        """Rows for the git platform DAIV is connected to; rows for the other one count nowhere."""
        return self.filter(provider=codebase_settings.CLIENT.value)

    def listed_for(self, account: User) -> ServiceAccountRepositoryQuerySet:
        return self.on_platform().filter(service_account=account)


class ServiceAccountRepositoryManager(models.Manager.from_queryset(ServiceAccountRepositoryQuerySet)):  # ty: ignore[unsupported-base]
    def add(self, account: User, repo_id: str) -> ServiceAccountRepository:
        """List ``repo_id`` on ``account``; listing it again keeps the one row.

        Raises:
            RepositoryNotCataloguedError: no fresh catalog row on the connected platform holds ``repo_id``.
        """
        provider = codebase_settings.CLIENT.value
        if not RepositoryCatalog.objects.fresh().filter(provider=provider, slug=repo_id).exists():  # ty: ignore[missing-attribute]
            raise RepositoryNotCataloguedError(repo_id)
        row, _created = self.get_or_create(service_account=account, provider=provider, repo_id=repo_id)
        return row

    def remove(self, account: User, repo_id: str) -> None:
        self.listed_for(account).filter(repo_id=repo_id).delete()


class ServiceAccountRepository(models.Model):
    """A repository an admin listed on a service account: the most the account may reach, within the fresh catalog
    (``codebase.authorization``).

    ``repo_id`` is a slug, not a key to ``RepositoryCatalog``, so a catalog row that drops out for a sync cycle leaves
    the list as it was. Its ``subscribers`` are the people who hear the account's runs on it, while they can read it.
    """

    service_account = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="listed_repositories"
    )
    provider = models.CharField(_("provider"), max_length=10, choices=PlatformType.choices)
    repo_id = models.CharField(_("repository ID"), max_length=255)
    created_at = models.DateTimeField(_("created at"), auto_now_add=True)
    subscribers = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="service_account_subscriptions",
        blank=True,
        verbose_name=_("subscribers"),
    )

    objects = ServiceAccountRepositoryManager()

    class Meta:
        verbose_name = _("Service Account Repository")
        verbose_name_plural = _("Service Account Repositories")
        constraints = [
            models.UniqueConstraint(
                fields=["service_account", "provider", "repo_id"], name="service_account_repository_unique"
            )
        ]
        indexes = [models.Index(fields=["provider", "repo_id"])]

    def __str__(self) -> str:
        return f"{self.service_account_id} -> {self.provider}:{self.repo_id}"

    def subscribe(self, user: User) -> None:
        """Subscribe ``user``; subscribing them again keeps the one subscription. A subscription grants no view, and
        stays while its person is inactive or can't read the repository.

        Raises:
            SubscriptionRefusedError: ``user`` is a service account, is inactive or can't read the repository.
        """
        from codebase.authorization import can_view

        if user.is_service_account:
            raise SubscriptionRefusedError(SubscriptionRefusedError.SERVICE_ACCOUNT)
        if not user.is_active:
            raise SubscriptionRefusedError(SubscriptionRefusedError.INACTIVE)
        if not can_view(user, self.repo_id):
            raise SubscriptionRefusedError(SubscriptionRefusedError.UNREADABLE)
        self.subscribers.add(user)

    def unsubscribe(self, user_id: int) -> None:
        self.subscribers.remove(user_id)


HISTORY_WEEKS_BEFORE_START = 52
MAX_AUTHORSHIP_FAILURES = 5


class MergeHistoryState(models.Model):
    """Singleton row of the merge history sync (``codebase.merge_history``): DAIV's start on the instance, and how far
    the list of the bot user's merge requests was read.

    A full listing starts again every day, to find older merge requests in a repository the bot user was just given.
    """

    SINGLETON_PK = 1

    daiv_start = models.DateTimeField(
        _("DAIV's start"), null=True, blank=True, help_text=_("When the bot user opened its first merge request.")
    )
    listed_since = models.DateTimeField(_("listing began at"), null=True, blank=True)
    listed_at = models.DateTimeField(
        _("listing finished at"), null=True, blank=True, help_text=_("Empty while the full listing runs.")
    )
    listed_through = models.DateTimeField(
        _("listed through"), null=True, blank=True, help_text=_("When the last merge request listed was opened.")
    )
    ever_listed = models.BooleanField(_("ever listed"), default=False)
    reached_at = models.DateTimeField(
        _("reached at"), null=True, blank=True, help_text=_("When the git platform last answered the sync.")
    )

    class Meta:
        verbose_name = _("Merge History State")
        verbose_name_plural = _("Merge History States")

    def __str__(self) -> str:
        return f"merge history: DAIV started {self.daiv_start}, listed through {self.listed_through}"

    @classmethod
    def load(cls) -> MergeHistoryState:
        return cls.objects.get_or_create(pk=cls.SINGLETON_PK)[0]

    @property
    def history_since(self) -> datetime | None:
        """The Monday 52 weeks before the week of DAIV's start, in the instance's time zone."""
        if self.daiv_start is None:
            return None
        return self.week_start(self.daiv_start, weeks=-HISTORY_WEEKS_BEFORE_START)

    @staticmethod
    def week_start(moment: datetime, *, weeks: int = 0) -> datetime:
        """The Monday of the week of ``moment``, ``weeks`` later, in the instance's time zone."""
        zone = timezone.get_current_timezone()
        day = timezone.localdate(moment)
        monday = day - timedelta(days=day.weekday()) + timedelta(weeks=weeks)
        return datetime(monday.year, monday.month, monday.day, tzinfo=zone)


class MergeHistorySyncQuerySet(models.QuerySet):
    def on_platform(self) -> MergeHistorySyncQuerySet:
        return self.filter(provider=codebase_settings.CLIENT.value)

    def complete(self) -> MergeHistorySyncQuerySet:
        """The reachable repositories whose merge requests are all fetched and whose commits are read, or were tried
        often enough."""
        missing = HistoryMergeRequest.objects.missing_commits(MergeHistoryState.load().daiv_start)  # ty: ignore[missing-attribute]
        return self.filter(
            ~models.Exists(missing.filter(sync=models.OuterRef("pk"))),
            backfilled_at__isnull=False,
            unreachable_since__isnull=True,
        )


class MergeHistorySyncManager(models.Manager.from_queryset(MergeHistorySyncQuerySet)):  # ty: ignore[unsupported-base]
    def track(self, repo_id: str) -> MergeHistorySync:
        """Have the sync fetch the merge history of ``repo_id``; tracking it again changes nothing."""
        return self.get_or_create(provider=codebase_settings.CLIENT.value, repo_id=repo_id)[0]


class MergeHistorySync(models.Model):
    """A repository DAIV worked in, whose merge requests ``codebase.merge_history`` mirrors, and how far it got."""

    PLACEHOLDER_PREFIX = "id:"

    provider = models.CharField(_("provider"), max_length=10, choices=PlatformType.choices)
    platform_id = models.PositiveBigIntegerField(_("platform repository ID"), null=True, blank=True)
    repo_id = models.CharField(_("repository ID"), max_length=255)
    former_repo_ids = models.JSONField(_("former repository IDs"), default=list, blank=True)
    history_since = models.DateTimeField(_("history since"), null=True, blank=True)
    updated_through = models.DateTimeField(_("updated through"), null=True, blank=True)
    resume = models.TextField(_("resume position"), blank=True, default="")
    backfilled_at = models.DateTimeField(_("backfilled at"), null=True, blank=True)
    synced_at = models.DateTimeField(_("synced at"), null=True, blank=True)
    due_at = models.DateTimeField(_("due at"), default=timezone.now, db_index=True)
    unreachable_since = models.DateTimeField(_("unreachable since"), null=True, blank=True)
    counted_branches = models.JSONField(_("counted branches"), default=list, blank=True)

    objects = MergeHistorySyncManager()

    class Meta:
        verbose_name = _("Merge History Sync")
        verbose_name_plural = _("Merge History Syncs")
        constraints = [
            models.UniqueConstraint(fields=["provider", "platform_id"], name="merge_history_sync_platform_id"),
            models.UniqueConstraint(fields=["provider", "repo_id"], name="merge_history_sync_repo_id"),
        ]

    def __str__(self) -> str:
        return f"{self.provider}:{self.repo_id}"

    def move_to(self, repo_id: str) -> None:
        """Take the path ``repo_id``, keeping the one it replaces among the former ones; the caller saves."""
        self.remember(self.repo_id)
        self.repo_id = repo_id
        self.former_repo_ids = [path for path in self.former_repo_ids if path != repo_id]

    def remember(self, repo_id: str) -> None:
        """Keep ``repo_id`` among the former paths, and count the branches merged into under it now, since another
        repository can take the path later; the caller saves."""
        if not repo_id.startswith(self.PLACEHOLDER_PREFIX) and repo_id not in self.former_repo_ids:
            self.former_repo_ids = [*self.former_repo_ids, repo_id]
            self._count(self._merged_into(repo_id))

    def count_branches(self, default_branch: str) -> None:
        """Add today's default branch, and the earlier ones the merge metrics know, to the branches that count; the
        caller saves."""
        self._count({default_branch, *self._merged_into(self.repo_id)})

    def _merged_into(self, repo_id: str) -> set[str]:
        metrics = MergeMetric.objects.filter(platform=self.provider, repo_id=repo_id)
        return set(metrics.order_by().values_list("target_branch", flat=True).distinct())

    def _count(self, branches: set[str]) -> None:
        found = branches - {"", *self.counted_branches}
        self.counted_branches = [*self.counted_branches, *sorted(found)]


class PlatformAccountQuerySet(models.QuerySet):
    AUTOMATED = models.Q(automated_override=True) | (models.Q(automated_override=None) & ~models.Q(detected_reason=""))

    def on_platform(self) -> PlatformAccountQuerySet:
        return self.filter(provider=codebase_settings.CLIENT.value)

    def platform_accounts(self) -> PlatformAccountQuerySet:
        """Without the commit authors for whom the platform names no account."""
        return self.exclude(uid__startswith=PlatformAccount.AUTHOR_PREFIX)

    def removed(self) -> PlatformAccountQuerySet:
        """The people an operator removed, in the order DAIV first stored them."""
        return self.filter(removed_at__isnull=False).order_by("pk")

    def correctable(self) -> PlatformAccountQuerySet:
        """The accounts and commit authors an administrator can correct: all but the bot user and removed people."""
        return self.on_platform().filter(is_bot_user=False, removed_at=None)

    def automated(self) -> PlatformAccountQuerySet:
        return self.filter(self.AUTOMATED, is_bot_user=False)

    def not_automated(self) -> PlatformAccountQuerySet:
        return self.exclude(self.AUTOMATED, is_bot_user=False)


class PlatformAccount(models.Model):
    """A git platform account that opened a merge request, was assigned one or committed to one, or a commit author the
    platform names no account for, whose ``uid`` starts with ``email:``.

    Whether it is automated is decided when read: an administrator's correction, else what DAIV detected.

    One removed on request (``codebase.removed_people``) keeps its row, without a name or an address.
    """

    AUTHOR_PREFIX = "email:"

    TOKEN_USER_RE = re.compile(r"(project|group)_\d+_bot(_?[0-9a-z]+)?")
    DEPENDENCY_BOTS = frozenset({
        "renovate",
        "renovate-bot",
        "renovatebot",
        "renovate bot",
        "renovate[bot]",
        "dependabot",
        "dependabot[bot]",
        "dependabot-preview[bot]",
        "depfu[bot]",
        "greenkeeper[bot]",
        "pyup-bot",
        "snyk-bot",
        "scala-steward",
    })

    class DetectedReason(models.TextChoices):
        TOKEN_USER = "token_user", _("It belongs to a project or group access token")  # noqa: S105
        PLATFORM_BOT = "platform_bot", _("The platform marks it as a bot")
        DEPENDENCY_BOT = "dependency_bot", _("Its username is a known dependency bot’s")

    provider = models.CharField(_("provider"), max_length=10, choices=PlatformType.choices)
    uid = models.CharField(_("platform user ID"), max_length=300)
    username = models.CharField(_("username"), max_length=AUTHOR_MAX_LENGTH, blank=True, default="")
    name = models.CharField(_("name"), max_length=AUTHOR_MAX_LENGTH, blank=True, default="")
    email = models.CharField(_("email"), max_length=AUTHOR_MAX_LENGTH, blank=True, default="")
    is_bot_user = models.BooleanField(_("is the bot user"), default=False)
    is_platform_bot = models.BooleanField(
        _("marked as a bot by the platform"),
        null=True,
        blank=True,
        help_text=_("Empty until DAIV has read it from the platform."),
    )
    detected_reason = models.CharField(
        _("detected reason"), max_length=16, choices=DetectedReason.choices, blank=True, default=""
    )
    automated_override = models.BooleanField(
        _("automated, says an administrator"), null=True, blank=True, help_text=_("Empty follows the detection.")
    )
    override_by = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("corrected by"),
    )
    override_at = models.DateTimeField(_("corrected at"), null=True, blank=True)
    removed_at = models.DateTimeField(
        _("removed at"), null=True, blank=True, help_text=_("When an operator removed the person from the history.")
    )
    address_codes = models.JSONField(
        _("address codes"),
        default=list,
        blank=True,
        help_text=_("What DAIV recognizes the commits of a removed person by."),
    )

    objects = PlatformAccountQuerySet.as_manager()

    class Meta:
        verbose_name = _("Platform Account")
        verbose_name_plural = _("Platform Accounts")
        constraints = [models.UniqueConstraint(fields=["provider", "uid"], name="platform_account_unique")]

    def __str__(self) -> str:
        return f"{self.provider} account {self.pk}"

    @classmethod
    def author_uid(cls, name: str, email: str) -> str:
        """The ``uid`` of a commit author the platform names no account for."""
        return f"{cls.AUTHOR_PREFIX}{email.lower() or name}"

    @classmethod
    def from_username(cls, provider: str, username: str) -> Self:
        """An unsaved account DAIV never read from the platform, with what its username tells about it."""
        account = cls(provider=provider, username=username, is_platform_bot=username.endswith("[bot]"))
        account.detect()
        return account

    @property
    def is_author(self) -> bool:
        """Whether this is a commit author the platform names no account for."""
        return self.uid.startswith(self.AUTHOR_PREFIX)

    @property
    def removed_marker(self) -> str:
        """What the commits of a removed person hold for an email address."""
        return f"removed:{self.pk}"

    @property
    def is_automated(self) -> bool:
        if self.is_bot_user:
            return False
        return bool(self.detected_reason) if self.automated_override is None else self.automated_override

    def detect(self) -> None:
        """Set ``detected_reason``, the first that fits; the caller saves."""
        username = self.name if self.is_author else self.username
        if self.is_bot_user:
            self.detected_reason = ""
        elif self.provider == PlatformType.GITLAB and not self.is_author and self.TOKEN_USER_RE.fullmatch(username):
            self.detected_reason = self.DetectedReason.TOKEN_USER
        elif self.is_platform_bot:
            self.detected_reason = self.DetectedReason.PLATFORM_BOT
        elif username.lower() in self.DEPENDENCY_BOTS:
            self.detected_reason = self.DetectedReason.DEPENDENCY_BOT
        else:
            self.detected_reason = ""

    def correct(self, *, automated: bool, by: User) -> None:
        """Store an administrator's choice; one that repeats the last keeps who made it and when."""
        if self.automated_override == automated:
            return
        self.automated_override = automated
        self.override_by = by
        self.override_at = timezone.now()
        with transaction.atomic():
            self.save(update_fields=["automated_override", "override_by", "override_at"])
            self._forget_answers()

    def _forget_answers(self) -> None:
        """Have this correction decide for the authorship whose answer a removal had settled."""
        from codebase.commit_authors import CommitAuthors

        settled = MergeRequestAuthorship.objects.of_provider(self.provider).exclude(counts_as_person=None)  # ty: ignore[missing-attribute]
        if rows := list(settled):
            authors = CommitAuthors()
            own = [row.pk for row in rows if authors.owner_of(row.name, row.email, row.account) == self]
            settled.filter(models.Q(pk__in=own) | models.Q(account=self)).update(counts_as_person=None)


class _ListHolds(models.Func):
    """Whether a JSON list holds a text."""

    function = "jsonb_exists"

    def as_sqlite(self, compiler, connection, **extra_context):
        template = "EXISTS (SELECT 1 FROM json_each(%(expressions)s)"
        return super().as_sql(compiler, connection, template=template, arg_joiner=") WHERE value = ", **extra_context)


class HistoryMergeRequestQuerySet(models.QuerySet):
    def missing_commits(self, daiv_start: datetime | None) -> HistoryMergeRequestQuerySet:
        """Those updated since DAIV's start whose commits are neither read nor given up on."""
        if daiv_start is None:
            return self.none()
        return self.filter(updated_at__gte=daiv_start, authorship_failures__lt=MAX_AUTHORSHIP_FAILURES).exclude(
            authorship_sha=models.F("head_sha")
        )

    def with_authorship(self, daiv_start: datetime) -> HistoryMergeRequestQuerySet:
        """Annotate ``with_daiv``, whether the commits read hold DAIV's code, and ``unreadable``, whether DAIV gave up
        reading them."""
        is_read = models.Q(authorship_sha=models.F("head_sha"))
        by_daiv = MergeRequestAuthorship.objects.filter(merge_request=models.OuterRef("pk"), is_daiv=True)
        gave_up = models.Q(updated_at__gte=daiv_start, authorship_failures__gte=MAX_AUTHORSHIP_FAILURES)
        return self.annotate(
            with_daiv=models.ExpressionWrapper(is_read & models.Exists(by_daiv), output_field=models.BooleanField()),
            unreadable=models.ExpressionWrapper(gave_up & ~is_read, output_field=models.BooleanField()),
        )

    def into_counted_branch(self) -> HistoryMergeRequestQuerySet:
        """Those whose target is among their repository's ``counted_branches``; ``main`` and ``master`` count as one
        name."""

        def counts(branch: models.F | models.Value) -> models.Q:
            return models.Q(_ListHolds(models.F("sync__counted_branches"), branch, output_field=models.BooleanField()))

        names = ("main", "master")
        return self.filter(
            counts(models.F("target_branch"))
            | (models.Q(target_branch__in=names) & (counts(models.Value(names[0])) | counts(models.Value(names[1]))))
        )


class HistoryMergeRequest(models.Model):
    """A merge request as the git platform last gave it, whatever its state and target branch."""

    class State(models.TextChoices):
        OPEN = HistoryState.OPEN.value, pgettext_lazy("merge request state", "Open")
        MERGED = HistoryState.MERGED.value, _("Merged")
        CLOSED = HistoryState.CLOSED.value, _("Closed")

    sync = models.ForeignKey(MergeHistorySync, on_delete=models.CASCADE, related_name="merge_requests", db_index=False)
    iid = models.PositiveIntegerField(_("merge request IID"))
    state = models.CharField(_("state"), max_length=10, choices=State.choices)
    author = models.ForeignKey(
        PlatformAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="opened_merge_requests",
        db_index=False,
        verbose_name=_("author"),
        help_text=_("Empty when GitHub has deleted the account."),
    )
    assignee = models.ForeignKey(
        PlatformAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assigned_merge_requests",
        verbose_name=_("assignee"),
    )
    target_branch = models.CharField(_("target branch"), max_length=255)
    opened_at = models.DateTimeField(_("opened at"))
    merged_at = models.DateTimeField(_("merged at"), null=True, blank=True)
    closed_at = models.DateTimeField(_("closed at"), null=True, blank=True)
    updated_at = models.DateTimeField(_("updated at"))
    head_sha = models.CharField(_("latest commit"), max_length=64, blank=True, default="")
    authorship_sha = models.CharField(_("commits read at"), max_length=64, blank=True, default="")
    merge_commit_sha = models.CharField(_("merge commit"), max_length=64, blank=True, default="")
    squash_commit_sha = models.CharField(_("squash commit"), max_length=64, blank=True, default="")
    authorship_failures = models.PositiveSmallIntegerField(_("failed tries to read the commits"), default=0)

    objects = HistoryMergeRequestQuerySet.as_manager()

    class Meta:
        verbose_name = _("History Merge Request")
        verbose_name_plural = _("History Merge Requests")
        constraints = [models.UniqueConstraint(fields=["sync", "iid"], name="history_merge_request_unique")]
        indexes = [
            models.Index(fields=["sync", "merged_at"]),
            models.Index(fields=["merged_at"]),
            models.Index(fields=["author", "state"]),
        ]

    def __str__(self) -> str:
        return f"{self.sync_id}!{self.iid} ({self.state})"


class MergeRequestAuthorshipQuerySet(models.QuerySet):
    def of_provider(self, provider: str) -> MergeRequestAuthorshipQuerySet:
        """What the history of one platform holds, with the accounts."""
        return self.filter(merge_request__sync__provider=provider).select_related("account")


class MergeRequestAuthorship(models.Model):
    """What one commit author added to a merge request."""

    merge_request = models.ForeignKey(
        HistoryMergeRequest, on_delete=models.CASCADE, related_name="authorship", db_index=False
    )
    name = models.CharField(_("name"), max_length=AUTHOR_MAX_LENGTH, blank=True, default="")
    email = models.CharField(_("email"), max_length=AUTHOR_MAX_LENGTH, blank=True, default="")
    account = models.ForeignKey(
        PlatformAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="authorship",
        verbose_name=_("account"),
        help_text=_("Empty for the commits of the bot user."),
    )
    is_daiv = models.BooleanField(_("is DAIV"), default=False)
    commits = models.PositiveIntegerField(_("commits"))
    merge_commits = models.PositiveIntegerField(_("merge commits"), default=0)
    counts_as_person = models.BooleanField(
        _("counts as a person's"),
        null=True,
        blank=True,
        help_text=_("Set where removing a person would have changed the answer; empty works it out when read."),
    )

    objects = MergeRequestAuthorshipQuerySet.as_manager()

    class Meta:
        verbose_name = _("Merge Request Authorship")
        verbose_name_plural = _("Merge Request Authorships")
        constraints = [
            models.UniqueConstraint(fields=["merge_request", "name", "email"], name="merge_request_authorship_unique")
        ]

    def __str__(self) -> str:
        return f"{self.commits} commits in merge request {self.merge_request_id}"


class DaivCommit(models.Model):
    """A commit of DAIV's in a merge request. Its author time outlives a rebase, which changes the sha."""

    merge_request = models.ForeignKey(
        HistoryMergeRequest, on_delete=models.CASCADE, related_name="daiv_commits", db_index=False
    )
    sha = models.CharField(_("commit"), max_length=64)
    authored_at = models.DateTimeField(_("authored at"))

    class Meta:
        verbose_name = _("DAIV Commit")
        verbose_name_plural = _("DAIV Commits")
        constraints = [models.UniqueConstraint(fields=["merge_request", "sha"], name="daiv_commit_unique")]

    def __str__(self) -> str:
        return f"{self.sha[:8]} in merge request {self.merge_request_id}"
