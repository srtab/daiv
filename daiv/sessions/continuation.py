"""Whether a viewer can continue a session from its page, and why not when they can't.

Continuing is what the chat endpoint lets a viewer do: answer, send a message or retry. It takes owning the session
(``Session.objects.by_owner``, admins included) and run access to every repository of it. A viewer who can't gets the
read-only bar in place of the composer, which says why.
"""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

from django.utils.text import get_text_list
from django.utils.translation import gettext as _

from codebase.models import ServiceAccountRepository
from sessions.models import Session

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from accounts.models import User


class Continuation:
    """SYNC ONLY: whether ``user`` can continue ``session``. ``repo_ids`` are the session's repositories, its main one
    first; ``runnable`` holds those ``user`` can run on."""

    def __init__(self, session: Session, user: User, *, repo_ids: Iterable[str], runnable: Collection[str]):
        self.session = session
        self.user = user
        self.unwritable = [repo_id for repo_id in repo_ids if repo_id not in runnable]

    @cached_property
    def owns(self) -> bool:
        if self.user.is_admin or self.session.user_id == self.user.pk:
            return True
        return Session.objects.by_owner(self.user).filter(pk=self.session.pk).exists()

    @cached_property
    def allowed(self) -> bool:
        return not self.unwritable and self.owns

    @property
    def runs_as_you(self) -> bool:
        """Whether the viewer's reply runs as them in place of the service account that owns the session."""
        return self.allowed and self.session.service_account is not None

    @cached_property
    def read_only_reason(self) -> str:
        """What the read-only bar says, or ``""`` when the viewer can continue the session."""
        if self.allowed:
            return ""
        owner = self.session.user
        if self.unwritable and (self.owns or self._subscribed()):
            return _("You can read this session. Answering it needs write access to %(repos)s.") % {
                "repos": get_text_list(self.unwritable, _("and"))
            }
        if owner is None:
            return _("You can read this session. Only admins can answer it.")
        if owner.is_service_account:
            return _(
                "You can read this session. Only %(account)s's subscribers with write access, and admins, "
                "can answer it."
            ) % {"account": owner}
        return _("You can read this session. Only %(owner)s and admins can answer it.") % {"owner": owner}

    def _subscribed(self) -> bool:
        """Whether the owning service account's list subscribes the viewer to the session's main repository."""
        if (account := self.session.service_account) is None:
            return False
        rows = ServiceAccountRepository.objects.listed_for(account).filter(repo_id=self.session.repo_id)
        return rows.filter(subscribers=self.user).exists()
