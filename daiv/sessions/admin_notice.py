"""Why a service account's session reached an admin as an admin, for the notice on its page."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.utils.translation import gettext as _

from codebase.models import ServiceAccountRepository
from sessions.models import RunStatus

if TYPE_CHECKING:
    from accounts.models import User
    from sessions.models import Run, Session


@dataclass(frozen=True)
class AdminNotice:
    """That a service account's session reached every admin: the ``account``, and the ``text`` saying why."""

    account: User
    text: str

    @classmethod
    def for_viewer(cls, session: Session, runs: list[Run], viewer: User) -> AdminNotice | None:
        """The notice ``session``'s page shows ``viewer``, or ``None`` for anyone but an admin. ``runs`` are the
        session's, oldest first. SYNC ONLY.

        A service account's waiting question, in whoever's session, is followed as Needs you follows it: the notice
        shows while the admins hold it. Otherwise it shows on an account's session while its audience is the admin
        fallback: no ended run of the account's yet, or a newest one whose stored audience is the fallback or missing.
        """
        if not viewer.is_admin:
            return None
        newest = runs[-1] if runs else None
        if newest is not None and newest.status == RunStatus.WAITING_INPUT and newest.service_account is not None:
            if not newest.admins_hold_question():
                return None
            return cls(newest.service_account, cls._question_text(session, newest, newest.service_account))
        if (account := session.service_account) is None:
            return None
        ended = (run for run in reversed(runs) if run.user_id == account.pk and run.status in RunStatus.terminal())
        audience_run = next(ended, None)
        if audience_run is not None and audience_run.audience.filter(fallback=False).exists():  # ty: ignore[missing-attribute]
            return None
        return cls(account, cls._fallback_text(session, account))

    @classmethod
    def _question_text(cls, session: Session, question: Run, account: User) -> str:
        if not ServiceAccountRepository.objects.listed_for(account).filter(repo_id=session.repo_id).exists():
            return _("%(repo)s is no longer on %(account)s's list, so every admin can see its question.") % {
                "repo": session.repo_id,
                "account": account.name,
            }
        if question.audience.filter(fallback=True).exists():  # ty: ignore[missing-attribute]
            return cls._fallback_text(session, account)
        return _(
            "Nobody who was asked this question is an active subscriber of %(repo)s now, so every admin can see it."
        ) % {"repo": session.repo_id}

    @staticmethod
    def _fallback_text(session: Session, account: User) -> str:
        return _(
            "No subscriber of %(repo)s can read it, so DAIV asked every admin. Add a subscriber on %(account)s's page "
            "so the right person hears next time."
        ) % {"repo": session.repo_id, "account": account.name}
