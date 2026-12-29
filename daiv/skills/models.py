from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, ClassVar, NamedTuple, Self

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Count, Max, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from django_extensions.db.models import TimeStampedModel

from core.model_choice import ModelChoice
from core.models import THINKING_OFF, THINKING_OFF_LABEL, LoadStatus, ThinkingLevelChoices
from skills.constants import INVOKED_SKILL_NAME_RE, PLAN_SKILL, SKILL_NAME_RE

if TYPE_CHECKING:
    from collections.abc import Iterable

    from accounts.models import User
    from skills.catalog import CatalogSkill


class SkillScope(models.TextChoices):
    """Whose an uploaded skill is: the admins' together, loaded in every run, or one person's, loaded in theirs."""

    GLOBAL = "global", _("Global")
    USER = "user", _("Personal")


class SkillVersion(NamedTuple):
    """An uploaded skill as someone saw it: its row, and the files it had then."""

    skill_id: int
    archive_digest: str


class SkillQuerySet(models.QuerySet["Skill"]):
    def shared(self) -> Self:
        """The skills stored for everyone."""
        return self.filter(scope=SkillScope.GLOBAL)

    def of_owner(self, user: User, scope: SkillScope) -> Self:
        """The skills of one owner: of the admins as one group for ``GLOBAL``, else ``user``'s own."""
        return self.shared() if scope == SkillScope.GLOBAL else self.filter(scope=scope, user=user)

    def available_to(self, user_id: int | None) -> Self:
        """The skills stored for everyone, and person ``user_id``'s own; ``None`` is nobody."""
        shared = Q(scope=SkillScope.GLOBAL)
        return self.filter(shared if user_id is None else shared | Q(scope=SkillScope.USER, user_id=user_id))

    def visible_to(self, user: User) -> Self:
        """What ``user`` may open: an admin, every skill; a member, the shared ones and their own."""
        return self if user.is_admin else self.available_to(user.pk)

    def visible_get(self, user: User, pk: int) -> Skill:
        """Skill ``pk`` for reading. One ``user`` may not see answers as not found, so nobody can probe for it."""
        return get_object_or_404(self.visible_to(user).select_related("user", "uploaded_by"), pk=pk)

    def owned_get(self, user: User, pk: int) -> Skill:
        """Skill ``pk`` for an owner's action. One ``user`` sees without owning it is refused, not hidden."""
        skill = self.visible_get(user, pk)
        if not skill.is_owned_by(user):
            raise PermissionDenied("Only the skill's owner can change it")
        return skill


class SkillManager(models.Manager.from_queryset(SkillQuerySet)):  # ty: ignore[unsupported-base]
    pass


