from __future__ import annotations

from django.db import ProgrammingError

import pytest
from mcp_connectors.models import MCPServer
from plugins.manifest import Manifest, PartKind
from plugins.models import Plugin, PluginVersion
from plugins.reasons import Code
from plugins.runs import RunPlugin
from plugins.updates import HeldUpdate
from plugins.upgrades import SkippedPartsUpgrade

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

    SkippedPartsUpgrade().run()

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
    SkippedPartsUpgrade().run()

    assert PluginVersion.objects.filter(plugin=plugin).count() == 2
    assert MCPServer.objects.get(plugin=plugin).status == "active"
    assert Plugin.objects.get(pk=plugin.pk).modified == plugin.modified


def _with_skipped_agents(user, version: str, *, archived: bool = True) -> PluginVersion:
    """A version of ``user``'s plugin with an agent, as the releases before plugin agents stored it."""
    files = FILES | plugin_json(version=version) | {"agents/checker.md": skill("Checks", tools="Read")}
    data = read(files).as_dict()
    data["parts"] = [part for part in data["parts"] if part["kind"] != "agent"]
    data["skipped"] = [
        {
            "kind": "agent",
            "path": "agents/checker.md",
            "name": "checker",
            "reason": {"code": Code.AGENTS.value, "params": {}},
        }
    ]
    archive = archive_of(files)
    if archived:
        archive.store()
    plugin, _created = Plugin.objects.get_or_create(user=user, name="hookify", url="https://example.com/p.git")
    return PluginVersion.objects.create(
        plugin=plugin,
        commit=COMMIT,
        archive_digest=archive.digest,
        manifest_digest=Manifest.from_dict(data).digest,
        manifest_data=data,
    )


def test_an_earlier_plugins_agents_become_parts_once(held_plugin):
    plugin = held_plugin

    SkippedPartsUpgrade().run()

    plugin.refresh_from_db()
    for version, label in ((plugin.active_version, "1"), (plugin.held_version, "2")):
        assert version.manifest.version == label
        assert [part.name for part in version.manifest.of_kind(PartKind.AGENT)] == ["hookify:checker"]
        assert version.manifest.skipped == ()

    SkippedPartsUpgrade().run()

    assert PluginVersion.objects.filter(plugin=plugin).count() == 4
    assert Plugin.objects.get(pk=plugin.pk).modified == plugin.modified


@pytest.fixture
def held_plugin(member_user) -> Plugin:
    active, held = _with_skipped_agents(member_user, "1"), _with_skipped_agents(member_user, "2")
    plugin = active.plugin
    plugin.active_version, plugin.held_version = active, held
    plugin.save()
    return plugin


def _run_after_listing(monkeypatch, other_writer) -> None:
    """Run the upgrade with ``other_writer`` between its listing of the plugins and its first write."""
    listed = SkippedPartsUpgrade._outdated

    def outdated():
        plugins = listed()
        other_writer()
        return plugins

    monkeypatch.setattr(SkippedPartsUpgrade, "_outdated", staticmethod(outdated))
    SkippedPartsUpgrade().run()


def test_an_approval_during_the_upgrade_stands(held_plugin, monkeypatch):
    approval = HeldUpdate(held_plugin.pk, held_plugin.held_version_id)

    _run_after_listing(monkeypatch, lambda: approval.release({}, approve=True))

    held_plugin.refresh_from_db()
    assert held_plugin.held_version is None
    assert held_plugin.active_version.manifest.version == "2"
    assert held_plugin.active_version.manifest.skipped == ()


def test_an_update_during_the_upgrade_stands(held_plugin, monkeypatch):
    newer = _with_skipped_agents(held_plugin.user, "3")

    _run_after_listing(monkeypatch, lambda: Plugin.objects.filter(pk=held_plugin.pk).update(held_version=newer))

    held_plugin.refresh_from_db()
    assert [version.manifest.version for version in (held_plugin.active_version, held_plugin.held_version)] == [
        "1",
        "3",
    ]


def test_a_lost_held_archive_does_not_hold_back_the_active_version(member_user):
    active, held = _with_skipped_agents(member_user, "1"), _with_skipped_agents(member_user, "2", archived=False)
    plugin = active.plugin
    plugin.active_version, plugin.held_version = active, held
    plugin.save()

    SkippedPartsUpgrade().run()

    plugin.refresh_from_db()
    assert plugin.active_version.manifest.skipped == ()
    assert plugin.held_version == held


def test_a_plugin_whose_archive_is_gone_stays_as_it_is(member_user, caplog):
    plugin = stored_before(member_user, archived=False)
    version = plugin.active_version_id

    SkippedPartsUpgrade().run()

    plugin.refresh_from_db()
    assert plugin.active_version_id == version
    assert "Could not read the active_version of the installed plugin 'hookify'" in caplog.text


def test_a_migration_to_before_the_plugin_tables_leaves_them(monkeypatch, caplog):
    def _not_migrated():
        raise ProgrammingError('column "option_values_encrypted" does not exist')

    monkeypatch.setattr(SkippedPartsUpgrade, "_outdated", staticmethod(_not_migrated))

    SkippedPartsUpgrade().run()

    assert "The plugin tables are not ready" in caplog.text
