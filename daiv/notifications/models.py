import uuid
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models, transaction
from django.utils import timezone
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _

from django_extensions.db.models import TimeStampedModel
from sessions.models import RunStatus

from codebase.models import ServiceAccountRepository
from core import ui_events
from notifications.choices import ChannelType, DeliveryStatus, EnvelopeStatus, EventType
from notifications.classification.envelopes import validate_actionable

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any


def publish_unread_changed(user_id) -> None:
    """Poke the recipient's nav readers to recompute their unread and Needs-you counts.

    Deferred to commit so the reader's recount cannot run against a snapshot that
    predates the write; outside a transaction ``on_commit`` fires straight away.
    Called from every site that changes unread state — the model methods below and
    ``services.create_notification`` — rather than from the views on top of them, so
    a new caller can't silently leave the badge stale.
    """
    transaction.on_commit(lambda: ui_events.publisher.notifications_changed(user_id))


class Notification(TimeStampedModel):
    """An in-app notification addressed to a single user.

    Each notification may have one or more NotificationDelivery rows,
    one per channel through which delivery was attempted.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications", verbose_name=_("recipient")
    )
    event_type = models.CharField(_("event type"), max_length=64, choices=EventType.choices)
    source_type = models.CharField(_("source type"), max_length=64, blank=True, default="")
    source_id = models.CharField(_("source id"), max_length=128, blank=True, default="")
    subject = models.CharField(_("subject"), max_length=255)
    body = models.TextField(_("body"))
    link_url = models.CharField(_("link URL"), max_length=500, blank=True, default="")
    # DjangoJSONEncoder (not the stock encoder) so payload builders can put
    # gettext_lazy proxies, datetimes, Decimals, and UUIDs in the context without each
    # call site remembering to coerce — the alternative was a silent save failure.
    context = models.JSONField(_("context"), default=dict, blank=True, encoder=DjangoJSONEncoder)
    language = models.CharField(
        _("language"),
        max_length=16,
        blank=True,
        default="",
        help_text=_("The language the subject, body and context are written in; empty for English."),
    )
    read_at = models.DateTimeField(_("read at"), null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["recipient", "read_at"], name="notif_recipient_read_idx"),
            models.Index(fields=["recipient", "-created"], name="notif_recipient_created_idx"),
        ]
        constraints = [
            # Exactly-once per (recipient, source, event_type) across the per-run and batch events:
            # racing emits and the re-drive backstop all elect one DB winner; the loser is swallowed.
            models.UniqueConstraint(
                fields=["recipient", "source_type", "source_id", "event_type"],
                condition=models.Q(
                    event_type__in=[
                        EventType.JOB_BATCH_FINISHED,
                        EventType.JOB_FINISHED,
                        EventType.SCHEDULE_FINISHED,
                        EventType.PIPELINE_WATCH_EXHAUSTED,
                        EventType.SCHEDULE_DISPATCH_FAILED,
                        EventType.INBOX_PAUSED,
                        EventType.SERVICE_ACCOUNT_MODEL_REFUSED,
                        EventType.SERVICE_ACCOUNT_KEY_EXPIRING,
                        EventType.SERVICE_ACCOUNT_KEY_EXPIRED,
                        EventType.PLUGIN_MESSAGE_BLOCKED,
                    ]
                ),
                name="notif_unique_per_source_recipient",
            )
        ]
        ordering = ["-created"]

    def __str__(self) -> str:
        return f"{self.event_type} → {self.recipient_id}"

    @classmethod
    def fit_subject(cls, render: Callable[[dict[str, Any]], str], **values: Any) -> str:
        """The subject ``render`` gives for ``values``, its longest texts cut until the column holds it, so it still
        says what happened."""
        limit = cls._meta.get_field("subject").max_length  # ty: ignore[missing-union-attribute]
        room = max(len(value) for value in values.values() if isinstance(value, str))
        while len(subject := render(values)) > limit and room > 1:  # ty: ignore[unsupported-operator]
            room -= 1
            values = {
                key: Truncator(value).chars(room) if isinstance(value, str) else value for key, value in values.items()
            }
        return subject[:limit]

    @property
    def is_read(self) -> bool:
        return self.read_at is not None

    def mark_as_read(self) -> None:
        """Mark this notification as read, idempotently."""
        if self.read_at is None:
            self.read_at = timezone.now()
            self.save(update_fields=["read_at", "modified"])
            publish_unread_changed(self.recipient_id)

    def mark_as_unread(self) -> None:
        """Mark this notification unread again, idempotently."""
        if self.read_at is not None:
            self.read_at = None
            self.save(update_fields=["read_at", "modified"])
            publish_unread_changed(self.recipient_id)

    @classmethod
    def mark_all_read_for(cls, user) -> int:
        return cls.mark_read_matching(user, models.Q())

    @classmethod
    def mark_read_matching(cls, user, condition: models.Q) -> int:
        """Mark ``user``'s unread notifications matching ``condition`` read in one ``UPDATE``; returns how many."""
        now = timezone.now()
        unread = cls.objects.filter(condition, recipient=user, read_at__isnull=True)
        marked = unread.update(read_at=now, modified=now)
        if marked:
            publish_unread_changed(user.pk)
        return marked


