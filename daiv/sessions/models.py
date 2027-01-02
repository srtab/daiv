from __future__ import annotations

import logging
import mimetypes
import uuid
from datetime import timedelta
from decimal import Decimal
from functools import reduce
from operator import or_
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from django_extensions.db.models import TimeStampedModel

from automation.agent.references import ExternalRef, refs_from_stored  # noqa: TC001
from core.constants import INTERRUPTED_MESSAGE
from core.models import ProviderFailureKind, ThinkingLevelChoices
from core.provider_failures import stored_failure_message
from sessions.artifacts import ArtifactKind, artifact_kind
from sessions.executor.result import parse_agent_result
from sessions.managers import (
    MergeRequestOwnershipManager,
    RunArtifactManager,
    RunManager,
    SessionManager,
    SpendRecordManager,
    ToolResultMediaManager,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from accounts.models import User
    from automation.agent.usage_tracking import LedgerEntry
    from sessions.executor.result import AgentResult

logger = logging.getLogger("daiv.sessions")

CHAT_PROMPT_MAX_LENGTH = 2000
RESULT_SUMMARY_MAX_CHARS = 2000
# The agent may still push a commit or open an MR while the row shows FAILED.
LINK_FAILED_PREFIX = "link_failed (agent task will run but its result cannot be captured)"

_INBOX_TRIGGER_LITERALS = [
    "chat",
    "mr_webhook",
    "api_job",
    "mcp_job",
    "delegation_resume",
    "pipeline_webhook",
    "submodule_merge",
]


class RunStatus(models.TextChoices):
    QUEUED = "QUEUED", _("Queued")
    READY = "READY", _("Pending")
    RUNNING = "RUNNING", _("Running")
    SUCCESSFUL = "SUCCESSFUL", _("Done")
    WAITING_INPUT = "WAITING_INPUT", _("Needs input")
    FAILED = "FAILED", _("Failed")

    @classmethod
    def terminal(cls) -> frozenset[str]:
        return frozenset({cls.SUCCESSFUL, cls.WAITING_INPUT, cls.FAILED})


class SessionStatus(models.TextChoices):
    """The status a session is listed under: its latest run's, but ``STOPPED`` when that run is FAILED without having
    failed on its own (``RunQuerySet.failed_q``)."""

    QUEUED = RunStatus.QUEUED.value, RunStatus.QUEUED.label
    READY = RunStatus.READY.value, RunStatus.READY.label
    RUNNING = RunStatus.RUNNING.value, RunStatus.RUNNING.label
    SUCCESSFUL = RunStatus.SUCCESSFUL.value, RunStatus.SUCCESSFUL.label
    WAITING_INPUT = RunStatus.WAITING_INPUT.value, RunStatus.WAITING_INPUT.label
    FAILED = RunStatus.FAILED.value, RunStatus.FAILED.label
    STOPPED = "STOPPED", _("Stopped")

    @classmethod
    def attention_order(cls) -> tuple[str, ...]:
        """Statuses ordered by how much they need a person: waiting on them first, done last."""
        return (cls.WAITING_INPUT, cls.RUNNING, cls.READY, cls.QUEUED, cls.FAILED, cls.STOPPED, cls.SUCCESSFUL)


class PublishStatus(models.TextChoices):
    OPENED = "opened", _("Opened")
    PUSHED = "pushed", _("Pushed")
    NOT_PUBLISHED = "not_published", _("Not published")
    FAILED = "failed", _("Failed")

    @classmethod
    def landed(cls) -> tuple[str, ...]:
        """The results of a publish that reached the git platform."""
        return (cls.OPENED, cls.PUSHED)


class PublishErrorKind(models.TextChoices):
    """What kept a run's publish from completing; the labels are the only text shown, never exception text."""

    CONFLICTS = "conflicts", _("Merge conflicts are left in the changed files")
    MR_PENDING = "mr_pending", _("The merge request isn't created yet")
    PUSH_REJECTED = "push_rejected", _("The push was rejected")
    MR_FAILED = "mr_failed", _("The merge request couldn't be created")
    UNKNOWN = "unknown", _("Couldn't publish the changes")


class SessionOrigin(models.TextChoices):
    """How a session (or an individual run) was triggered.

    Shared by ``Session.origin`` (first trigger) and ``Run.trigger_type`` (per run):
    a webhook-origin session can later contain chat runs.
    Values are stored on rows and deep-linked by dashboards (``?trigger=<value>``),
    so they must not change.
    """

    CHAT = "chat", _("Chat")
    API_JOB = "api_job", _("API Run")
    MCP_JOB = "mcp_job", _("MCP Run")
    SCHEDULE = "schedule", _("Scheduled Run")
    UI_JOB = "ui_job", _("Background Run")
    ISSUE_WEBHOOK = "issue_webhook", _("Issue Webhook")
    MR_WEBHOOK = "mr_webhook", _("MR/PR Webhook")
    PIPELINE_WEBHOOK = "pipeline_webhook", _("Pipeline Webhook")
    DELEGATED_JOB = "delegated_job", _("Delegated Run")
    DELEGATION_RESUME = "delegation_resume", _("Delegation Resume")
    SUBMODULE_MERGE = "submodule_merge", _("Submodule Merge")

    @classmethod
    def webhooks(cls) -> frozenset[str]:
        """Trigger types originating from a git-platform webhook (issue / MR comment)."""
        return frozenset({cls.ISSUE_WEBHOOK, cls.MR_WEBHOOK})

    @classmethod
    def prompt_driven(cls) -> frozenset[str]:
        """Job triggers created from an explicit prompt (API / MCP / UI batch submits and an agent's delegation)."""
        return frozenset({cls.API_JOB, cls.MCP_JOB, cls.UI_JOB, cls.DELEGATED_JOB})

    @classmethod
    def started_by_a_person(cls) -> frozenset[str]:
        """Triggers a person sets off at that moment: a chat message, its **Hand off** (``UI_JOB``), an issue or merge
        request, the jobs API and MCP. A schedule's or a delegation's run starts on its own."""
        return frozenset({cls.CHAT, cls.UI_JOB, cls.API_JOB, cls.MCP_JOB}) | cls.webhooks()

    @classmethod
    def retryable(cls) -> frozenset[str]:
        """Triggers whose failed run a follow-up chat turn in the same session retries: chat, and the jobs and
        schedules a person started. A webhook run reports back through its own flow and a delegated run to its
        coordinator, which a chat turn does neither of."""
        return frozenset({cls.CHAT, cls.API_JOB, cls.MCP_JOB, cls.UI_JOB, cls.SCHEDULE})

    @classmethod
    def model_picked(cls) -> frozenset[str]:
        """Triggers a person starts where the model picker shows: a session of one keeps the model its first run took
        when they picked none."""
        return frozenset({cls.CHAT, cls.UI_JOB, cls.SCHEDULE})

    @classmethod
    def plugin_switched(cls) -> frozenset[str]:
        """Triggers whose run loads the plugins its session switched on or off: a person's message, hand-off or
        schedule. A delegation's resume does as the run it continues; every other run goes by each plugin's status."""
        return frozenset({cls.CHAT, cls.UI_JOB, cls.SCHEDULE})

    @classmethod
    def daiv_authored(cls) -> frozenset[str]:
        """Triggers whose run prompt DAIV writes rather than a person: a CI fix, a delegation resume and the update of a
        submodule's recorded commit after its merge request merged."""
        return frozenset({cls.PIPELINE_WEBHOOK, cls.DELEGATION_RESUME, cls.SUBMODULE_MERGE})

    @classmethod
    def classified(cls) -> frozenset[str]:
        """Non-chat origins that receive a RunEnvelope: SCHEDULE, the webhooks, the prompt-driven triggers and the runs
        DAIV writes the prompt of (a CI fix, a delegation resume, a submodule merge)."""
        return frozenset({cls.SCHEDULE}) | cls.webhooks() | cls.prompt_driven() | cls.daiv_authored()

    @classmethod
    def unattended(cls) -> frozenset[str]:
        """Job triggers nobody is around to answer a question for."""
        return frozenset({cls.SCHEDULE, cls.PIPELINE_WEBHOOK, cls.DELEGATED_JOB, cls.SUBMODULE_MERGE})

    @classmethod
    def run_only(cls) -> frozenset[str]:
        """Triggers that only add a run to a session that already exists, so no session's origin is one of them."""
        return frozenset({cls.DELEGATION_RESUME, cls.SUBMODULE_MERGE})

    @classmethod
    def one_active(cls) -> frozenset[str]:
        """Triggers of which a session has at most one READY or RUNNING run (``run_one_active_per_session``)."""
        return frozenset({cls.API_JOB, cls.MCP_JOB, cls.DELEGATED_JOB, cls.DELEGATION_RESUME})


class WatchState(models.TextChoices):
    """Lifecycle of a CI watch on a merge request DAIV published."""

    OFF = "off", _("Not watching")
    WATCHING = "watching", _("Waiting for CI")
    FIXING = "fixing", _("Fixing")
    GREEN = "green", _("Green")
    EXHAUSTED = "exhausted", _("Attempts exhausted")
    UNCLEAR = "unclear", _("CI unreadable")

    @classmethod
    def open(cls) -> frozenset[str]:
        """States the reconciler sweeps."""
        return frozenset({cls.WATCHING, cls.FIXING})


class Session(models.Model):
    """One agent thread. PK == LangGraph checkpoint key (``thread_id``)."""

    thread_id = models.CharField(max_length=64, primary_key=True)
    origin = models.CharField(_("origin"), max_length=20, choices=SessionOrigin.choices)
    user = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_sessions",
        verbose_name=_("user"),
    )
    external_username = models.CharField(_("external username"), max_length=255, blank=True, default="")
    external_provider = models.CharField(_("external provider"), max_length=32, blank=True, default="")
    external_uid = models.CharField(_("external account ID"), max_length=191, blank=True, default="")
    repo_id = models.CharField(_("repository"), max_length=255)
    ref = models.CharField(_("branch / ref"), max_length=255, blank=True, default="")
    title = models.CharField(_("title"), max_length=120, blank=True, default="")
    agent_model = models.CharField(_("agent model"), max_length=255, blank=True, default="")
    agent_thinking_level = models.CharField(
        _("agent thinking level"), max_length=20, blank=True, default="", choices=ThinkingLevelChoices.choices
    )
    mcp_overrides = models.JSONField(_("MCP overrides"), default=dict, blank=True)
    plugin_overrides = models.JSONField(_("plugin overrides"), default=dict, blank=True)
    sandbox_environment = models.ForeignKey(
        "sandbox_envs.SandboxEnvironment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_sessions",
        verbose_name=_("sandbox environment"),
    )
    scheduled_job = models.ForeignKey(
        "schedules.ScheduledJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_sessions",
        verbose_name=_("scheduled job"),
    )
    merge_request_iid = models.PositiveIntegerField(_("merge request IID"), null=True, blank=True)
    external_refs = models.JSONField(_("external references"), default=list, blank=True)
    watch_state = models.CharField(_("watch state"), max_length=10, choices=WatchState.choices, default=WatchState.OFF)
    watch_attempts = models.PositiveSmallIntegerField(_("watch attempts"), default=0)
    watch_pipeline_id = models.BigIntegerField(_("last watched pipeline"), null=True, blank=True)
    watch_armed_at = models.DateTimeField(_("watch armed at"), null=True, blank=True)
    archived_at = models.DateTimeField(_("archived at"), null=True, blank=True)
    archive_pending = models.BooleanField(_("archive pending"), default=False)
    archived_by_merge = models.BooleanField(_("archived by a merge"), default=False)
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="delegated_sessions",
        db_index=False,
        verbose_name=_("delegated by"),
        help_text=_("The session whose agent delegated this one with delegate_jobs."),
    )

    # Unified execution lock. NULL means "free slot"; any non-NULL value is the
    # holder id (AG-UI run_id for chat turns, str(Run.pk) for background runs).
    active_run_id = models.CharField(max_length=64, null=True, blank=True, default=None)  # noqa: DJ001

    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)
    # Ordering + lock staleness. Bumped explicitly by the lock service and run creation
    # (not auto_now: queryset .aupdate() paths must control it).
    last_active_at = models.DateTimeField(_("last active at"), default=timezone.now)

    objects = SessionManager()

    class Meta:
        verbose_name = _("Session")
        verbose_name_plural = _("Sessions")
        ordering = ["-last_active_at"]
        indexes = [
            models.Index(fields=["user", "-last_active_at"], name="session_user_active_idx"),
            models.Index(fields=["origin", "-last_active_at"], name="session_origin_active_idx"),
            models.Index(fields=["repo_id", "-last_active_at"], name="session_repo_active_idx"),
            models.Index(fields=["repo_id", "ref", "watch_state"], name="session_watch_lookup_idx"),
            # The reconciler filters watch_armed_at with no repo_id, so the composite above
            # cannot serve it. Partial, because open watches are a rounding error on this table.
            models.Index(
                fields=["watch_armed_at"],
                name="session_watch_sweep_idx",
                condition=models.Q(watch_state__in=sorted(WatchState.open())),
            ),
            models.Index(fields=["parent"], name="session_parent_idx", condition=models.Q(parent__isnull=False)),
            models.Index(
                fields=["scheduled_job", "-created_at"],
                name="session_schedule_created_idx",
                condition=models.Q(scheduled_job__isnull=False),
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(active_run_id__isnull=True) | ~models.Q(active_run_id=""),
                name="session_active_run_id_nonempty",
            ),
            # ``choices=`` is not enforced at the DB layer, and the lock writes via
            # ``.aupdate()`` (bypassing field validation), so pin the enum here too.
            models.CheckConstraint(condition=models.Q(origin__in=SessionOrigin.values), name="session_origin_valid"),
            models.CheckConstraint(
                condition=models.Q(watch_state__in=WatchState.values), name="session_watch_state_valid"
            ),
            # Blank ("" = no override) or a valid ThinkingLevelChoices value.
            models.CheckConstraint(
                condition=models.Q(agent_thinking_level="")
                | models.Q(agent_thinking_level__in=ThinkingLevelChoices.values),
                name="session_agent_thinking_level_valid",
            ),
        ]

    def __str__(self) -> str:
        return str(self.title or self.thread_id)

    def merge_request_iids(self, *, limit: int = 2) -> set[int]:
        """Distinct merge requests this session reached, from its own column and its runs.

        A subset of what :meth:`SessionQuerySet.on_merge_request` matches on; ``limit`` caps the run-side
        read for callers that only need to tell "exactly one" from "several".
        """
        run_iids = (
            self.runs  # ty: ignore[missing-attribute]
            .filter(merge_request_iid__isnull=False)
            .values_list("merge_request_iid", flat=True)
            .distinct()[:limit]
        )
        return {self.merge_request_iid, *run_iids} - {None}  # ty: ignore[invalid-explicit-return]

    def merge_request_links(self) -> list[dict[str, str]]:
        """Every merge request the session's runs recorded (:meth:`Run.merge_request_links`), once per URL, newest run
        first."""
        runs = (
            self.runs  # ty: ignore[missing-attribute]
            .exclude(merge_requests=[], merge_request_web_url="")
            .order_by("-created_at", "-pk")
            .only("repo_id", "merge_request_web_url", "merge_requests")
        )
        links: dict[str, dict[str, str]] = {}
        for run in runs:
            for link in run.merge_request_links():
                links.setdefault(link["url"], link)
        return list(links.values())

    @property
    def service_account(self) -> User | None:
        """The service account that owns the session, or ``None`` when a person or nobody does."""
        return self.user if self.user is not None and self.user.is_service_account else None

    def repo_ids(self) -> list[str]:
        """Every repository of the session, the main one first."""
        return [self.repo_id, *self.extra_repositories.values_list("repo_id", flat=True)]  # ty: ignore[missing-attribute]

    async def arepo_ids(self) -> list[str]:
        return [self.repo_id, *[repo_id async for repo_id in self.extra_repositories.values_list("repo_id", flat=True)]]  # ty: ignore[missing-attribute]

    def branch_unless_left(self, branch: str) -> str:
        """``branch``, or the session's own once ``branch`` was merged and the session left it. SYNC ONLY."""
        if branch in ("", self.ref):
            return branch
        merged = MergeRequestOwnership.objects.is_merged_branch(
            self.repo_id, branch, merge_request_iid=self.merge_request_iid
        )
        return self.ref if merged else branch

    def leave_merged_branches(self) -> bool:
        """Move each repository of the session that is on a merged branch to its default one, so new changes open a
        merge request instead of reaching the merged one; returns whether any was. SYNC ONLY, with the session row
        locked."""
        left = False
        for repository in (self, *self.extra_repositories.all()):  # ty: ignore[missing-attribute]
            if repository.ref and MergeRequestOwnership.objects.is_merged_branch(
                repository.repo_id, repository.ref, merge_request_iid=repository.merge_request_iid
            ):
                repository.ref = ""
                repository.save(update_fields=["ref"])
                left = True
        return left

    def submodule_repo_ids(self) -> list[str]:
        """The repositories of the submodules DAIV fetched in the session (``SessionSubmodule``)."""
        return list(self.submodules.values_list("repo_id", flat=True))  # ty: ignore[missing-attribute]

    def submodules_readable_by(self, user: User) -> bool:
        """Whether ``user`` may read every submodule DAIV fetched in the session (SC-008). SYNC ONLY."""
        from codebase.authorization import viewable_repo_ids

        repo_ids = self.submodule_repo_ids()
        return not repo_ids or viewable_repo_ids(user, repo_ids) >= set(repo_ids)

    async def aholds_other_repositories(self) -> bool:
        """Whether the session holds code from a repository besides its main one: an extra repository or a submodule
        DAIV fetched."""
        return await self.extra_repositories.aexists() or await self.submodules.aexists()  # ty: ignore[missing-attribute]

    def touch(self) -> None:
        """Bump ``last_active_at`` (a queryset update, so no other column is written)."""
        type(self).objects.filter(pk=self.pk).update(last_active_at=timezone.now())

    @property
    def has_outlived_checkpoint(self) -> bool:
        """Whether a checkpoint written when the session was last active has expired by now."""
        lifetime = timedelta(minutes=settings.DJANGO_REDIS_CHECKPOINT_TTL_MINUTES)
        return self.last_active_at < timezone.now() - lifetime

    def external_references(self) -> tuple[ExternalRef, ...]:
        """The stored refs as validated objects — the one route from this column into a run, so no
        reader reaches the raw JSON and skips the skip-the-malformed-entry parsing.
        """
        return refs_from_stored(self.external_refs)


