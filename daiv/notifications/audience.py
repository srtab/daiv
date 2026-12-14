"""Who hears a service account's runs (AD-6).

A service account's run is one whose ``user`` is a service account. Nobody reads a service account's notifications, so
each of its runs gets an audience when it ends: stored once as :class:`~notifications.models.RunAudience` rows and
never recomputed, so every notifier and Needs you read the same people. Until subscribers exist, every audience is the
admin fallback: every active admin.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NamedTuple

from django.db import transaction
from django.utils.translation import gettext as _

from sessions.models import Run

from accounts.models import User
from notifications.models import RunAudience, publish_unread_changed

if TYPE_CHECKING:
    from sessions.models import Session

logger = logging.getLogger("daiv.notifications")


class SessionAudience(NamedTuple):
    members: list[User]
    fallback: bool


def is_service_account_run(run: Run) -> bool:
    return run.user is not None and run.user.is_service_account


def is_service_account_session(session: Session) -> bool:
    return session.user is not None and session.user.is_service_account


def _stored(run: Run) -> list[User]:
    return list(User.objects.filter(pk__in=RunAudience.objects.filter(run=run).values("user_id")).order_by("pk"))


def resolve_audience(run: Run) -> list[User]:
    """The people who hear ``run``: its stored audience, stored now from every active admin when it has none.

    The run's row lock makes the run-end receiver and a notifier that race for one run store one audience between
    them; the lock and the insert sit in a savepoint, so a failure inside an outer transaction rolls back only them.
    """
    if stored := _stored(run):
        return stored
    with transaction.atomic():
        list(Run.objects.select_for_update().filter(pk=run.pk).values_list("pk", flat=True))
        if stored := _stored(run):
            return stored
        admins = list(User.objects.active_admins())
        RunAudience.objects.bulk_create(
            [RunAudience(run=run, user=admin, fallback=True) for admin in admins], ignore_conflicts=True
        )
        logger.warning("Run %s on %s has no eligible subscriber; every active admin hears it", run.pk, run.repo_id)
        for admin in admins:
            publish_unread_changed(admin.pk)
    return admins


def audience_ids(run: Run) -> set[int]:
    """The pks of the people who hear ``run`` now: its stored audience, else every active admin, as Needs you lists a
    run with no stored audience. Stores nothing."""
    stored = set(RunAudience.objects.filter(run=run).values_list("user_id", flat=True))
    return stored or set(User.objects.active_admins().values_list("pk", flat=True))


def is_fallback(run: Run) -> bool:
    """Whether ``run``'s audience is the admin fallback: its stored members are, or it has none stored."""
    return not RunAudience.objects.filter(run=run, fallback=False).exists()


def session_audience(session: Session) -> SessionAudience:
    """The people who hear a service account's ``session``: the audience of its audience run, the newest ended run its
    account started, else every active admin."""
    run = Run.objects.ended_by_session_owner(session.pk, session.user_id).select_related("user").first()
    if run is None:
        return SessionAudience(list(User.objects.active_admins()), fallback=True)
    return SessionAudience(resolve_audience(run), fallback=is_fallback(run))


def why_line(account: User, repos: str) -> str:
    """The line that tells a fallback admin why they got a service account's notification."""
    return _("{account}'s runs on {repos} reach every admin, so you got this as an admin.").format(
        account=account.name, repos=repos
    )
