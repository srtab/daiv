from __future__ import annotations

import json
import logging
import subprocess  # noqa: S404
import uuid
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from django.contrib.messages import get_messages
from django.core.files.storage import default_storage
from django.db import connection
from django.utils import timezone

import pytest
from bs4 import BeautifulSoup
from plugins.manifest import MANIFEST_PATH, Manifest, ManifestReader
from plugins.marketplace_entries import EntryOrigin
from plugins.marketplace_listing import Listing
from plugins.marketplaces import MarketplaceService
from plugins.models import Marketplace, Plugin, PluginScope, PluginVersion
from plugins.platform import InstallerAccess
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.runs import RunPlugin
from plugins.services import FetchStatus, PluginService
from plugins.signals import plugin_changed
from plugins.sources import GitSource, PluginFile
from plugins.storage import PluginArchive
from plugins.tasks import refresh_plugins_cron_task
from plugins.updates import SourceKey
from skills.models import SkillInvocation

from core.models import LoadStatus

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Mapping

    from plugins.user_config import OptionValues

COMMIT = "0123456789abcdef0123456789abcdef01234567"
SKILL = "skills/a/SKILL.md"
NPM = {"source": "npm", "package": "x"}
SERVERS = {"docs": {"type": "http", "url": "https://docs.test/mcp"}}
SECRET = {"type": "string", "title": "Token", "description": "d", "sensitive": True}


def soup(response) -> BeautifulSoup:
    assert response.status_code == 200
    return BeautifulSoup(response.content, "html.parser")


def refresh() -> None:
    refresh_plugins_cron_task.enqueue()


def text_of(plugin: Plugin) -> str:
    """The description of the skill the plugin's active version has."""
    plugin.refresh_from_db()
    return plugin.active_version.manifest.parts[0].description


def problem_of(plugin: Plugin) -> str:
    return Plugin.objects.get(pk=plugin.pk).refresh_problem


def messages_of(caplog) -> list[str]:
    """What the plugins logged at ERROR."""
    records = (record for record in caplog.records if record.name == "daiv.plugins")
    return [record.message for record in records if record.levelno == logging.ERROR]


def source_id() -> str:
    """The marketplace's source, as the logs name it."""
    return SourceKey.of_marketplace(Marketplace.objects.get()).id


class Team:
    """The marketplace ``team-marketplace``, as its authors change it and an admin uses it."""

    def __init__(self, admin, repository, url: str) -> None:
        self.admin = admin
        self.repository = repository
        self.url = url

    def publish(self, *entries: Any, text: str = "", **document: Any) -> str:
        """List ``entries``, and give the plugin ``formatter`` in the repository a skill described by ``text``."""
        files = {f"plugins/formatter/{SKILL}": skill(text)} if text else {}
        return self.repository.commit(marketplace_json(*entries, **document) | files)

    def commit_manifest(self, **fields: Any) -> None:
        """Give the plugin ``formatter`` in the repository a ``plugin.json`` of ``fields``."""
        files = plugin_json(**fields)
        self.repository.commit({f"plugins/formatter/{path}": content for path, content in files.items()})

    def add(self, ref: str = "") -> dict[str, Any]:
        source = GitSource.parse(self.url, ref, platform=InstallerAccess(self.admin).addresses)
        state = MarketplaceService(self.admin).start_add(source).read()
        assert state["status"] == FetchStatus.ADDED
        return state

    def install(self, name: str = "formatter") -> Plugin:
        service = PluginService(self.admin)
        marketplace = Marketplace.objects.get()
        reviewed = service.start_listed_review(EntryOrigin(marketplace.pk, marketplace.name, name)).read()
        assert reviewed["status"] == FetchStatus.REVIEWED, reviewed
        state = service.start_install(reviewed["token"]).read()
        assert state["status"] == FetchStatus.INSTALLED, state
        return Plugin.objects.get(pk=state["plugin_id"])


def toasts(response) -> list[tuple[str, str]]:
    return [(message.level_tag, str(message)) for message in get_messages(response.wsgi_request)]


def refusal(call, *args: Any, **kwargs: Any) -> Reason:
    with pytest.raises(PluginRefusedError) as raised:
        call(*args, **kwargs)
    return raised.value.reason


def refused_code(call, *args: Any, **kwargs: Any) -> Code:
    return refusal(call, *args, **kwargs).code


def text(element) -> str:
    return " ".join(element.get_text(" ").split())


def skill(description: str = "Does it", **frontmatter: str) -> str:
    fields = {"description": description} | {key.replace("_", "-"): value for key, value in frontmatter.items()}
    lines = "\n".join(f"{key}: {value}" for key, value in fields.items())
    return f"---\n{lines}\n---\nBody\n"


def plugin_json(**fields: Any) -> dict[str, str]:
    return {MANIFEST_PATH: json.dumps({"name": "hookify"} | fields)}