def usage_field_updates(usage: dict, *, run_ref: object) -> dict[str, Any]:
    """Map an agent usage summary to ``Run`` field updates (tokens, cost, per-model).

    Shared by :meth:`Run.sync_from_task_result` (task-backed runs) and the chat
    finalizer (``chat.api.streaming.finalize_chat_run``) so the two denormalization
    paths cannot drift. Only keys present (non-None) in ``usage`` produce updates;
    an unparseable ``cost_usd`` is logged against ``run_ref`` and skipped.
    """
    updates: dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        if usage.get(key) is not None:
            updates[key] = usage[key]
    if usage.get("cost_usd") is not None:
        try:
            updates["cost_usd"] = Decimal(usage["cost_usd"])
        except Exception:
            logger.warning("Invalid cost_usd value %r for run %s", usage["cost_usd"], run_ref)
    if usage.get("by_model") is not None:
        updates["usage_by_model"] = usage["by_model"]
    return updates


def usage_supersedes(stored_total: int | None, usage_fields: dict[str, Any]) -> bool:
    """Whether ``usage_fields`` cover more calls than a run's stored figures. Every writer reads one run's usage
    handler, so the larger total is the later snapshot."""
    return stored_total is None or (usage_fields.get("total_tokens") or 0) > stored_total


