from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Generic, TypeVar

from django.contrib.auth.models import UserManager as DjangoUserManager
from django.db import models
from django.utils import timezone

from accounts.crypto import KeyGenerator

if TYPE_CHECKING:
    from datetime import datetime

    from accounts.models import APIKey, User

logger = logging.getLogger("daiv.accounts")

T = TypeVar("T", bound="APIKey")

SERVICE_ACCOUNT_Q = models.Q(kind="service")
PERSON_Q = models.Q(kind="person")
ACTIVE_ADMIN_Q = models.Q(role="admin", is_active=True)
EXPIRES_SOON_DAYS = 14


class UserQuerySet(models.QuerySet["User"]):
    """The only readers of ``User.kind`` besides ``User.is_service_account``; subqueries use the ``Q`` beside them."""

    def service_accounts(self) -> UserQuerySet:
        return self.filter(SERVICE_ACCOUNT_Q)

    def people(self) -> UserQuerySet:
        return self.filter(PERSON_Q)

    def active_admins(self) -> UserQuerySet:
        return self.filter(ACTIVE_ADMIN_Q).order_by("pk")


class UserManager(DjangoUserManager["User"]):
    use_in_migrations = True

    def get_queryset(self) -> UserQuerySet:
        return UserQuerySet(self.model, using=self._db)

    def service_accounts(self) -> UserQuerySet:
        return self.get_queryset().service_accounts()

    def people(self) -> UserQuerySet:
        return self.get_queryset().people()

    def active_admins(self) -> UserQuerySet:
        return self.get_queryset().active_admins()


class APIKeyManager(models.Manager, Generic[T]):  # noqa: UP046
    """
    Manager for the APIKey model.
    """

    key_generator = KeyGenerator()

    async def create_key(self, user: User, name: str, expires_at: datetime | None = None) -> tuple[T, str]:
        key, prefix, hashed_key = self.key_generator.generate()
        obj = await self.acreate(user=user, name=name, expires_at=expires_at, prefix=prefix, hashed_key=hashed_key)
        return obj, key

    async def get_from_key(self, key: str) -> T:
        prefix, _, _ = key.partition(".")

        api_key = await self.get_usable_keys().select_related("user").aget(prefix=prefix)

        if not self.key_generator.verify(key, api_key.hashed_key):
            raise self.model.DoesNotExist("Key is not valid.")
        return api_key

    async def get_active_key(self, key: str) -> T | None:
        """Return the usable key whose user is active, or None if the key can't be used."""
        try:
            api_key = await self.get_from_key(key)
        except self.model.DoesNotExist:
            return None
        if not api_key.user.is_active:
            logger.warning("API key used by an inactive user")
            return None
        return api_key

    def alerting(self, now: datetime) -> models.QuerySet:
        """Service accounts' unrevoked keys in their last ``EXPIRES_SOON_DAYS`` days at ``now``, or past their expiry;
        callers that list or notify them keep the active accounts'."""
        from accounts.models import User

        return self.filter(
            user__in=User.objects.service_accounts(),
            revoked=False,
            expires_at__lte=now + timedelta(days=EXPIRES_SOON_DAYS),
        )

    def get_usable_keys(self) -> models.QuerySet:
        return self.filter(
            models.Q(revoked=False), models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=timezone.now())
        )
