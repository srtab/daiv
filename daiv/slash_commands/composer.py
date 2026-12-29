from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils.text import Truncator

from plugins.models import Plugin
from skills.catalog import SkillCatalog

from codebase.base import Scope
from slash_commands.registry import slash_command_registry

if TYPE_CHECKING:
    from accounts.models import User

# The menu clamps the subtitle to two lines; skill descriptions are written to trigger a
# model and run to Skill's 1024-char limit, so the untrimmed catalog ships kilobytes
# of never-painted text on every chat page render.
DESCRIPTION_CHARS = 240


def composer_command_rows(user: User) -> list[dict[str, str]]:
    """Catalog for the chat composer's "/" autocomplete: the GLOBAL-scope slash commands,
    the skills ``user``'s runs load, their own included, then the skills and commands of every plugin those runs may
    load. A plugin's rows name it under ``plugin``, so the composer can leave out those of one that is switched off.

    Per-repo skills live in the sandbox and cannot be listed at page render, as with ``/help``.
    """
    commands = sorted(
        (
            {"name": cls.command, "description": str(cls.description), "kind": "command"}
            for cls in slash_command_registry.get_commands(scope=Scope.GLOBAL)
        ),
        key=lambda row: row["name"],
    )

    skills = [_row(skill.name, skill.description, "skill") for skill in SkillCatalog.for_user(user.pk).loading.values()]
    parts = [
        _row(part.name, part.description, part.kind.value) | {"plugin": plugin.name}
        for plugin in Plugin.objects.pool_for(user.pk)
        for part in plugin.active_version.manifest.prompts
        if not part.hidden_from_people
    ]
    return [*commands, *skills, *parts]


def _row(name: str, description: str, kind: str) -> dict[str, str]:
    return {"name": name, "description": Truncator(description).chars(DESCRIPTION_CHARS), "kind": kind}