def stored_usage_superseded_q(usage_fields: dict[str, Any]) -> models.Q:
    """``usage_supersedes`` as a filter on ``Run`` rows, for a write that must not lose a later snapshot."""
    return models.Q(total_tokens__isnull=True) | models.Q(total_tokens__lt=usage_fields.get("total_tokens") or 0)


def agent_result_field_updates(result: AgentResult) -> dict[str, Any]:
    """Map an agent result to the ``Run`` fields it fills, leaving out the ones it has no value for.

    Shared by the same two paths as :func:`usage_field_updates`, for the same reason.
    """
    updates = {
        "code_changes": result["code_changes"],
        "merge_request_iid": result["merge_request_id"],
        "merge_request_web_url": result["merge_request_web_url"],
        "merge_requests": result["merge_requests"],
        "publish_errors": result["publish_errors"],
    }
    return {field: value for field, value in updates.items() if value}


def publish_field_updates(publish: dict[str, Any] | None) -> dict[str, Any]:
    """Map a ``publish_result`` payload to the ``Run`` fields it fills, leaving out the ones it has no value for."""
    publish = publish or {}
    updates = {
        "merge_request_iid": publish.get("merge_request_iid"),
        "merge_request_web_url": publish.get("merge_request_web_url"),
        "merge_request_title": publish.get("merge_request_title"),
        "publish_status": publish.get("status"),
        "publish_error": publish.get("error_kind"),
        "files_changed": publish.get("files_changed"),
        "lines_added": publish.get("lines_added"),
        "lines_removed": publish.get("lines_removed"),
        "pushed_sha": publish.get("pushed_sha"),
    }
    return {field: value for field, value in updates.items() if value}


class SessionRepository(models.Model):
    """An extra repository of a multi-repository session; the main one stays on ``Session``."""

    session = models.ForeignKey(
        Session, on_delete=models.CASCADE, related_name="extra_repositories", verbose_name=_("session")
    )
    position = models.PositiveSmallIntegerField(_("position"))
    repo_id = models.CharField(_("repository"), max_length=255)
    ref = models.CharField(_("branch / ref"), max_length=255, blank=True, default="")
    merge_request_iid = models.PositiveIntegerField(_("merge request IID"), null=True, blank=True)
    merge_request_web_url = models.URLField(_("merge request URL"), max_length=500, blank=True, default="")
    merge_request_title = models.TextField(_("merge request title"), blank=True, default="")
    merge_request_draft = models.BooleanField(_("merge request is a draft"), default=False)
    diff_stats = models.JSONField(_("change size"), null=True, blank=True)
    sandbox_environment = models.ForeignKey(
        "sandbox_envs.SandboxEnvironment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("sandbox environment"),
    )

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["session", "repo_id"], name="session_repo_unique"),
            models.UniqueConstraint(fields=["session", "position"], name="session_repo_position_unique"),
        ]

    def __str__(self) -> str:
        return f"{self.repo_id} ({self.session_id})"


class SessionSubmodule(TimeStampedModel):
    """A submodule repository DAIV fetched in a session, never its main or an extra repository.

    ``ref`` and the merge request fields are its working branch and merge request, blank until it is published and
    again once that merge request merges or closes (``sessions.submodule_merges``). ``recorded_sha`` is the commit its
    parent records, as DAIV's last successful publish of that parent set it.
    """

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="submodules", verbose_name=_("session"))
    root_repo_id = models.CharField(
        _("root repository"),
        max_length=255,
        help_text=_("The repository of the session whose checkout holds the submodule."),
    )
    parent_repo_id = models.CharField(
        _("parent repository"),
        max_length=255,
        help_text=_("The repository whose commit records the submodule: the root, or an outer submodule's."),
    )
    path = models.TextField(_("path"), help_text=_("The submodule's path from the top of the root's checkout."))
    repo_id = models.CharField(_("repository"), max_length=255)
    ref = models.CharField(_("branch / ref"), max_length=255, blank=True, default="")
    recorded_sha = models.CharField(_("recorded commit"), max_length=64, blank=True, default="")
    merge_pending = models.BooleanField(
        _("merge pending"),
        default=False,
        help_text=_(
            "Its merge request merged, and DAIV hasn't checked yet whether its parent needs the merged commit."
        ),
    )
    merge_request_iid = models.PositiveIntegerField(_("merge request IID"), null=True, blank=True)
    merge_request_web_url = models.URLField(_("merge request URL"), max_length=500, blank=True, default="")
    merge_request_title = models.TextField(_("merge request title"), blank=True, default="")
    merge_request_draft = models.BooleanField(_("merge request is a draft"), default=False)
    diff_stats = models.JSONField(_("change size"), null=True, blank=True)

    class Meta:
        verbose_name = _("Session submodule")
        verbose_name_plural = _("Session submodules")
        ordering = ["created", "pk"]
        indexes = [models.Index(fields=["repo_id", "merge_request_iid"], name="session_submodule_mr_idx")]
        constraints = [models.UniqueConstraint(fields=["session", "repo_id"], name="session_submodule_unique")]

    def __str__(self) -> str:
        return f"{self.repo_id} at {self.path} of {self.root_repo_id} ({self.session_id})"