class Skill(TimeStampedModel):
    """An uploaded skill. Its files are the ZIP ``archive_digest`` names (:class:`skills.storage.SkillArchive`).

    A global skill belongs to the admins as one group: it has no ``user``, and outlives the admin who uploaded it. A
    personal one belongs to its ``user``, and has no ``uploaded_by``. ``model`` and ``thinking_level`` are a personal
    one's; a global one takes the site entry of its name. The manager is unfiltered, so that a personal skill's files
    count as held.
    """

    scope = models.CharField(_("scope"), max_length=10, choices=SkillScope.choices, default=SkillScope.GLOBAL)
    user = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, related_name="skills"
    )
    uploaded_by = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="uploaded_skills"
    )
    name = models.SlugField(_("name"), max_length=80, validators=[RegexValidator(regex=SKILL_NAME_RE)])
    description = models.CharField(_("description"), max_length=1024, blank=True, default="")
    summary = models.TextField(_("summary"), blank=True, default="")
    status = models.CharField(
        _("status"),
        max_length=10,
        choices=[(status.value, status.label) for status in (LoadStatus.ACTIVE, LoadStatus.DISABLED)],
        default=LoadStatus.ACTIVE,
    )
    archive_digest = models.CharField(_("archive digest"), max_length=96, blank=True, default="")
    size_bytes = models.PositiveIntegerField(_("size (bytes)"))
    file_count = models.PositiveIntegerField(_("file count"))
    uploaded_at = models.DateTimeField(_("uploaded at"), default=timezone.now)
    # A database default: while a deploy rolls out, the version before it still inserts rows without them.
    model = models.CharField(_("model"), max_length=255, blank=True, default="", db_default="")
    thinking_level = models.CharField(
        _("thinking level"),
        max_length=20,
        blank=True,
        default="",
        db_default="",
        choices=[*ThinkingLevelChoices.choices, (THINKING_OFF, THINKING_OFF_LABEL)],
    )

    objects: ClassVar[SkillManager] = SkillManager()

    class Meta:
        ordering = ["name"]
        verbose_name = _("skill")
        verbose_name_plural = _("skills")
        constraints = [
            models.UniqueConstraint(
                fields=["name"], condition=Q(scope=SkillScope.GLOBAL), name="skill_global_name_unique"
            ),
            models.UniqueConstraint(fields=["user", "name"], name="skill_user_name_unique"),
            models.CheckConstraint(
                condition=Q(scope=SkillScope.GLOBAL, user__isnull=True) | Q(scope=SkillScope.USER, user__isnull=False),
                name="skill_scope_user_shape",
            ),
            models.CheckConstraint(
                condition=Q(status__in=[LoadStatus.ACTIVE, LoadStatus.DISABLED]), name="skill_status_valid"
            ),
            models.CheckConstraint(
                condition=Q(scope=SkillScope.USER) | Q(model="", thinking_level=""), name="skill_global_has_no_model"
            ),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def version(self) -> SkillVersion:
        return SkillVersion(self.pk, self.archive_digest)

    @property
    def choice(self) -> ModelChoice:
        return ModelChoice(self.model, self.thinking_level)

    def is_owned_by(self, user: User) -> bool:
        """Whether ``user`` may replace, download or delete it."""
        return user.is_admin if self.scope == SkillScope.GLOBAL else self.user_id == user.pk


class DisabledBuiltinSkill(TimeStampedModel):
    """A built-in skill an admin disabled for everyone. One without a row is Active, so a new one starts Active."""

    name = models.CharField(_("name"), max_length=255, unique=True)
    disabled_by = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        verbose_name = _("disabled built-in skill")
        verbose_name_plural = _("disabled built-in skills")
        constraints = [models.CheckConstraint(condition=~Q(name=PLAN_SKILL), name="skill_plan_always_on")]

    def __str__(self) -> str:
        return self.name


class SkillInvocationQuerySet(models.QuerySet["SkillInvocation"]):
    """Which uses are a skill's: those that name its row, or, for one without a row, those of its name and source."""

    def of(self, *skills: CatalogSkill) -> Self:
        return self.filter(
            Q(skill_id__in=[skill.skill_id for skill in skills if skill.skill_id is not None])
            | Q(source=SkillInvocation.Source.BUILTIN, name__in=[skill.name for skill in skills if not skill.skill_id])
        )

    def counts(self, skills: Iterable[CatalogSkill]) -> dict[int | str, int]:
        """How many uses each of ``skills`` has, by its row, or by its name when it has none."""
        rows = self.of(*skills).values_list("skill_id", "name").annotate(count=Count("id"))
        return {name if skill_id is None else skill_id: count for skill_id, name, count in rows}

    def of_plugin(self, plugin_id: int, name: str) -> Self:
        """The uses of an installed plugin's skill or command, by its full name."""
        return self.filter(plugin_id=plugin_id, name=name)

    def plugin_counts(self, plugin_id: int) -> dict[str, int]:
        """How many uses each skill and command of an installed plugin has, by its full name."""
        rows = self.filter(plugin_id=plugin_id).order_by().values_list("name").annotate(count=Count("id"))
        return dict(rows)

    def last_without_plugin(self, name: str, since: datetime) -> datetime | None:
        """When a plugin's skill ``name`` was last used after ``since`` without a record of whose plugin it was."""
        uses = self.filter(name=name, source=SkillInvocation.Source.PLUGIN, plugin_id__isnull=True, created__gt=since)
        return uses.aggregate(last=Max("created"))["last"]

    def plugin_calls(self) -> dict[tuple[str, str], int]:
        """The installed plugin each recorded call used, by the skill's full name and the call's id."""
        calls = self.filter(tool_call_id__isnull=False).order_by("created")
        # The latest use of an id decides, also when it names no plugin: some models number their calls anew.
        latest = {(name, call_id): pk for name, call_id, pk in calls.values_list("name", "tool_call_id", "plugin_id")}
        return {call: pk for call, pk in latest.items() if pk is not None}

    def page_addresses(self, viewer: User) -> dict[tuple[str, str], dict[str, int | str] | None]:
        """What the URLs of the page of each use's skill take, by the use's name and call id, empty when it has none;
        ``None`` when ``viewer`` can open no such page. A use without a call id is of the shared skill of its name."""
        source_of = SkillInvocation.Source
        # The name is part of the key: some models number their calls anew in every reply.
        uses = {
            (name, call_id or ""): (source, skill_id)
            for name, call_id, source, skill_id in self.order_by("created").values_list(
                "name", "tool_call_id", "source", "skill_id"
            )
        }
        ids = {skill_id for _, skill_id in uses.values() if skill_id is not None}
        names = {name for (name, call_id), (source, _) in uses.items() if not call_id and source == source_of.GLOBAL}
        visible: set[int] = set()
        shared: dict[str, int] = {}
        if ids or names:
            stored = Skill.objects.visible_to(viewer).filter(Q(pk__in=ids) | Q(name__in=names, scope=SkillScope.GLOBAL))
            for pk, name, scope in stored.values_list("pk", "name", "scope"):
                visible.add(pk)
                if scope == SkillScope.GLOBAL:
                    shared[name] = pk

        addresses: dict[tuple[str, str], dict[str, int | str] | None] = {}
        for (name, call_id), (source, skill_id) in uses.items():
            address: dict[str, int | str] | None = None
            if source == source_of.BUILTIN:
                address = {"name": name}
            elif call_id and skill_id in visible:
                address = {"pk": skill_id}
            elif not call_id and source == source_of.GLOBAL and name in shared:
                address = {"pk": shared[name]}
            addresses[name, call_id] = address
        return addresses


class SkillInvocationManager(models.Manager.from_queryset(SkillInvocationQuerySet)):  # ty: ignore[unsupported-base]
    pass


class SkillInvocation(TimeStampedModel):
    """One row per skill invocation by the agent.

    Persisted by ``SkillsMiddleware._skill_tool_generator`` after a skill is
    resolved and its body downloaded — i.e. when the agent commits to running
    the skill. Powers the counts and the Usage tab of the Skills pages.
    """

    class Source(models.TextChoices):
        BUILTIN = "builtin", pgettext_lazy("skill", "Built-in")
        GLOBAL = "global", _("Custom global")
        REPO = "repo", _("Per-repo")
        PLUGIN = "plugin", pgettext_lazy("skill", "Plugin")
        PERSONAL = "personal", pgettext_lazy("skill", "Personal")
        MOUNTED = "mounted", pgettext_lazy("skill", "Mounted")

    name = models.CharField(_("name"), max_length=512, validators=[RegexValidator(regex=INVOKED_SKILL_NAME_RE)])
    source = models.CharField(_("source"), max_length=16, choices=Source.choices)
    repo_slug = models.CharField(_("repository"), max_length=255)
    thread_id = models.UUIDField(_("thread id"))
    # Without an index of its own: (skill, -created) serves its lookups.
    skill = models.ForeignKey(
        Skill, on_delete=models.SET_NULL, null=True, blank=True, related_name="invocations", db_index=False
    )
    # Plain ids: this app may not depend on ``sessions`` or ``plugins``.
    run_id = models.UUIDField(_("run id"), null=True, blank=True)
    tool_call_id = models.CharField(_("tool call id"), max_length=255, null=True, blank=True)  # noqa: DJ001
    plugin_id = models.BigIntegerField(_("plugin id"), null=True, blank=True)

    objects: ClassVar[SkillInvocationManager] = SkillInvocationManager()

    class Meta:
        # (name, source, -created) and (skill, -created) serve the Skills pages' counts and Usage tab; thread_id, a
        # session transcript's skill links.
        indexes = [
            models.Index(fields=["name", "source", "-created"]),
            models.Index(fields=["thread_id"]),
            models.Index(fields=["skill", "-created"], name="skillinvocation_skill_idx"),
            models.Index(
                fields=["plugin_id", "name", "-created"],
                condition=Q(plugin_id__isnull=False),
                name="skillinvocation_plugin_idx",
            ),
        ]
        constraints = [models.CheckConstraint(condition=Q(repo_slug__gt=""), name="skillinvocation_repo_slug_nonempty")]

    @classmethod
    def recent(cls) -> SkillInvocationQuerySet:
        """The invocations of today and the 29 days before it."""
        first = timezone.localdate() - timedelta(days=29)
        # A range on ``created`` itself, which the indexes serve; ``created__date`` cannot.
        return cls.objects.filter(created__gte=timezone.make_aware(datetime.combine(first, time.min)))

    def __str__(self) -> str:
        return f"{self.name} ({self.source}) @ {self.created:%Y-%m-%d %H:%M}"