class NotificationDelivery(TimeStampedModel):
    """Tracks the delivery of a notification through a specific channel.

    At most one delivery per (notification, channel_type) pair.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    notification = models.ForeignKey(
        Notification, on_delete=models.CASCADE, related_name="deliveries", verbose_name=_("notification")
    )
    channel_type = models.CharField(_("channel type"), max_length=32, choices=ChannelType.choices)
    address = models.CharField(_("address"), max_length=255)
    status = models.CharField(
        _("status"), max_length=16, choices=DeliveryStatus.choices, default=DeliveryStatus.PENDING
    )
    attempts = models.PositiveIntegerField(_("attempts"), default=0)
    last_attempted_at = models.DateTimeField(_("last attempted at"), null=True, blank=True)
    delivered_at = models.DateTimeField(_("delivered at"), null=True, blank=True)
    error_message = models.TextField(_("error message"), blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["notification", "channel_type"], name="notif_delivery_unique_channel"),
            models.CheckConstraint(
                condition=~models.Q(status=DeliveryStatus.SENT) | models.Q(delivered_at__isnull=False),
                name="notif_delivery_sent_has_delivered_at",
            ),
        ]
        indexes = [models.Index(fields=["status", "last_attempted_at"], name="notif_delivery_status_idx")]

    def __str__(self) -> str:
        return f"{self.channel_type}:{self.status}"

    def mark_sent(self) -> None:
        """Record a successful delivery."""
        self.status = DeliveryStatus.SENT
        self.delivered_at = timezone.now()
        self.error_message = ""
        self.save(update_fields=["status", "delivered_at", "error_message", "modified"])

    def mark_failed(self, error: str) -> None:
        """Record a permanent or max-attempts failure."""
        self.status = DeliveryStatus.FAILED
        self.error_message = error
        self.save(update_fields=["status", "error_message", "modified"])

    def mark_skipped(self, reason: str) -> None:
        """Record that delivery was skipped (unknown channel, no binding, etc.)."""
        self.status = DeliveryStatus.SKIPPED
        self.error_message = reason
        self.save(update_fields=["status", "error_message", "modified"])


class UserChannelBinding(TimeStampedModel):
    """Maps a user to a verified delivery address on a notification channel.

    Used during notification creation to resolve the recipient address
    for each requested channel.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="channel_bindings", verbose_name=_("user")
    )
    channel_type = models.CharField(_("channel type"), max_length=32, choices=ChannelType.choices)
    address = models.CharField(_("address"), max_length=255)
    extra_config = models.JSONField(_("extra config"), default=dict, blank=True)
    is_verified = models.BooleanField(_("verified"), default=False)
    verified_at = models.DateTimeField(_("verified at"), null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "channel_type", "address"], name="user_channel_binding_unique"),
            models.CheckConstraint(
                condition=models.Q(is_verified=False) | models.Q(verified_at__isnull=False),
                name="user_channel_binding_verified_has_timestamp",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user_id}:{self.channel_type}:{self.address}"


class RunAudienceQuerySet(models.QuerySet["RunAudience"]):
    def hearing_now(self) -> models.QuerySet[RunAudience]:
        """The members who hear their run now: everyone stored, but for a waiting question only those stored as
        subscribers who are active and subscribe to the session's main repository on the account's list. With none,
        every active admin hears it."""
        listed = ServiceAccountRepository.objects.on_platform().filter(
            service_account=models.OuterRef("run__user"),
            repo_id=models.OuterRef("run__session__repo_id"),
            subscribers=models.OuterRef("user"),
        )
        return self.filter(
            ~models.Q(run__status=RunStatus.WAITING_INPUT)
            | models.Q(models.Exists(listed), fallback=False, user__is_active=True)
        )