class Run(models.Model):
    """One agent execution within a session."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="runs", verbose_name=_("session"))
    trigger_type = models.CharField(_("trigger type"), max_length=20, choices=SessionOrigin.choices)
    status = models.CharField(_("status"), max_length=13, choices=RunStatus.choices, default=RunStatus.READY)
    task_result = models.OneToOneField(
        "django_tasks_database.DBTaskResult",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="run",
        verbose_name=_("task result"),
    )
    user = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_runs",
        verbose_name=_("user"),
    )
    external_username = models.CharField(_("external username"), max_length=255, blank=True, default="")
    external_provider = models.CharField(_("external provider"), max_length=32, blank=True, default="")
    external_uid = models.CharField(_("external account ID"), max_length=191, blank=True, default="")
    acts_as_user = models.BooleanField(
        _("acts as user"),
        default=True,
        help_text=_("Whether the run loads its user's personal tools and environments; false for CI identity runs."),
    )
    runs_alone = models.BooleanField(
        _("runs alone"),
        default=False,
        help_text=_(
            "Created for one job on a merge request: never a next run other events join, nor the session's one active "
            "job run."
        ),
    )
    title = models.CharField(_("title"), max_length=120, blank=True, default="")
    batch_id = models.UUIDField(_("batch ID"), null=True, blank=True, db_index=True)
    continuation_of_batch_id = models.UUIDField(
        _("continues delegated batch"),
        null=True,
        blank=True,
        help_text=_("The delegated batch whose finish queued this run on the coordinator's session."),
    )
    waits_for = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="waiting_runs",
        db_index=False,
        verbose_name=_("waits for"),
        help_text=_("While this run is QUEUED, it starts only once that run has finished."),
    )
    repo_id = models.CharField(_("repository"), max_length=255)
    ref = models.CharField(_("branch / ref"), max_length=255, blank=True, default="")
    prompt = models.TextField(_("prompt"), blank=True, default="")
    # AG-UI id of the human message that started this run; round-trips into the checkpoint
    # HumanMessage.id so sessions.transcript.annotate_transcript can join runs to turns.
    # Empty for background/legacy runs (they fall back to chronological ordinal matching).
    message_id = models.CharField(_("message ID"), max_length=255, blank=True, default="")
    agent_model = models.CharField(_("agent model"), max_length=255, blank=True, default="")
    agent_thinking_level = models.CharField(
        _("agent thinking level"), max_length=20, blank=True, default="", choices=ThinkingLevelChoices.choices
    )
    muted = models.BooleanField(_("muted"), null=True, blank=True, default=None)  # null = inherit
    merge_request_iid = models.PositiveIntegerField(_("merge request IID"), null=True, blank=True)
    merge_request_web_url = models.URLField(_("merge request URL"), max_length=500, blank=True, default="")
    merge_request_title = models.TextField(_("merge request title"), blank=True, default="")
    sandbox_environment = models.ForeignKey(
        "sandbox_envs.SandboxEnvironment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_runs",
        verbose_name=_("sandbox environment"),
    )
    merge_requests = models.JSONField(_("merge requests"), default=list, blank=True)
    publish_errors = models.JSONField(_("publish errors"), default=list, blank=True)
    repo_publishes = models.JSONField(_("repository publishes"), default=list, blank=True)
    sibling_pushed_shas = models.JSONField(
        _("sibling pushed commits"),
        default=list,
        blank=True,
        help_text=_(
            "The commits the run pushed to its session's other repositories, without which repository each went to."
        ),
    )

    # Denormalized result / error / usage — copied verbatim from Activity.
    result_summary = models.TextField(_("result summary"), blank=True, default="")
    error_message = models.TextField(_("error message"), blank=True, default="")
    failure_kind = models.CharField(
        _("failure kind"), max_length=32, choices=ProviderFailureKind.choices, blank=True, default=""
    )
    failure_provider = models.CharField(_("failure provider"), max_length=32, blank=True, default="")
    code_changes = models.BooleanField(_("code changes"), default=False)
    edited_files = models.BooleanField(
        _("edited files"),
        null=True,
        blank=True,
        help_text=_("Whether the agent edited a file in one of the run's repositories; empty when it wasn't recorded."),
    )
    publish_status = models.CharField(
        _("publish status"), max_length=16, choices=PublishStatus.choices, blank=True, default=""
    )
    publish_error = models.CharField(
        _("publish error"), max_length=16, choices=PublishErrorKind.choices, blank=True, default=""
    )
    lines_added = models.PositiveIntegerField(_("lines added"), null=True, blank=True)
    lines_removed = models.PositiveIntegerField(_("lines removed"), null=True, blank=True)
    files_changed = models.PositiveIntegerField(_("files changed"), null=True, blank=True)
    pushed_sha = models.CharField(_("pushed commit"), max_length=64, blank=True, default="")
    question = models.JSONField(_("question"), null=True, blank=True)
    input_tokens = models.PositiveIntegerField(_("input tokens"), null=True, blank=True)
    output_tokens = models.PositiveIntegerField(_("output tokens"), null=True, blank=True)
    total_tokens = models.PositiveIntegerField(_("total tokens"), null=True, blank=True)
    cost_usd = models.DecimalField(_("cost (USD)"), max_digits=10, decimal_places=6, null=True, blank=True)
    usage_by_model = models.JSONField(_("usage by model"), null=True, blank=True)
    clone_seconds = models.FloatField(_("clone seconds"), null=True, blank=True)
    sandbox_acquisition = models.CharField(_("sandbox acquisition"), max_length=16, blank=True, default="")
    setup = models.JSONField(
        _("setup"), null=True, blank=True, help_text=_("The steps the run took before its agent started.")
    )

    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)
    started_at = models.DateTimeField(_("started at"), null=True, blank=True)
    agent_acted_at = models.DateTimeField(
        _("agent acted at"),
        null=True,
        blank=True,
        help_text=_("When the agent first called a tool on the run's request; empty if it never did."),
    )
    finished_at = models.DateTimeField(_("finished at"), null=True, blank=True)
    cancel_requested_at = models.DateTimeField(
        _("cancel requested at"),
        null=True,
        blank=True,
        help_text=_("When the run was asked to stop; it ends FAILED unless it finished first."),
    )
    # False on pre-feature rows backfilled at deploy, so the classifier never retro-runs the backlog, and on a run a
    # worker shutdown stopped that was requeued. Chat is excluded by origin (SessionOrigin.classified).
    classify_eligible = models.BooleanField(_("classify eligible"), default=True)

    objects = RunManager()

    class Meta:
        verbose_name = _("Run")
        verbose_name_plural = _("Runs")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["session", "-created_at"], name="run_session_created_idx"),
            models.Index(fields=["trigger_type", "-created_at"], name="run_trigger_created_idx"),
            models.Index(fields=["status", "-created_at"], name="run_status_created_idx"),
            models.Index(fields=["user", "-created_at"], name="run_user_created_idx"),
            # Partial: almost every run leaves these NULL.
            models.Index(
                fields=["continuation_of_batch_id"],
                name="run_continuation_batch_idx",
                condition=models.Q(continuation_of_batch_id__isnull=False),
            ),
            models.Index(fields=["waits_for"], name="run_waits_for_idx", condition=models.Q(waits_for__isnull=False)),
            models.Index(
                fields=["merge_request_iid", "repo_id"],
                name="run_merge_request_idx",
                condition=models.Q(merge_request_iid__isnull=False),
            ),
        ]
        constraints = [
            # At most one active (READY or RUNNING) API/MCP/delegation run per session. QUEUED is
            # intentionally outside the constraint so FIFO siblings can stack; webhook triggers and
            # merge request jobs (``runs_alone``) share deterministic sessions and are intentionally excluded.
            # Exact port of activity_one_active_per_thread. The status/trigger_type
            # literals here must equal {RunStatus.READY, RunStatus.RUNNING} and
            # {SessionOrigin.API_JOB, SessionOrigin.MCP_JOB, SessionOrigin.DELEGATED_JOB,
            # SessionOrigin.DELEGATION_RESUME} — Django serializes constraints with literals, so a drift is caught by
            # ``test_active_constraint_literals_match_enums``.
            models.UniqueConstraint(
                fields=["session"],
                condition=models.Q(
                    status__in=["READY", "RUNNING"],
                    trigger_type__in=["api_job", "mcp_job", "delegated_job", "delegation_resume"],
                    runs_alone=False,
                ),
                name="run_one_active_per_session",
            ),
            # One next run per branch and requester (``sessions.inbox``): a DAIV user, else a platform account no one
            # linked. The literals must equal ``inbox.kinds.INBOX_TRIGGERS``.
            models.UniqueConstraint(
                fields=["session", "ref", "user"],
                condition=models.Q(
                    status="QUEUED", trigger_type__in=_INBOX_TRIGGER_LITERALS, user__isnull=False, runs_alone=False
                ),
                name="run_one_next_run_per_user",
            ),
            models.UniqueConstraint(
                fields=["session", "ref", "external_provider", "external_uid"],
                condition=models.Q(
                    status="QUEUED", trigger_type__in=_INBOX_TRIGGER_LITERALS, user__isnull=True, runs_alone=False
                ),
                name="run_one_next_run_per_account",
            ),
            # The insert of a batch's continuation is the election when several legs finish at once; a FAILED one
            # leaves room for ``DelegatedBatch.resume_stalled`` to retry one that never reached the queue.
            models.UniqueConstraint(
                fields=["continuation_of_batch_id"],
                condition=models.Q(continuation_of_batch_id__isnull=False) & ~models.Q(status="FAILED"),
                name="run_one_continuation_per_batch",
            ),
            # DB-level enum enforcement (``choices=`` alone is not enforced, and
            # ``.aupdate()``/raw writes bypass field validation).
            models.CheckConstraint(
                condition=models.Q(trigger_type__in=SessionOrigin.values), name="run_trigger_type_valid"
            ),
            models.CheckConstraint(condition=models.Q(status__in=RunStatus.values), name="run_status_valid"),
            # Blank ("" = no override) or a valid ThinkingLevelChoices value.
            models.CheckConstraint(
                condition=models.Q(agent_thinking_level="")
                | models.Q(agent_thinking_level__in=ThinkingLevelChoices.values),
                name="run_agent_thinking_level_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_trigger_type_display()} on {self.repo_id} ({self.status})"

    def provider_failure_message(self) -> str | None:
        return stored_failure_message(self.failure_kind, self.failure_provider)

    def primary_merge_request_url(self) -> str | None:
        """The main repository's merge request URL, else the first one the run opened in another repository."""
        return self.merge_request_web_url or next((link["url"] for link in self.merge_request_links()), None)

    def merge_request_links(self) -> list[dict[str, str]]:
        """``[{"repo_id", "url"}]`` for every MR the run opened, falling back to the legacy single MR URL."""
        links = [
            {"repo_id": item["repo_id"], "url": item["web_url"]} for item in self.merge_requests if item.get("web_url")
        ]
        if not links and self.merge_request_web_url:
            links = [{"repo_id": self.repo_id, "url": self.merge_request_web_url}]
        return links

    def main_publish(self) -> dict[str, Any]:
        """The main repository's ``publish_result`` payload, as the run's fields keep it. A push whose merge request is
        still to be created names none: the fields then hold the session's earlier one."""
        pending = self.publish_error == PublishErrorKind.MR_PENDING
        return {
            "status": self.publish_status,
            "error_kind": self.publish_error,
            "repository": self.repo_id,
            "merge_request_iid": None if pending else self.merge_request_iid,
            "merge_request_web_url": "" if pending else self.merge_request_web_url,
            "merge_request_title": "" if pending else self.merge_request_title,
            "lines_added": self.lines_added,
            "lines_removed": self.lines_removed,
        }

    def merge_request_to_review(self) -> dict[str, str] | None:
        """``{"repo_id", "url"}`` of the one merge request a finished run leads its reader to, or ``None`` when it
        opened or updated none or several, asked a question, failed, couldn't publish to a repository, or has no
        address for it. It reads what the run itself published: ``merge_requests`` also names those of earlier runs."""
        if self.status != RunStatus.SUCCESSFUL or self.question or self.publish_errors:
            return None
        publishes = [item for item in [self.main_publish(), *self.repo_publishes] if item.get("status")]
        if any(item["status"] not in PublishStatus.landed() for item in publishes):
            return None
        merge_requests = [item for item in publishes if item.get("merge_request_iid")]
        if len(merge_requests) != 1 or not merge_requests[0].get("merge_request_web_url"):
            return None
        return {"repo_id": merge_requests[0]["repository"], "url": merge_requests[0]["merge_request_web_url"]}

    @property
    def service_account(self) -> User | None:
        """The service account that started the run, or ``None`` when a person or nobody did."""
        return self.user if self.user is not None and self.user.is_service_account else None

    def admins_hold_question(self) -> bool:
        """Whether every active admin holds this waiting question of a service account's, as no member of its audience
        hears it now (``notifications.RunAudienceQuerySet.hearing_now``). SYNC ONLY."""
        return not self.audience.hearing_now().exists()  # ty: ignore[missing-attribute]

    @property
    def acting_user_id(self) -> int | None:
        """The DAIV user the run acts as: its ``user``, unless it is only attributed to them."""
        return self.user_id if self.acts_as_user else None

    @property
    def effective_muted(self) -> bool:
        if self.muted is not None:
            return self.muted
        schedule = self.session.scheduled_job if self.session_id else None
        if schedule is not None:
            return schedule.muted
        return False  # non-scheduled runs notify unless the run itself is muted

    @property
    def is_cancelled(self) -> bool:
        """Whether the run failed after ``RunManager.cancel`` asked it to stop."""
        return self.status == RunStatus.FAILED and self.cancel_requested_at is not None

    @property
    def is_interrupted(self) -> bool:
        """Whether its worker's shutdown stopped this task-backed run (``sessions.executor.run.execute_run``)."""
        return (
            self.status == RunStatus.FAILED
            and self.task_result_id is not None
            and self.error_message == INTERRUPTED_MESSAGE
        )

    @property
    def duration(self) -> float | None:
        """Return the execution duration in seconds, or None if not finished."""
        if self.started_at and self.finished_at:
            return (self.finished_at - self.started_at).total_seconds()
        return None

    @property
    def response_text(self) -> str:
        """Return the response text from the task result, or the truncated denormalized summary if unavailable."""
        return self._task_response() or self.result_summary

    def _task_response(self) -> str:
        if self.task_result and self.task_result.return_value:
            return parse_agent_result(self.task_result.return_value)["response"] or ""
        return ""

    def response_text_within(self, chars: int) -> tuple[str, bool]:
        """:attr:`response_text`, stripped and cut at ``chars`` characters, and whether anything was cut. The stored
        summary serves when it holds them, so the task result is read only for more; a summary at its own cap, as once
        the task result is pruned, counts as cut."""
        if chars >= RESULT_SUMMARY_MAX_CHARS and (full := self._task_response().strip()):
            return full[:chars], len(full) > chars
        summary = self.result_summary.strip()
        return summary[:chars], len(summary) > chars or len(self.result_summary) >= RESULT_SUMMARY_MAX_CHARS

    def sync_and_save(self) -> bool:
        """Sync from the linked DBTaskResult and persist changed fields.

        Returns True if any field was updated (and a write was issued and landed), else False.
        A transition to a terminal status is written by ``RunManager.finish``, which emits
        ``run_finished``. No write lands on a row that already finished.

        Raises whatever ``sync_from_task_result`` or the write raise — callers running
        in long-lived loops (signal handlers, management commands) must catch.
        """
        changed = self.sync_from_task_result()
        if not changed:
            return False
        fields = {name: getattr(self, name) for name in changed}
        if fields.get("status") in RunStatus.terminal():
            return type(self).objects.finish(self, fields.pop("status"), **fields)
        return type(self).objects.update_unfinished(self, **fields)

    def sync_from_task_result(self) -> list[str]:
        """Pull latest status/timing/result from the linked DBTaskResult.

        Returns:
            List of field names that were updated (empty if nothing changed).
        """
        if self.task_result is None:
            return []

        tr = self.task_result
        changed: list[str] = []
        parsed = parse_agent_result(tr.return_value) if tr.status == RunStatus.SUCCESSFUL and tr.return_value else None
        question = parsed["question"] if parsed is not None else None
        status = RunStatus.WAITING_INPUT if question else tr.status

        for field, value in [("status", status), ("started_at", tr.started_at), ("finished_at", tr.finished_at)]:
            if getattr(self, field) != value:
                setattr(self, field, value)
                changed.append(field)

        if parsed is not None:
            if parsed["response"] and not self.result_summary:
                self.result_summary = parsed["response"][:RESULT_SUMMARY_MAX_CHARS]
                changed.append("result_summary")
            for field, value in agent_result_field_updates(parsed).items():
                if not getattr(self, field):
                    setattr(self, field, value)
                    changed.append(field)
            if question and self.question is None:
                self.question = question
                changed.append("question")

            usage_fields = usage_field_updates(parsed["usage"], run_ref=self.pk) if parsed["usage"] else {}
            if usage_fields and usage_supersedes(self.total_tokens, usage_fields):
                for field, value in usage_fields.items():
                    setattr(self, field, value)
                    changed.append(field)

        if tr.status == RunStatus.FAILED and tr.exception_class_path and not self.error_message:
            self.error_message = tr.exception_class_path
            if tr.traceback:
                self.error_message += f"\n{tr.traceback}"
            changed.append("error_message")

        return changed


