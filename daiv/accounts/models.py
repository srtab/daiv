from __future__ import annotations

from functools import partial
from math import ceil
from typing import TYPE_CHECKING, ClassVar, Literal

from django.contrib.auth.models import AbstractUser
from django.db import models, transaction
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from django_extensions.db.models import TimeStampedModel

from accounts.managers import EXPIRES_SOON_DAYS, PERSON_Q, SERVICE_ACCOUNT_Q, APIKeyManager, UserManager
from core import ui_events
from core.languages import language_choices
from core.models import ThinkingLevelChoices
from core.site_settings import site_settings

if TYPE_CHECKING:
    from datetime import datetime

KeyExpiry = Literal["revoked", "expired", "expiring", "dated", "never"]


class Role(models.TextChoices):
    ADMIN = "admin", _("Admin")
    MEMBER = "member", _("Member")


class Kind(models.TextChoices):
    PERSON = "person", _("Person")
    SERVICE = "service", _("Service account")


class User(AbstractUser):
    email = models.EmailField(_("email address"), unique=True, null=True)  # noqa: DJ001
    name = models.CharField(_("name"), max_length=128, blank=True)
    role = models.CharField(_("role"), max_length=10, choices=Role.choices, default=Role.MEMBER)
    kind = models.CharField(_("kind"), max_length=10, choices=Kind.choices, default=Kind.PERSON)
    default_agent_model = models.CharField(_("default agent model"), max_length=255, blank=True, default="")
    default_agent_thinking_level = models.CharField(
        _("default agent thinking level"), max_length=20, blank=True, default="", choices=ThinkingLevelChoices.choices
    )
    default_model_failing_since = models.DateTimeField(_("default model failing since"), null=True, blank=True)
    language = models.CharField(
        pgettext_lazy("interface language", "language"), max_length=16, blank=True, default="", choices=language_choices
    )

    objects: ClassVar[UserManager] = UserManager()

    class Meta(AbstractUser.Meta):
        constraints = [
            models.CheckConstraint(
                condition=PERSON_Q | models.Q(role=Role.MEMBER), name="accounts_service_account_is_member"
            ),
            models.CheckConstraint(
                condition=PERSON_Q | models.Q(email__isnull=True), name="accounts_service_account_has_no_email"
            ),
            models.CheckConstraint(
                condition=SERVICE_ACCOUNT_Q | (models.Q(email__isnull=False) & ~models.Q(email="")),
                name="accounts_person_has_email",
            ),
            models.UniqueConstraint(
                Lower("name"), condition=SERVICE_ACCOUNT_Q, name="accounts_service_account_name_unique"
            ),
            models.CheckConstraint(
                condition=SERVICE_ACCOUNT_Q
                | (
                    models.Q(default_agent_model="")
                    & models.Q(default_agent_thinking_level="")
                    & models.Q(default_model_failing_since__isnull=True)
                ),
                name="accounts_person_has_no_defaults",
            ),
        ]

    @property
    def is_admin(self) -> bool:
        return self.role == Role.ADMIN

    @property
    def is_service_account(self) -> bool:
        return self.kind == Kind.SERVICE

    @property
    def reader_language(self) -> str:
        """The language this person's pages, and the text DAIV writes for them, are in."""
        return site_settings.reader_language(self.language)

    @property
    def handle(self) -> str:
        """The username, or a service account's name, as its username is generated."""
        return self.name if self.is_service_account else self.username

    @property
    def cant_run(self) -> bool:
        """An active service account whose default model DAIV refuses its new jobs for."""
        return self.is_service_account and self.is_active and self.default_model_failing_since is not None

    def open_default_model_streak(self) -> bool:
        """Start the failure streak of this service account's default model unless one is open; returns whether it
        started. ``default_model_failing_since`` is reloaded either way, as it keys the admins' notice."""
        accounts = User.objects.service_accounts().filter(pk=self.pk)
        opened = bool(
            accounts.filter(default_model_failing_since__isnull=True).update(default_model_failing_since=timezone.now())
        )
        self.default_model_failing_since = accounts.values_list("default_model_failing_since", flat=True).first()
        if opened:
            self.poke_active_admins()
        return opened

    def end_default_model_streak(self) -> bool:
        """End the failure streak of this service account's default model; returns whether one was open."""
        ended = bool(
            User.objects.filter(pk=self.pk, default_model_failing_since__isnull=False).update(
                default_model_failing_since=None
            )
        )
        self.default_model_failing_since = None
        if ended:
            self.poke_active_admins()
        return ended

    def lists_admin_alerts(self) -> bool:
        """Whether this account puts items in the admins' Needs you while active: a failing default model, or a key in
        its last days or past its expiry."""
        return self.default_model_failing_since is not None or self.api_keys.alerting(timezone.now()).exists()  # ty: ignore[missing-attribute]

    @staticmethod
    def poke_active_admins() -> None:
        """Have every active admin's readers recount Needs you once the caller's transaction commits: a queryset
        update sends no ``post_save``."""
        for admin_pk in User.objects.active_admins().values_list("pk", flat=True):
            transaction.on_commit(partial(ui_events.publisher.notifications_changed, admin_pk))

    def save(self, *args, **kwargs):
        # normalize_email turns None into "", and a second "" would break the email's unique constraint.
        if self.is_service_account and not self.email:
            self.email = None  # ty: ignore[invalid-assignment]
        super().save(*args, **kwargs)

    def forget_other_addresses(self) -> None:
        """Drop every ``EmailAddress`` but this account's: allauth sends codes that confirm access to any verified
        one, and lets no passkey be added while any is unverified."""
        from allauth.account.models import EmailAddress

        EmailAddress.objects.filter(user=self).exclude(email=(self.email or "").lower()).delete()

    def is_last_active_admin(self) -> bool:
        """Check if this user is the only active admin in the system."""
        if self.role != Role.ADMIN or not self.is_active:
            return False
        return not User.objects.active_admins().exclude(pk=self.pk).exists()

    def __str__(self):
        return self.get_full_name() or self.name or self.username or self.email


