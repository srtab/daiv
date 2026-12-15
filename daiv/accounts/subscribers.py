"""The subscribers of a repository on a service account's list as an admin sees them: chips on the account's page, and
the people its subscriber picker offers, each with what they can do on the repository."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db.models import Q
from django.utils.translation import gettext as _

from accounts.models import User
from accounts.templatetags.avatar_tags import user_color_index, user_initials
from codebase.authorization import RepositoryStanding, repository_standings
from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings

if TYPE_CHECKING:
    from collections.abc import Iterable

    from codebase.models import ServiceAccountRepository

_CANT_READ = (RepositoryStanding.UNREADABLE, RepositoryStanding.UNLINKED)


@dataclass(frozen=True)
class Candidate:
    """A person the picker lists: selectable with ``hint`` under their name, or greyed with ``reason``."""

    user: User
    standing: RepositoryStanding
    hint: str
    reason: str

    @property
    def selectable(self) -> bool:
        return not self.reason

    def chip(self) -> dict:
        """The chip the page shows until the server's answer replaces it."""
        return RepositorySubscribers.chip(self.user, self.standing)


class RepositorySubscribers:
    """One listed repository's subscribers, and the people who may join them."""

    def __init__(self, row: ServiceAccountRepository):
        self.row = row

    @staticmethod
    def chip(user: User, standing: RepositoryStanding) -> dict:
        """A subscriber's chip; an inactive person's tag outranks a missing read."""
        if not user.is_active:
            tag, warn = _("inactive"), True
        elif standing in _CANT_READ:
            tag, warn = _("can't read now"), True
        elif standing == RepositoryStanding.READ:
            tag, warn = _("read-only"), False
        else:
            tag, warn = "", False
        return {
            "id": user.pk,
            "name": str(user),
            "initials": user_initials(user),
            "color_index": user_color_index(user),
            "tag": tag,
            "warn": warn,
        }

    def chips(self) -> list[dict]:
        """Every subscriber's chip, by name then pk."""
        subscribers = sorted(self.row.subscribers.all(), key=lambda user: (str(user).casefold(), user.pk))
        standings = repository_standings(subscribers, self.row.repo_id)
        return [self.chip(user, standings[user.pk]) for user in subscribers]

    def chip_of(self, user: User) -> dict:
        return self.chip(user, repository_standings([user], self.row.repo_id)[user.pk])

    def candidates(self, query: str, *, exclude: Iterable[int], limit: int) -> list[Candidate]:
        """Active people whose username, email or name holds ``query``, but not ``exclude`` or a subscriber, ``limit``
        at most."""
        users = list(
            User.objects
            .people()
            .filter(is_active=True)
            .filter(Q(username__icontains=query) | Q(email__icontains=query) | Q(name__icontains=query))
            .exclude(pk__in=[*exclude, *self.row.subscribers.values_list("pk", flat=True)])
            .order_by("username")[:limit]
        )
        standings = repository_standings(users, self.row.repo_id)
        return [self._candidate(user, standings[user.pk]) for user in users]

    def _candidate(self, user: User, standing: RepositoryStanding) -> Candidate:
        hint = reason = ""
        if standing == RepositoryStanding.UNLINKED:
            if codebase_settings.CLIENT == GitPlatform.GITHUB:
                reason = _("No GitHub account linked")
            else:
                reason = _("No GitLab account linked")
        elif standing == RepositoryStanding.UNREADABLE:
            reason = _("Can't read %(repo)s") % {"repo": self.row.repo_id}
        elif standing == RepositoryStanding.READ:
            hint = _("%(email)s · read-only") % {"email": user.email}
        else:
            hint = user.email or ""
        return Candidate(user=user, standing=standing, hint=hint, reason=reason)