def artifact_upload_to(instance: RunArtifact, filename: str, *, revision: str = "") -> str:
    """Storage name ``artifacts/<run_id>/<artifact_id>[-<revision>]<ext>``: unique per row and revision, so neither a
    re-published name nor a revision lands on a stored file, even on a storage that overwrites."""
    ext = PurePosixPath(filename).suffix.lower()[:16]
    suffix = f"-{revision}" if revision else ""
    return f"artifacts/{instance.run_id}/{instance.id}{suffix}{ext}"


class RunArtifact(models.Model):
    """A file the agent published out of a run's workspace: a report, a dataset, a rendered page.

    The bytes live in the default file storage (``MEDIA_ROOT``); the row carries what the viewer,
    the Jobs API and MCP expose. Deleting the run cascades to the row, and
    ``sessions.signals.delete_artifact_file`` removes the stored bytes. A later run of the session
    may revise the file in place (``updated_at``, ``revised_by``); ``run`` stays the run that first published it.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.ForeignKey(Run, on_delete=models.CASCADE, related_name="artifacts", verbose_name=_("run"))
    title = models.CharField(_("title"), max_length=200)
    filename = models.CharField(_("filename"), max_length=255)
    content_type = models.CharField(_("content type"), max_length=100)
    size = models.PositiveBigIntegerField(_("size"))
    file = models.FileField(_("file"), upload_to=artifact_upload_to, max_length=500)
    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)
    updated_at = models.DateTimeField(_("updated at"), null=True, blank=True, editable=False)
    revised_by = models.ManyToManyField(
        Run, blank=True, related_name="revised_artifacts", verbose_name=_("revised by"), editable=False
    )

    objects = RunArtifactManager()

    class Meta:
        verbose_name = _("Run Artifact")
        verbose_name_plural = _("Run Artifacts")
        ordering = ["created_at", "id"]

    def __str__(self) -> str:
        return f"{self.filename} ({self.content_type}) for run {self.run_id}"

    def get_absolute_url(self) -> str:
        return reverse("session_artifact_detail", kwargs={"thread_id": self.run.session_id, "pk": self.pk})

    def get_raw_url(self) -> str:
        return reverse("session_artifact_raw", kwargs={"thread_id": self.run.session_id, "pk": self.pk})

    def get_download_url(self) -> str:
        return f"{self.get_raw_url()}?download=1"

    @property
    def kind(self) -> ArtifactKind:
        return artifact_kind(self.content_type)


def tool_media_upload_to(instance: ToolResultMedia, filename: str) -> str:
    """Storage name ``tool-media/<media_id><ext>``, the extension derived from the stored content type."""
    ext = mimetypes.guess_extension(instance.content_type) or ""
    return f"tool-media/{instance.id}{ext}"


class ToolResultMedia(models.Model):
    """An image or file a tool result carried (an MCP screenshot, a ``read_file`` image), kept so the transcript can
    show it.

    The bytes live in the default file storage (``MEDIA_ROOT``). The tool message in the checkpoint names the row by
    id (``automation.agent.tool_media.DAIV_MEDIA_KEY``). Deleting the run cascades to the row, and
    ``sessions.signals.delete_tool_media_file`` removes the bytes.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.ForeignKey(Run, on_delete=models.CASCADE, related_name="tool_media", verbose_name=_("run"))
    tool_call_id = models.CharField(_("tool call id"), max_length=255)
    ordinal = models.PositiveSmallIntegerField(_("ordinal"))
    content_type = models.CharField(_("content type"), max_length=100)
    size = models.PositiveBigIntegerField(_("size"))
    file = models.FileField(_("file"), upload_to=tool_media_upload_to, max_length=500)
    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)

    objects = ToolResultMediaManager()

    class Meta:
        verbose_name = _("Tool Result Media")
        verbose_name_plural = _("Tool Result Media")
        ordering = ["created_at", "id"]

    def __str__(self) -> str:
        return f"{self.content_type} #{self.ordinal} of tool call {self.tool_call_id} for run {self.run_id}"


