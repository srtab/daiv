from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import ClassVar, NamedTuple, Self

from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from django_extensions.db.models import TimeStampedModel

from core.models import LoadStatus
from skills.constants import INVOKED_SKILL_NAME_RE, SKILL_NAME_RE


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
        """The skills stored for everyone. Every read that finds, lists, loads or counts skills starts here."""
        return self.filter(scope=SkillScope.GLOBAL)


class SkillManager(models.Manager.from_queryset(SkillQuerySet)):  # ty: ignore[unsupported-base]
    pass


class Skill(TimeStampedModel):
    """An uploaded skill. Its files are the ZIP ``archive_digest`` names (:class:`skills.storage.SkillArchive`).

    A global skill belongs to the admins as one group: it has no ``user``, and outlives the admin who uploaded it. The
    manager is unfiltered, so that a personal skill's files count as held.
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
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def version(self) -> SkillVersion:
        return SkillVersion(self.pk, self.archive_digest)


class SkillInvocation(TimeStampedModel):
    """One row per skill invocation by the agent.

    Persisted by ``SkillsMiddleware._skill_tool_generator`` after a skill is
    resolved and its body downloaded — i.e. when the agent commits to running
    the skill. Powers the admin counts and 30-day chart on the Skills pages.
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

    class Meta:
        # (name, source, -created) serves the Skills pages' counts and 30-day chart; thread_id, a session
        # transcript's skill links.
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
    def recent_days(cls) -> list[date]:
        """The days the Skills pages count uses over, oldest first: today and the 29 before it."""
        today = timezone.localdate()
        return [today - timedelta(days=ago) for ago in reversed(range(30))]

    @classmethod
    def recent(cls) -> models.QuerySet[SkillInvocation]:
        """The invocations of ``recent_days``."""
        # A range on ``created`` itself, which the (name, source, -created) index serves; ``created__date`` cannot.
        start = datetime.combine(cls.recent_days()[0], time.min)
        return cls.objects.filter(created__gte=timezone.make_aware(start))

    def __str__(self) -> str:
        return f"{self.name} ({self.source}) @ {self.created:%Y-%m-%d %H:%M}"
