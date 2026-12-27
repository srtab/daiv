from __future__ import annotations

from django.db import ProgrammingError

import pytest
from mcp_connectors.models import MCPServer
from plugins.manifest import Manifest
from plugins.models import Plugin, PluginVersion
from plugins.reasons import Code
from plugins.runs import RunPlugin
from plugins.upgrades import SkippedServersUpgrade

from tests.unit_tests.plugins.helpers import COMMIT, archive_of, plugin_json, read, skill

pytestmark = pytest.mark.django_db

FILES = plugin_json(
    mcpServers={
        "docs": {"type": "http", "url": "https://mcp.example.com"},
        "home": {"type": "http", "url": "https://mcp.example.com/${HOME}"},
    }
) | {"skills/review/SKILL.md": skill()}


def stored_before(user, *, archived: bool = True) -> Plugin:
    """The plugin of ``FILES`` as the release before plugin MCP servers stored it."""
    data = read(FILES).as_dict()
    data["parts"] = [part for part in data["parts"] if "server" not in part]
    data["skipped"] = [
        {"kind": "mcp_server", "path": "p", "name": name, "reason": {"code": Code.MCP_SERVERS.value, "params": {}}}
        for name in ("docs", "home")
    ]
    archive = archive_of(FILES)
    if archived:
        archive.store()
    plugin = Plugin.objects.create(user=user, name="hookify", url="https://example.com/p.git")
    plugin.active_version = PluginVersion.objects.create(
        plugin=plugin,
        commit=COMMIT,
        archive_digest=archive.digest,
        manifest_digest=Manifest.from_dict(data).digest,
        manifest_data=data,
    )
    plugin.save()
    return plugin


def test_an_earlier_plugins_servers_join_switched_off_once(member_user):
    plugin = stored_before(member_user)

    SkippedServersUpgrade().run()

    plugin.refresh_from_db()
    manifest = plugin.active_version.manifest
    assert list(manifest.servers) == ["docs"]
    assert [(part.name, part.reason.code) for part in manifest.skipped] == [("home", Code.MCP_VARIABLE)]
    assert plugin.active_version.commit == COMMIT
    [row] = MCPServer.objects.filter(plugin=plugin)
    assert (row.plugin_server, row.status) == ("docs", "disabled")
    [run_plugin] = RunPlugin.for_user(member_user.pk)
    assert [part.name for part in run_plugin.manifest.prompts] == ["hookify:review"]

    MCPServer.objects.filter(pk=row.pk).update(status="active")
    SkippedServersUpgrade().run()

    assert PluginVersion.objects.filter(plugin=plugin).count() == 2
    assert MCPServer.objects.get(plugin=plugin).status == "active"
    assert Plugin.objects.get(pk=plugin.pk).modified == plugin.modified


def test_a_plugin_whose_archive_is_gone_stays_as_it_is(member_user, caplog):
    plugin = stored_before(member_user, archived=False)
    version = plugin.active_version_id

    SkippedServersUpgrade().run()

    plugin.refresh_from_db()
    assert plugin.active_version_id == version
    assert "Could not read the installed plugin 'hookify'" in caplog.text


def test_a_migration_to_before_the_plugin_tables_leaves_them(monkeypatch, caplog):
    def _not_migrated():
        raise ProgrammingError('column "option_values_encrypted" does not exist')

    monkeypatch.setattr(SkippedServersUpgrade, "_outdated", staticmethod(_not_migrated))

    SkippedServersUpgrade().run()

    assert "The plugin tables are not ready" in caplog.text