class SessionArchive(models.Model):
    """One context of a session's agent state, as of the last run archived into it.

    Written by :func:`sessions.archive.aarchive_thread`, which also derives ``first_message_id`` and
    ``message_count`` from ``state``. A ``/clear`` sets ``closed_at``: the next state opens the next ``epoch``.
    """

    session = models.ForeignKey(
        Session, on_delete=models.CASCADE, related_name="archives", verbose_name=_("session"), db_index=False
    )
    epoch = models.PositiveIntegerField(_("epoch"), default=0)
    state = models.BinaryField(_("state"))
    state_type = models.CharField(_("state type"), max_length=16)
    first_message_id = models.CharField(_("first message ID"), max_length=255)
    message_count = models.PositiveIntegerField(_("message count"))
    closed_at = models.DateTimeField(_("closed at"), null=True, blank=True)
    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)
    updated_at = models.DateTimeField(_("updated at"), auto_now=True)

    class Meta:
        verbose_name = _("Session Archive")
        verbose_name_plural = _("Session Archives")
        ordering = ["session_id", "epoch"]
        constraints = [
            models.UniqueConstraint(fields=["session", "epoch"], name="session_archive_epoch_unique"),
            models.CheckConstraint(condition=models.Q(message_count__gte=1), name="session_archive_has_messages"),
        ]

    def __str__(self) -> str:
        return f"Context {self.epoch} of session {self.session_id}"


class MergeRequestState(models.TextChoices):
    """What an MR pill shows for a merge request: ``MergeRequestOwnership.state``, ``open`` for one DAIV doesn't own."""

    OPEN = "open", pgettext_lazy("merge request state", "Open")
    DRAFT = "draft", _("Draft")
    MERGED = "merged", _("Merged")
    CLOSED = "closed", _("Closed")

    @property
    def is_open(self) -> bool:
        return self in (MergeRequestState.OPEN, MergeRequestState.DRAFT)


class MergeRequestOwnership(models.Model):
    """Which session owns a merge request DAIV published, and that merge request's CI watch.

    ``sessions.inbox.ownership.Ownerships`` applies the claim rules when a run publishes; the CI watch
    (``sessions.pipeline_watch``) reads and writes the watch columns.
    """

    repo_id = models.CharField(_("repository"), max_length=255)
    merge_request_iid = models.PositiveIntegerField(_("merge request IID"))
    session = models.ForeignKey(
        Session,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_merge_requests",
        verbose_name=_("session"),
    )
    owner = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("owner"),
    )
    source_branch = models.CharField(_("source branch"), max_length=255)
    watch_enabled = models.BooleanField(_("CI watch on"), default=True)
    attempts = models.PositiveSmallIntegerField(_("CI attempts"), default=0)
    last_daiv_sha = models.CharField(_("last commit DAIV pushed"), max_length=64, blank=True, default="")
    last_examined_sha = models.CharField(_("last commit examined"), max_length=64, blank=True, default="")
    last_pipeline_id = models.BigIntegerField(_("last pipeline judged"), null=True, blank=True)
    last_pipeline_status = models.CharField(_("last pipeline status judged"), max_length=32, blank=True, default="")
    last_reconciled_at = models.DateTimeField(_("CI last re-read"), null=True, blank=True)
    draft = models.BooleanField(_("draft"), default=False)
    merged = models.BooleanField(_("merged"), default=False)
    closed_at = models.DateTimeField(_("closed at"), null=True, blank=True)
    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)
    updated_at = models.DateTimeField(_("updated at"), auto_now=True)

    objects = MergeRequestOwnershipManager()

    class Meta:
        verbose_name = _("Merge request ownership")
        verbose_name_plural = _("Merge request ownerships")
        indexes = [
            models.Index(
                fields=["repo_id", "source_branch"],
                name="mr_ownership_open_branch_idx",
                condition=models.Q(closed_at__isnull=True),
            )
        ]
        constraints = [
            models.UniqueConstraint(fields=["repo_id", "merge_request_iid"], name="mr_ownership_unique_merge_request")
        ]

    def __str__(self) -> str:
        return f"{self.repo_id}!{self.merge_request_iid} owned by session {self.session_id}"

    @property
    def state(self) -> MergeRequestState:
        if self.closed_at is None:
            return MergeRequestState.DRAFT if self.draft else MergeRequestState.OPEN
        return MergeRequestState.MERGED if self.merged else MergeRequestState.CLOSED

    @classmethod
    def states_of(cls, merge_requests: Iterable[tuple[str, int]]) -> dict[tuple[str, int], MergeRequestState]:
        """The state of each ``(repo_id, iid)`` in ``merge_requests``, in one query."""
        keys = set(merge_requests)
        if not keys:
            return {}
        owned = {
            (row.repo_id, row.merge_request_iid): row.state
            for row in cls.objects.filter(
                reduce(or_, (models.Q(repo_id=repo_id, merge_request_iid=iid) for repo_id, iid in keys))
            ).only("repo_id", "merge_request_iid", "draft", "merged", "closed_at")
        }
        return {key: owned.get(key, MergeRequestState.OPEN) for key in keys}


