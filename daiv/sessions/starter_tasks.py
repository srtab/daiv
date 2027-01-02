"""The starter tasks a new session offers above its empty message box."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.utils.translation import gettext as _

from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings

if TYPE_CHECKING:
    from collections.abc import Iterable


@dataclass(frozen=True)
class StarterTask:
    """One task: picking it puts ``before_cursor`` and ``after_cursor`` in the message box, with the cursor between."""

    label: str
    icon: str
    before_cursor: str
    after_cursor: str = ""
    command: str = ""
    # Its text names something only one repository has, such as a merge request's number.
    one_repository: bool = False

    @classmethod
    def offered(cls, command_rows: Iterable[dict[str, str]]) -> list[StarterTask]:
        """Every task but those whose command is not in ``command_rows``, the commands the person's runs load."""
        loaded = {row["name"] for row in command_rows}
        return [task for task in cls._all() if not task.command or task.command in loaded]

    @classmethod
    def _all(cls) -> list[StarterTask]:
        on_github = codebase_settings.CLIENT == GitPlatform.GITHUB
        bug, happens, should_happen = _("Fix this bug."), _("What happens:"), _("What should happen:")
        return [
            cls(
                _("Explain this repository"),
                "magnifying-glass",
                _("Explain how this repository is structured and where to start reading."),
            ),
            cls(_("Plan a change"), "list-bullet", "/plan ", command="plan"),
            cls(_("Fix a bug"), "exclamation-circle", f"{bug}\n\n{happens} ", f"\n{should_happen} "),
            cls(
                _("Review a pull request") if on_github else _("Review a merge request"),
                "merge-request",
                "/code-review ",
                command="code-review",
                one_repository=True,
            ),
        ]
