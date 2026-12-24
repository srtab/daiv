from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils.text import Truncator

from plugins.runs import RunPlugin
from skills.services import list_global_skills

from codebase.base import Scope
from slash_commands.registry import slash_command_registry

if TYPE_CHECKING:
    from accounts.models import User

# The menu clamps the subtitle to two lines; skill descriptions are written to trigger a
# model and run to GlobalSkill's 1024-char limit, so the untrimmed catalog ships kilobytes
# of never-painted text on every chat page render.
DESCRIPTION_CHARS = 240


def composer_command_rows(user: User) -> list[dict[str, str]]:
    """Catalog for the chat composer's "/" autocomplete: the GLOBAL-scope slash commands,
    the global skills, then the skills and commands of the plugins ``user``'s runs load.

    Per-repo skills live in the sandbox and cannot be listed at page render, as with ``/help``.
    """
    commands = sorted(
        (
            {"name": cls.command, "description": str(cls.description), "kind": "command"}
            for cls in slash_command_registry.get_commands(scope=Scope.GLOBAL)
        ),
        key=lambda row: row["name"],
    )

    skills = [("skill", name, description) for name, description in list_global_skills().items()]
    parts = [
        (part.kind.value, part.name, part.description)
        for plugin in RunPlugin.for_user(user.pk)
        for part in plugin.manifest.parts
        if not part.hidden_from_people
    ]
    return commands + [
        {"name": name, "description": Truncator(description).chars(DESCRIPTION_CHARS), "kind": kind}
        for kind, name, description in [*skills, *parts]
    ]