def marketplace_json(*plugins: Any, **fields: Any) -> dict[str, str]:
    """A marketplace's one file, listing ``plugins``."""
    document = {"name": "team-marketplace", "owner": {"name": "Ana"}, "plugins": list(plugins)}
    return {".claude-plugin/marketplace.json": json.dumps(document | fields)}


def entry(name: str = "formatter", **fields: Any) -> dict[str, Any]:
    return {"name": name, "source": f"./plugins/{name}"} | fields


def store_marketplace(*plugins: Any, document: Mapping[str, Any] | None = None, **fields: Any) -> Marketplace:
    """A marketplace that lists ``plugins``, stored without a fetch."""
    [content] = marketplace_json(*plugins, **(document or {})).values()
    listing = Listing.read(content.encode())
    now = timezone.now()
    defaults = {
        "name": listing.name,
        "url": "https://gitlab.example.com/team/marketplace.git",
        "document": listing.document,
        "commit": COMMIT,
        "plugin_count": listing.plugin_count,
        "checked_at": now,
        "refreshed_at": now,
    }
    return Marketplace.objects.create(**defaults | fields)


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
    archive = archive_of(files, executable=executable)
    archive.store()
    manifest = read(files)
    return RunPlugin(manifest.name, archive.digest, manifest)


def install_listed(admin, marketplace: Marketplace, listed: str, **fields: Any) -> Plugin:
    """The global plugin ``admin`` installed from ``marketplace``'s entry ``listed``, stored without a fetch."""
    files = plugin_json(name=listed) | {"skills/hello/SKILL.md": skill("Says hello")}
    return install_for_everyone(admin, files, **marketplace.recorded_for(listed) | fields)


def install(user, files: Mapping[str, str | bytes] = FULL_PLUGIN, **fields: Any) -> Plugin:
    """``user``'s personal plugin of ``files``, stored without a fetch."""
    return _store(files, user=user, **fields)


def install_for_everyone(admin, files: Mapping[str, str | bytes] = FULL_PLUGIN, **fields: Any) -> Plugin:
    """The global plugin of ``files`` that ``admin`` installed, stored without a fetch."""
    return _store(files, scope=PluginScope.GLOBAL, installed_by=admin, **fields)


def use(plugin_id: int | None, name: str, **fields: Any) -> SkillInvocation:
    """One use of a plugin's skill ``name``, recorded as of plugin ``plugin_id``."""
    defaults = {"source": "plugin", "repo_slug": "a/b", "thread_id": uuid.uuid4()}
    return SkillInvocation.objects.create(name=name, plugin_id=plugin_id, **defaults | fields)


def stored_archives() -> list[str]:
    return default_storage.listdir("plugins")[1] if default_storage.exists("plugins") else []


def assert_nothing_stored() -> None:
    assert not Plugin.objects.exists()
    assert not PluginVersion.objects.exists()
    assert stored_archives() == []


@contextmanager
def before_the_lock(act: Callable[[], object]) -> Generator[None]:
    """Runs ``act`` once, just before the accounts are locked to store what was fetched."""
    acted = False

    def act_once(execute, sql, params, many, context):
        nonlocal acted
        if not acted and 'FROM "accounts_user"' in sql and "ORDER BY" in sql:
            acted = True
            act()
        return execute(sql, params, many, context)

    with connection.execute_wrapper(act_once):
        yield
    assert acted


def recorded_popen(commands: list):
    popen = subprocess.Popen

    def record(command, **kwargs):
        commands.append(command)
        return popen(command, **kwargs)

    return record


def lose_files(plugin: Plugin) -> None:
    default_storage.delete(PluginArchive.key(plugin.active_version.archive_digest))


def archive_of(files: Mapping[str, str | bytes], *, executable: Collection[str] = ()) -> PluginArchive:
    return PluginArchive.build({
        path: PluginFile(content.encode() if isinstance(content, str) else content, executable=path in executable)
        for path, content in files.items()
    })


def _store(
    files: Mapping[str, str | bytes],
    *,
    option_values: OptionValues | None = None,
    has_files: bool = False,
    **fields: Any,
) -> Plugin:
    manifest = read(files)
    digest = "a" * 96
    if has_files:
        archive = archive_of(files)
        archive.store()
        digest = archive.digest
    plugin = Plugin.objects.create(**{"name": manifest.name, "url": "https://github.com/owner/repo.git"} | fields)
    plugin.active_version = PluginVersion.objects.create(
        plugin=plugin,
        commit=COMMIT,
        archive_digest=digest,
        manifest_digest=manifest.digest,
        manifest_data=manifest.as_dict(),
    )
    plugin.option_values = option_values
    plugin.save()
    plugin_changed.send(sender=Plugin, plugin=plugin, new_server_status=LoadStatus.ACTIVE, server_statuses={})
    return plugin