class RunAudience(models.Model):
    """One person who hears a service account's run: its notifications and its Needs you item.

    Stored once, when the run ends, by :func:`notifications.audience.resolve_audience`, and never recomputed, so every
    notifier and Needs you read the same people. A waiting question alone follows today's subscriptions
    (:meth:`RunAudienceQuerySet.hearing_now`). ``fallback`` marks a member the admin fallback chose.
    """

    run = models.ForeignKey(
        "agent_sessions.Run", on_delete=models.CASCADE, related_name="audience", verbose_name=_("run")
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+", verbose_name=_("user")
    )
    fallback = models.BooleanField(_("fallback"), default=False)
    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)

    objects = RunAudienceQuerySet.as_manager()

    class Meta:
        verbose_name = _("Run audience member")
        verbose_name_plural = _("Run audience members")
        constraints = [models.UniqueConstraint(fields=["run", "user"], name="run_audience_unique_member")]

    def __str__(self) -> str:
        return f"{self.user_id} hears run {self.run_id}"


class RunEnvelope(models.Model):
    """The structured classification of a completed ``Run``.

    The sole store of a run's classification (``status`` / ``count`` / ``summary`` /
    ``actionable[]``), OneToOne to its run. The ``run.envelope`` reverse accessor raises
    ``DoesNotExist`` while the run is still classifying. It is **not** a throughput/merge
    record — that is ``codebase.MergeMetric`` (AD-10), which this model never touches.
    """

    run = models.OneToOneField(
        "agent_sessions.Run", on_delete=models.CASCADE, related_name="envelope", verbose_name=_("run")
    )
    # No default: the classifier (Story 1.3) always sets a status; an unset value is invalid.
    status = models.CharField(_("status"), max_length=16, choices=EnvelopeStatus.choices, db_index=True)
    count = models.PositiveIntegerField(_("count"), default=0)
    # The classifier's one-line gloss — distinct from ``Run.result_summary`` (the full
    # agent-response fallback); do not conflate the two.
    summary = models.TextField(_("summary"), blank=True, default="")
    # The house list-JSON idiom (cf. ``codebase.topics``). The item contract lives in
    # ``notifications.classification.envelopes`` (enforced by ``clean()``); never store filterable state inside.
    actionable = models.JSONField(_("actionable"), default=list, blank=True)
    # Mirrors ``Run.created_at``; supports Feed freshness/ordering and leaves room for a later
    # composite ``["status", "-created_at"]`` index without a rewrite.
    created_at = models.DateTimeField(_("created at"), default=timezone.now, editable=False)

    class Meta:
        # Kept from sessions so the model move issued no SQL; a rename breaks pods still on the old code mid-deploy.
        db_table = "agent_sessions_runenvelope"
        verbose_name = _("Run Envelope")
        verbose_name_plural = _("Run Envelopes")
        # ``-id`` tiebreaker keeps Feed ordering/pagination deterministic when envelopes
        # share a ``created_at`` (cf. RunManager's ("-created_at", "-id") ordering).
        ordering = ["-created_at", "-id"]
        constraints = [
            # DB-level enum enforcement (``choices=`` alone is not enforced, and
            # ``.aupdate()``/raw writes bypass field validation). References
            # ``EnvelopeStatus.values`` directly so the constraint cannot drift.
            models.CheckConstraint(
                condition=models.Q(status__in=EnvelopeStatus.values), name="run_envelope_status_valid"
            )
        ]

    def __str__(self) -> str:
        return f"Envelope({self.status}) for run {self.run_id}"

    def save(self, *args, **kwargs):
        """Keep ``count`` a derived mirror of ``len(actionable)``.

        ``count`` is a queryable column (the Feed badge) but never an independently-authored value:
        deriving it here means no writer — an admin edit, a data fix, a future second producer — can
        persist a count that disagrees with the list.
        """
        self.count = len(self.actionable)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
            if "actionable" in update_fields:
                update_fields.add("count")
                kwargs["update_fields"] = update_fields
        super().save(*args, **kwargs)

    def clean(self) -> None:
        """Enforce the ``actionable[]`` contract and the FR-5 status<->actionable coherence invariant.

        Defense-in-depth at the model boundary: the Story 1.3 classifier already guarantees these,
        but ``full_clean()`` should independently reject an incoherent envelope so an admin edit, a
        raw ``RunEnvelope(...)`` build, or a future second writer cannot persist one. Both directions
        of the found-issues invariant are enforced here; ``count`` is kept coherent in ``save()``.
        """
        super().clean()
        validate_actionable(self.actionable)
        if self.status == EnvelopeStatus.FOUND_ISSUES and not self.actionable:
            raise ValidationError({"actionable": "A found-issues envelope must list at least one actionable item."})
        if self.status != EnvelopeStatus.FOUND_ISSUES and self.actionable:
            raise ValidationError({"actionable": "Only a found-issues envelope may carry actionable items."})