class ArchivedMerge(models.Model):
    """A merged merge request sessions worked on, whose merge archived those still listed (``sessions.auto_archive``): a
    redelivered merge finds it and archives nothing, not even a session someone has unarchived since."""

    repo_id = models.CharField(_("repository"), max_length=255)
    merge_request_iid = models.PositiveIntegerField(_("merge request IID"))
    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)

    class Meta:
        verbose_name = _("Archived merge")
        verbose_name_plural = _("Archived merges")
        constraints = [
            models.UniqueConstraint(fields=["repo_id", "merge_request_iid"], name="archived_merge_unique_merge_request")
        ]

    def __str__(self) -> str:
        return f"{self.repo_id}!{self.merge_request_iid}"


class EventKind(models.TextChoices):
    """What an ``InboxEvent`` reports; ``sessions.inbox.kinds`` holds each kind's payload and precedence."""

    CHAT_MESSAGE = "chat_message", _("Chat message")
    MENTION = "mention", _("Mention")
    FOLLOW_UP_JOB = "follow_up_job", _("Follow-up job")
    DELEGATION_FINISHED = "delegation_finished", _("Delegated jobs finished")
    CI_FAILED = "ci_failed", _("CI failed")
    CI_PASSED = "ci_passed", _("CI passed")
    CI_STOPPED = "ci_stopped", _("CI stopped")
    BRANCH_PUSHED = "branch_pushed", _("Branch pushed")
    FOREIGN_PUBLISH = "foreign_publish", _("Published by another session")
    MR_MERGED = "mr_merged", _("Merge request merged")
    MR_CLOSED = "mr_closed", _("Merge request closed")
    COMMENT = "comment", _("Comment")
    DELEGATED_CI_OUTCOME = "delegated_ci_outcome", _("Delegated session CI")
    NOTICE = "notice", _("Notice")
    LEG_FOLLOW_UP = "leg_follow_up", _("Leg follow-up")
    MERGE_REQUEST_JOB = "merge_request_job", _("Merge request job")
    SUBMODULE_MERGED = "submodule_merged", _("Submodule merged")


class EventState(models.TextChoices):
    PENDING = "pending", _("Pending")
    TAKEN = "taken", _("Taken")
    HANDLED = "handled", _("Handled")
    DISMISSED = "dismissed", _("Dismissed")
    SUPERSEDED = "superseded", _("Superseded")
    FAILED = "failed", _("Failed")


class QuietReason(models.TextChoices):
    """Why an event that could have woken the agent was only remembered."""

    NOT_DAIV_COMMIT = "not_daiv_commit", _("The commit is not one DAIV pushed")
    ALREADY_EXAMINED = "already_examined", _("DAIV already examined this commit")
    BUDGET_SPENT = "budget_spent", _("The CI attempts are spent")
    WATCH_OFF = "watch_off", _("The CI watch is off")
    RUN_LIMIT = "run_limit", _("Too many runs in a row without a person")
    ACCOUNT_INACTIVE = "account_inactive", _("The service account is inactive")


class EventFailure(models.TextChoices):
    """Why an event was never handled; the labels are the only text shown, never exception text."""

    ACCESS_DENIED = "access_denied", _("The person it would run as can no longer run on this repository")
    RETRIES_EXHAUSTED = "retries_exhausted", _("The runs that took it kept failing")
    SESSION_GONE = "session_gone", _("The session no longer exists")
    RUN_FAILED = "run_failed", _("The run that took it failed")
    MR_MERGED = "mr_merged", _("Its merge request was merged")
    MR_CLOSED = "mr_closed", _("Its merge request was closed")
    SESSION_ARCHIVED = "session_archived", _("Its session was archived")


class InboxEvent(models.Model):
    """Something that happened which concerns one session; :mod:`sessions.inbox` holds the rules."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        Session, on_delete=models.CASCADE, related_name="inbox_events", verbose_name=_("session"), db_index=False
    )
    kind = models.CharField(_("kind"), max_length=32, choices=EventKind.choices)
    source_key = models.CharField(_("source key"), max_length=255)
    subject = models.CharField(_("subject"), max_length=255, blank=True, default="")
    repo_id = models.CharField(
        _("repository"),
        max_length=255,
        blank=True,
        default="",
        help_text=_("The repository the event concerns when it is not the session's own; blank when it is."),
    )
    ref = models.CharField(_("branch / ref"), max_length=255, blank=True, default="")
    merge_request_iid = models.PositiveIntegerField(_("merge request IID"), null=True, blank=True)
    wake = models.BooleanField(_("wakes the agent"))
    reason = models.CharField(_("reason"), max_length=32, choices=QuietReason.choices, blank=True, default="")
    payload = models.JSONField(_("payload"), default=dict)
    author = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("author"),
    )
    author_username = models.CharField(_("author username"), max_length=255, blank=True, default="")
    author_provider = models.CharField(_("author's git platform"), max_length=32, blank=True, default="")
    author_uid = models.CharField(_("author's account ID"), max_length=191, blank=True, default="")
    state = models.CharField(_("state"), max_length=16, choices=EventState.choices, default=EventState.PENDING)
    run = models.ForeignKey(
        Run,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inbox_events",
        db_index=False,
        verbose_name=_("run"),
    )
    claim_token = models.CharField(_("claim token"), max_length=64, blank=True, default="")
    attempts = models.PositiveSmallIntegerField(_("attempts"), default=0)
    failure = models.CharField(_("failure"), max_length=32, choices=EventFailure.choices, blank=True, default="")
    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)
    updated_at = models.DateTimeField(_("updated at"), auto_now=True)

    class Meta:
        verbose_name = _("Inbox event")
        verbose_name_plural = _("Inbox events")
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["session", "state", "created_at"], name="inbox_session_state_idx"),
            models.Index(
                fields=["session"], name="inbox_pending_wake_idx", condition=models.Q(state="pending", wake=True)
            ),
            models.Index(fields=["run"], name="inbox_run_idx", condition=models.Q(run__isnull=False)),
        ]
        constraints = [
            models.UniqueConstraint(fields=["session", "source_key"], name="inbox_event_unique_source"),
            models.CheckConstraint(condition=models.Q(kind__in=EventKind.values), name="inbox_event_kind_valid"),
            models.CheckConstraint(condition=models.Q(state__in=EventState.values), name="inbox_event_state_valid"),
            models.CheckConstraint(
                condition=models.Q(reason="") | models.Q(reason__in=QuietReason.values), name="inbox_event_reason_valid"
            ),
            models.CheckConstraint(
                condition=models.Q(failure="") | models.Q(failure__in=EventFailure.values),
                name="inbox_event_failure_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} on session {self.session_id} ({self.state})"

    @property
    def subject_key(self) -> tuple[str, str]:
        """What a newer event shares with this one to replace it: its ``subject``, about the same repository."""
        return self.repo_id, self.subject

    def effective_repo_id(self, own_repo_id: str) -> str:
        """The repository the event is about: ``repo_id``, or ``own_repo_id``, its session's, when blank."""
        return self.repo_id or own_repo_id

    @staticmethod
    def about_repo(repo_id: Any, *, prefix: str = "") -> models.Q:
        """The events about the repository ``repo_id`` (a value or an ``OuterRef``): those naming it, and those naming
        none in a session whose own repository it is. ``prefix`` is the lookup path to the event, as ``inbox_events__``.
        """
        return models.Q(**{f"{prefix}repo_id": repo_id}) | models.Q(**{
            f"{prefix}repo_id": "",
            f"{prefix}session__repo_id": repo_id,
        })


class SpendTask(models.TextChoices):
    """The model calls DAIV makes outside a run, on behalf of a session or repository."""

    TITLE = "title", _("Session titles")
    RUN_CLASSIFICATION = "run_classification", _("Run classification")
    MEMORY_EXTRACTION = "memory_extraction", _("Memory extraction")
    MEMORY_CONSOLIDATION = "memory_consolidation", _("Memory consolidation")


