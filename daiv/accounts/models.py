from __future__ import annotations

from math import ceil
from typing import TYPE_CHECKING, ClassVar

from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models.functions import Lower
from django.utils.translation import gettext_lazy as _

from django_extensions.db.models import TimeStampedModel

from accounts.managers import PERSON_Q, SERVICE_ACCOUNT_Q, APIKeyManager, UserManager

if TYPE_CHECKING:
    from datetime import datetime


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
        ]

    @property
    def is_admin(self) -> bool:
        return self.role == Role.ADMIN

    @property
    def is_service_account(self) -> bool:
        return self.kind == Kind.SERVICE

    def save(self, *args, **kwargs):
        # normalize_email turns None into "", and a second "" would break the email's unique constraint.
        if self.is_service_account and not self.email:
            self.email = None
        super().save(*args, **kwargs)

    def is_last_active_admin(self) -> bool:
        """Check if this user is the only active admin in the system."""
        if self.role != Role.ADMIN or not self.is_active:
            return False
        return not User.objects.filter(role=Role.ADMIN, is_active=True).exclude(pk=self.pk).exists()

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

    def days_until_expiry(self, now: datetime) -> int | None:
        """Whole days left at ``now``, rounded up: 0 once expired, None when the key never expires."""
        if self.expires_at is None:
            return None
        if now >= self.expires_at:
            return 0
        return ceil((self.expires_at - now).total_seconds() / 86400)
