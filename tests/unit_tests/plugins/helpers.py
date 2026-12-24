from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from plugins.manifest import MANIFEST_PATH, Manifest, ManifestReader
from plugins.models import Plugin, PluginScope, PluginVersion
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.runs import RunPlugin
from plugins.sources import PluginFile
from plugins.storage import PluginArchive

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

COMMIT = "0123456789abcdef0123456789abcdef01234567"


def refusal(call, *args: Any, **kwargs: Any) -> Reason:
    with pytest.raises(PluginRefusedError) as raised:
        call(*args, **kwargs)
    return raised.value.reason


def refused_code(call, *args: Any, **kwargs: Any) -> Code:
    return refusal(call, *args, **kwargs).code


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


def run_plugin(files: Mapping[str, str | bytes], *, executable: Collection[str] = ()) -> RunPlugin:
    """The plugin of ``files``, its archive stored, as a run's set holds it."""
    archive = PluginArchive.build({
        path: PluginFile(content.encode() if isinstance(content, str) else content, executable=path in executable)
        for path, content in files.items()
    })
    archive.store()
    manifest = read(files)
    return RunPlugin(manifest.name, archive.digest, manifest)


def install(user, files: Mapping[str, str | bytes] = FULL_PLUGIN, **source: str) -> Plugin:
    """``user``'s personal plugin of ``files``, stored without a fetch."""
    return _store(files, user=user, **source)


def install_for_everyone(admin, files: Mapping[str, str | bytes] = FULL_PLUGIN, **source: str) -> Plugin:
    """The global plugin of ``files`` that ``admin`` installed, stored without a fetch."""
    return _store(files, scope=PluginScope.GLOBAL, installed_by=admin, **source)


def _store(files: Mapping[str, str | bytes], **fields: Any) -> Plugin:
    manifest = read(files)
    plugin = Plugin.objects.create(**{"name": manifest.name, "url": "https://github.com/owner/repo.git"} | fields)
    plugin.active_version = PluginVersion.objects.create(
        plugin=plugin,
        commit=COMMIT,
        archive_digest="a" * 96,
        manifest_digest=manifest.digest,
        manifest_data=manifest.as_dict(),
    )
    plugin.save()
    return plugin