class SpendRecord(models.Model):
    """One model's spend through one provider, for one run (run spend) or one background task call.

    Run spend carries the run's ``trigger_type`` and is rewritten as each call finishes; background spend
    carries a ``task`` and is written once. The person is ``user``, else the git platform account in the
    ``external_*`` fields, else the deleted user whose id and name were stamped as it was deleted, else DAIV.
    One row per run has ``counts_run``, so runs are counted with a plain sum. Rows outlive their run and
    session, so past totals never move.
    """

    occurred_at = models.DateTimeField(_("occurred at"))
    run = models.ForeignKey(
        Run, on_delete=models.SET_NULL, null=True, blank=True, related_name="spend_records", verbose_name=_("run")
    )
    session = models.ForeignKey(
        Session,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="spend_records",
        verbose_name=_("session"),
    )
    repo_id = models.CharField(_("repository"), max_length=255, blank=True, default="")
    trigger_type = models.CharField(
        _("trigger type"), max_length=20, choices=SessionOrigin.choices, blank=True, default=""
    )
    task = models.CharField(_("background task"), max_length=24, choices=SpendTask.choices, blank=True, default="")
    user = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="spend_records",
        verbose_name=_("user"),
    )
    external_provider = models.CharField(_("external provider"), max_length=32, blank=True, default="")
    external_uid = models.CharField(_("external account ID"), max_length=191, blank=True, default="")
    external_username = models.CharField(_("external username"), max_length=255, blank=True, default="")
    person_name = models.CharField(_("person name"), max_length=255, blank=True, default="")
    deleted_user_id = models.BigIntegerField(_("deleted user ID"), null=True, blank=True)
    model = models.CharField(_("model"), max_length=255)
    provider_slug = models.CharField(_("provider"), max_length=32, blank=True, default="")
    provider_name = models.CharField(_("provider name"), max_length=64, blank=True, default="")
    input_tokens = models.PositiveBigIntegerField(_("input tokens"), default=0)
    cache_read_tokens = models.PositiveBigIntegerField(_("cache read tokens"), default=0)
    cache_write_tokens = models.PositiveBigIntegerField(_("cache write tokens"), default=0)
    output_tokens = models.PositiveBigIntegerField(_("output tokens"), default=0)
    reasoning_tokens = models.PositiveBigIntegerField(_("reasoning tokens"), default=0)
    total_tokens = models.PositiveBigIntegerField(_("total tokens"), default=0)
    cost_usd = models.DecimalField(_("cost (USD)"), max_digits=12, decimal_places=6, default=Decimal(0))
    reported_cost_usd = models.DecimalField(
        _("reported cost (USD)"), max_digits=12, decimal_places=6, null=True, blank=True
    )
    cost_reported = models.BooleanField(_("cost reported"), default=False)
    unpriced_tokens = models.PositiveBigIntegerField(_("unpriced tokens"), default=0)
    cache_reported = models.BooleanField(_("cache reported"), default=False)
    cache_saving_usd = models.DecimalField(_("cache saving (USD)"), max_digits=12, decimal_places=6, default=Decimal(0))
    cache_unpriced_tokens = models.PositiveBigIntegerField(_("cache unpriced tokens"), default=0)
    counts_run = models.BooleanField(_("counts its run"), default=False)
    updated_at = models.DateTimeField(_("updated at"), auto_now=True)

    objects = SpendRecordManager()

    NO_PERSON = {"user_id": None, "external_provider": "", "external_uid": "", "external_username": ""}

    class Meta:
        verbose_name = _("Spend record")
        verbose_name_plural = _("Spend records")
        constraints = [
            models.UniqueConstraint(
                fields=["run", "provider_slug", "model"],
                condition=models.Q(task="", run__isnull=False),
                name="spend_run_model_uniq",
            ),
            models.CheckConstraint(condition=models.Q(task="") ^ models.Q(trigger_type=""), name="spend_kind_check"),
        ]
        indexes = [
            models.Index(fields=["occurred_at"], name="spend_occurred_idx"),
            models.Index(fields=["user", "occurred_at"], name="spend_user_occurred_idx"),
            models.Index(fields=["repo_id", "occurred_at"], name="spend_repo_occurred_idx"),
            models.Index(fields=["session", "occurred_at"], name="spend_session_occurred_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.model} {self.cost_usd} ({self.task or self.trigger_type})"

    @staticmethod
    def person_fields(source: Run | Session) -> dict[str, Any]:
        """The person fields of a ``Run`` or ``Session``."""
        return {
            "user_id": source.user_id,
            "external_provider": source.external_provider,
            "external_uid": source.external_uid,
            "external_username": source.external_username,
        }

    @staticmethod
    def entry_fields(entry: LedgerEntry) -> dict[str, Any]:
        """A ledger entry's figures as ``SpendRecord`` fields."""
        return {
            "provider_name": entry.provider_name,
            "input_tokens": entry.input_tokens,
            "cache_read_tokens": entry.cache_read_tokens,
            "cache_write_tokens": entry.cache_write_tokens,
            "output_tokens": entry.output_tokens,
            "reasoning_tokens": entry.reasoning_tokens,
            "total_tokens": entry.total_tokens,
            "cost_usd": entry.cost,
            "reported_cost_usd": entry.reported_cost,
            "cost_reported": entry.cost_reported,
            "unpriced_tokens": entry.unpriced_tokens,
            "cache_reported": entry.cache_reported,
            "cache_saving_usd": entry.cache_saving,
            "cache_unpriced_tokens": entry.cache_unpriced_tokens,
        }


class ReviewEntryState(models.TextChoices):
    """What DAIV last sent for a review entry (``sessions.review_entries``)."""

    UNSENT = "unsent", _("Unsent")
    QUEUED = "queued", _("Queued")
    IN_PROGRESS = "in_progress", _("In progress")
    FINISHED = "finished", _("Finished")
    ABSENT = "absent", _("Absent")

    @classmethod
    def terminal(cls) -> frozenset[str]:
        return frozenset({cls.FINISHED, cls.ABSENT})


class ReviewOutcome(models.TextChoices):
    COMPLETED = "completed", _("Completed")
    ALREADY_REVIEWED = "already_reviewed", _("Already reviewed")
    STOPPED = "stopped", _("Stopped")
    FAILED = "failed", _("Failed")
    WAITING_INPUT = "waiting_input", _("Waiting for input")
    NOT_STARTED = "not_started", _("Not started")
    SUPERSEDED = "superseded", _("Superseded")


class ReviewEntry(models.Model):
    """DAIV's mark on one commit for a code review run: a commit status on GitLab, a check run on GitHub. The rows of
    overlapping reviews of one commit share one platform entry (``sessions.review_entries``)."""

    run = models.ForeignKey(
        Run, on_delete=models.SET_NULL, null=True, blank=True, related_name="review_entries", verbose_name=_("run")
    )
    repo_id = models.CharField(_("repository"), max_length=255)
    merge_request_iid = models.PositiveIntegerField(_("merge request IID"))
    sha = models.CharField(_("commit"), max_length=64, blank=True, default="")
    platform_id = models.BigIntegerField(
        _("platform ID"),
        null=True,
        blank=True,
        help_text=_("GitLab: the pipeline the status was added to. GitHub: the check run's id."),
    )
    started_at = models.DateTimeField(_("started at"), null=True, blank=True)
    superseded = models.BooleanField(_("superseded"), default=False)
    sent_state = models.CharField(
        _("sent state"), max_length=16, choices=ReviewEntryState.choices, default=ReviewEntryState.UNSENT
    )
    sent_outcome = models.CharField(
        _("sent outcome"), max_length=20, choices=ReviewOutcome.choices, blank=True, default=""
    )
    reaction_owed = models.BooleanField(
        _("reaction owed"),
        default=False,
        help_text=_("The merge request's reaction may not match its entries yet; the sweep sets it again."),
    )
    created_at = models.DateTimeField(_("created at"), auto_now_add=True)
    updated_at = models.DateTimeField(_("updated at"), auto_now=True)

    class Meta:
        verbose_name = _("Review entry")
        verbose_name_plural = _("Review entries")
        constraints = [
            models.UniqueConstraint(
                fields=["run", "sha"], condition=models.Q(run__isnull=False), name="review_entry_one_per_run_and_sha"
            )
        ]
        indexes = [
            models.Index(fields=["repo_id", "sha"], name="review_entry_commit_idx"),
            models.Index(
                fields=["sent_state"],
                name="review_entry_unfinished_idx",
                condition=~models.Q(sent_state__in=["finished", "absent"]),
            ),
            models.Index(
                fields=["repo_id", "merge_request_iid"],
                name="review_entry_reaction_owed_idx",
                condition=models.Q(reaction_owed=True),
            ),
        ]

    def __str__(self) -> str:
        return f"Review entry on {self.repo_id}@{self.sha or '?'} ({self.sent_state})"
