from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from plugins.manifest import MANIFEST_PATH, Manifest, ManifestReader
from plugins.models import Plugin, PluginVersion
from plugins.sources import PluginFile

if TYPE_CHECKING:
    from collections.abc import Mapping

COMMIT = "0123456789abcdef0123456789abcdef01234567"


def skill(description: str = "Does it", **frontmatter: str) -> str:
    fields = {"description": description} | {key.replace("_", "-"): value for key, value in frontmatter.items()}
    lines = "\n".join(f"{key}: {value}" for key, value in fields.items())
    return f"---\n{lines}\n---\nBody\n"


def plugin_json(**fields: Any) -> dict[str, str]:
    return {MANIFEST_PATH: json.dumps({"name": "hookify"} | fields)}


def read(files: Mapping[str, str | bytes], *, folder_name: str = "repo", **kwargs: Any) -> Manifest:
    contents = {
        path: PluginFile(content.encode() if isinstance(content, str) else content, executable=False)
        for path, content in files.items()
    }
    return ManifestReader(contents, folder_name=folder_name, **kwargs).read()


FULL_PLUGIN = (
    plugin_json(
        version="1.2.0",
        description="Writes hooks",
        author={"name": "Ana"},
        homepage="https://example.com/hookify",
        mcpServers={"local": {"command": "node"}, "remote": {"type": "http", "url": "https://mcp.example.com"}},
        lspServers={"py": {"command": "pyright", "extensionToLanguage": {".py": "python"}}},
    )
    | {f"skills/s{number}/SKILL.md": skill(f"Skill {number}") for number in range(8)}
    | {
        "skills/s8/SKILL.md": skill("Hidden", disable_model_invocation="true"),
        "skills/s9/SKILL.md": skill("Unlisted", user_invocable="false"),
        "commands/list.md": skill("Lists rules"),
        "hooks/hooks.json": "{}",
        "agents/checker.md": skill("Checks"),
    }
)


def install(user, files: Mapping[str, str | bytes] = FULL_PLUGIN, **source: str) -> Plugin:
    """``user``'s plugin of ``files``, stored without a fetch."""
    manifest = read(files)
    source = {"url": "https://github.com/owner/repo.git"} | source
    plugin = Plugin.objects.create(user=user, name=manifest.name, **source)
    plugin.active_version = PluginVersion.objects.create(
        plugin=plugin,
        commit=COMMIT,
        archive_digest="a" * 96,
        manifest_digest=manifest.digest,
        manifest_data=manifest.as_dict(),
    )
    plugin.save()
    return plugin
