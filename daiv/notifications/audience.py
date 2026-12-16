"""Who hears a service account's runs.

A service account's run is one whose ``user`` is a service account. Nobody reads a service account's notifications, so
each of its runs gets an audience when it ends: stored once as :class:`~notifications.models.RunAudience` rows and
never recomputed, so every notifier and Needs you read the same people. The audience is the run's eligible
subscribers; with none, it is the admin fallback: every active admin.

In Needs you alone, a waiting question moves with its repository's subscribers: to every active admin while none of its
stored subscribers still subscribes, and back once one does. Nothing is stored or sent when it moves, so each change
that can move one has the people it leaves or reaches recount (:func:`poke_question_holders`).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NamedTuple

from django.db import transaction
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from sessions.models import Run, RunStatus

from accounts.models import User
from codebase.authorization import get_access_level, viewable_repo_ids
from codebase.base import RepoAccessLevel
from codebase.models import ServiceAccountRepository
from notifications.models import RunAudience, publish_unread_changed

if TYPE_CHECKING:
    from sessions.models import Session

logger = logging.getLogger("daiv.notifications")


class SessionAudience(NamedTuple):
    members: list[User]
    fallback: bool


def _stored(run: Run) -> list[User]:
    return list(User.objects.filter(pk__in=RunAudience.objects.filter(run=run).values("user_id")).order_by("pk"))


def eligible_subscribers(run: Run) -> list[User]:
    """The subscribers of ``run``'s session's main repository on its owner's list who are active people and read every
    repository and every fetched submodule of the session now, by pk."""
    session = run.session
    row = ServiceAccountRepository.objects.listed_for(run.user).filter(repo_id=session.repo_id).first()
    if row is None:
        return []
    candidates = list(row.subscribers.people().filter(is_active=True).order_by("pk"))
    if not candidates:
        return []
    repo_ids = {*session.repo_ids(), *session.submodule_repo_ids()}
    return [person for person in candidates if viewable_repo_ids(person, repo_ids) >= repo_ids]


def resolve_audience(run: Run) -> list[User]:
    """The people who hear ``run``: its stored audience, stored now when it has none from its eligible subscribers, or
    every active admin when none is eligible.

    The run's row lock makes the run-end receiver and a notifier that race for one run store one audience between
    them; the lock and the insert sit in a savepoint, so a failure inside an outer transaction rolls back only them.
    Storing a question's subscribers has the admins recount too: until then Needs you listed it to them.
    """
    if stored := _stored(run):
        return stored
    with transaction.atomic():
        list(Run.objects.select_for_update().filter(pk=run.pk).values_list("pk", flat=True))
        if stored := _stored(run):
            return stored
        members = eligible_subscribers(run)
        fallback = not members
        if fallback:
            members = list(User.objects.active_admins())
        RunAudience.objects.bulk_create(
            [RunAudience(run=run, user=member, fallback=fallback) for member in members], ignore_conflicts=True
        )
        if fallback:
            logger.warning("Run %s on %s has no eligible subscriber; every active admin hears it", run.pk, run.repo_id)
        elif run.status == RunStatus.WAITING_INPUT:
            User.poke_active_admins()
        for member in members:
            publish_unread_changed(member.pk)
    return members


def poke_question_holders(**heard: object) -> None:
    """Have everyone between whom a waiting question can move recount Needs you once the transaction commits: the stored
    subscribers of the waiting runs whose ``RunAudience`` rows match ``heard``, and every active admin."""
    waiting = RunAudience.objects.filter(fallback=False, run__status=RunStatus.WAITING_INPUT, **heard)
    members = set(
        RunAudience.objects.filter(run__in=waiting.values("run"), fallback=False).values_list("user_id", flat=True)
    )
    if not members:
        return
    for member_pk in members:
        publish_unread_changed(member_pk)
    User.poke_active_admins()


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


READ_ONLY = gettext_lazy("You can read this session; answering needs write access.")


def subscriber_line(account: User, repos: str) -> str:
    """Why a subscriber got a notification about ``account``'s runs on ``repos``."""
    return _("You get {account}'s runs on {repos} because an admin subscribed you.").format(
        account=account.name, repos=repos
    )


def fallback_line(account: User, repos: str, *, many: bool = False) -> str:
    """Why a fallback admin got a notification about ``account``'s runs on ``repos``; ``many`` when they are several."""
    if many:
        line = _(
            "No subscriber of {repos} can read them, so every admin got this. Add a subscriber on {account}'s page."
        )
    else:
        line = _("No subscriber of {repos} can read it, so every admin got this. Add a subscriber on {account}'s page.")
    return line.format(account=account.name, repos=repos)


def reader_why(account: User, repo: str, reader: User, *, fallback: bool) -> str:
    """The line a notification about ``account``'s session on ``repo`` ends with for ``reader``: the fallback line, or
    the subscriber line, which adds that answering needs write access when ``reader`` can't write ``repo``."""
    if fallback:
        return fallback_line(account, repo)
    line = subscriber_line(account, repo)
    if get_access_level(reader, repo) != RepoAccessLevel.WRITE:
        line = f"{line} {READ_ONLY}"
    return line