class APIKey(TimeStampedModel):
    """
    API Key model to allow users to authenticate with the API.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(_("name"), max_length=128, blank=True)
    prefix = models.CharField(_("prefix"), max_length=8, unique=True)
    hashed_key = models.CharField(_("API Key"), max_length=256, unique=True)
    expires_at = models.DateTimeField(_("expires at"), null=True, blank=True)
    revoked = models.BooleanField(_("revoked"), default=False)

    objects: APIKeyManager[APIKey] = APIKeyManager()

    class Meta:
        verbose_name = _("API Key")
        verbose_name_plural = _("API Keys")

    def __str__(self):
        return f"{self.name} ({self.user})"

    def revoke(self) -> None:
        """Revoke the key, and have the admins recount Needs you when it was alerting them."""
        alerting = APIKey.objects.alerting(timezone.now()).filter(pk=self.pk).exists()
        self.revoked = True
        self.save(update_fields=["revoked"])
        if alerting:
            User.poke_active_admins()

    def expiry_state(self, now: datetime) -> KeyExpiry:
        """Where the key stands at ``now``; ``dated`` is an expiry more than ``EXPIRES_SOON_DAYS`` days away."""
        if self.revoked:
            return "revoked"
        days_left = self.days_until_expiry(now)
        if days_left is None:
            return "never"
        if days_left == 0:
            return "expired"
        return "expiring" if days_left <= EXPIRES_SOON_DAYS else "dated"

    def days_until_expiry(self, now: datetime) -> int | None:
        """Whole days left at ``now``, rounded up: 0 once expired, None when the key never expires."""
        if self.expires_at is None:
            return None
        if now >= self.expires_at:
            return 0
        return ceil((self.expires_at - now).total_seconds() / 86400)
