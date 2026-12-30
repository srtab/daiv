from __future__ import annotations

import json

from django.db import ProgrammingError

import pytest
from mcp_connectors.models import MCPServer
from notifications.models import Notification
from plugins.manifest import MARKETPLACE_PATH, ListedManifest, Manifest, PartKind
from plugins.models import Marketplace, Plugin, PluginVersion
from plugins.reasons import Code
from plugins.runs import RunPlugin
from plugins.updates import HeldUpdate
from plugins.upgrades import SkippedPartsUpgrade

from tests.unit_tests.plugins.helpers import (
    COMMIT,
    archive_of,
    entry,
    install,
    install_for_everyone,
    lose_files,
    plugin_json,
    read,
    skill,
    store_marketplace,
)

pytestmark = pytest.mark.django_db

COMMAND = {"type": "command", "command": "x"}


def session_hooks(command: str) -> dict:
    return {"SessionStart": [{"hooks": [COMMAND | {"command": command}]}]}


FILES = plugin_json(
    mcpServers={
        "docs": {"type": "http", "url": "https://mcp.example.com"},
        "home": {"type": "http", "url": "https://mcp.example.com/${HOME}"},
    }
) | {"skills/review/SKILL.md": skill()}


def _skipping(user, files, kind: PartKind, code: Code, *names: str, archived: bool = True) -> PluginVersion:
    """A version of ``user``'s plugin of ``files``, as a release that skipped every ``kind`` of part stored it."""
    data = read(files).as_dict()
    data["parts"] = [part for part in data["parts"] if part["kind"] != kind]
    data["skipped"] = [
        {"kind": kind.value, "path": "p", "name": name, "reason": {"code": code.value, "params": {}}} for name in names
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


def _installed(active: PluginVersion, held: PluginVersion | None = None) -> Plugin:
    plugin = active.plugin
    plugin.active_version, plugin.held_version = active, held
    plugin.save()
    return plugin


def stored_before(user, *, archived: bool = True) -> Plugin:
    """The plugin of ``FILES`` as the release before plugin MCP servers stored it."""
    return _installed(_skipping(user, FILES, PartKind.MCP_SERVER, Code.MCP_SERVERS, "docs", "home", archived=archived))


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
    return _skipping(user, files, PartKind.AGENT, Code.AGENTS, "checker", archived=archived)


def test_an_earlier_plugins_agents_become_parts_once(held_plugin):
    SkippedPartsUpgrade().run()

    held_plugin.refresh_from_db()
    for version, label in ((held_plugin.active_version, "1"), (held_plugin.held_version, "2")):
        assert version.manifest.version == label
        assert [part.name for part in version.manifest.of_kind(PartKind.AGENT)] == ["hookify:checker"]
        assert version.manifest.skipped == ()

    SkippedPartsUpgrade().run()

    assert PluginVersion.objects.filter(plugin=held_plugin).count() == 4
    assert Plugin.objects.get(pk=held_plugin.pk).modified == held_plugin.modified


@pytest.fixture
def held_plugin(member_user) -> Plugin:
    return _installed(_with_skipped_agents(member_user, "1"), _with_skipped_agents(member_user, "2"))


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
    held = _with_skipped_agents(member_user, "2", archived=False)
    plugin = _installed(_with_skipped_agents(member_user, "1"), held)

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


HOOKS = {"hooks/hooks.json": json.dumps({"hooks": session_hooks("own") | {"Stop": [{"hooks": [COMMAND]}]}})}
GONE = "Its marketplace entry declares it, and DAIV can’t use that entry now"


def _stored_as(plugin: Plugin, data: dict) -> Plugin:
    """``plugin`` with ``data`` as its active version's manifest."""
    digest = Manifest.from_dict(data).digest
    PluginVersion.objects.filter(pk=plugin.active_version_id).update(manifest_data=data, manifest_digest=digest)
    return Plugin.objects.get(pk=plugin.pk)


def before_hooks(plugin: Plugin, *entry_paths: str) -> Plugin:
    """``plugin`` as the release before hooks stored it, with those ``entry_paths`` of its entry skipped."""
    data = plugin.active_version.manifest_data
    kept = [part for part in data["skipped"] if part["kind"] != PartKind.HOOKS]
    paths = {part["path"] for part in data["skipped"] if part["kind"] == PartKind.HOOKS} | {
        part["path"] for part in data["parts"] if part["kind"] == PartKind.HOOKS
    }
    reason = {"code": Code.HOOKS.value, "params": {}}
    data["skipped"] = [
        *({"kind": "hooks", "path": path, "name": "", "reason": reason} for path in sorted(paths | {*entry_paths})),
        *kept,
    ]
    data["parts"] = [part for part in data["parts"] if part["kind"] != PartKind.HOOKS]
    return _stored_as(plugin, data)


def hooks_of(plugin: Plugin) -> tuple[list[str], list[tuple[str, str, str]]]:
    plugin.refresh_from_db()
    manifest = plugin.active_version.manifest
    skipped = [(part.name, part.path, str(part.reason)) for part in manifest.skipped if part.kind == PartKind.HOOKS]
    return [hook.command for hook in manifest.hooks], skipped


STOP = ("Stop", "hooks/hooks.json", "DAIV doesn’t run Stop hooks")


def test_an_earlier_plugins_hooks_become_parts_once(member_user):
    plugin = before_hooks(install(member_user, FILES | HOOKS, has_files=True, option_values={"a": "b"}))
    Plugin.objects.filter(pk=plugin.pk).update(status="disabled")
    MCPServer.objects.filter(plugin=plugin).update(status="disabled")
    before = plugin.active_version.manifest
    assert (before.hooks, len(before.of_kind(PartKind.MCP_SERVER))) == ([], 1)

    SkippedPartsUpgrade().run()

    assert hooks_of(plugin) == (["own"], [STOP])
    after = plugin.active_version.manifest
    assert [part for part in after.parts if part.hook is None] == list(before.parts)
    assert (plugin.status, plugin.option_values) == ("disabled", {"a": "b"})
    assert MCPServer.objects.get(plugin=plugin).status == "disabled"

    versions = PluginVersion.objects.count()
    SkippedPartsUpgrade().run()
    assert PluginVersion.objects.count() == versions
    assert Plugin.objects.get(pk=plugin.pk).modified == plugin.modified


def test_tells_the_owner_once_of_the_hooks_that_start_to_run(member_user, django_capture_on_commit_callbacks):
    plugin = before_hooks(install(member_user, FILES | HOOKS, has_files=True))

    for _ in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            SkippedPartsUpgrade().run()

    notice = Notification.objects.get()
    assert (notice.recipient, notice.subject) == (member_user, f"DAIV now supports hooks of {plugin.name}")
    assert notice.context["hooks"] == [{"event": "SessionStart", "command": "own"}]


def test_tells_no_one_of_an_upgrade_that_brings_no_hook(held_plugin, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        SkippedPartsUpgrade().run()

    assert not Notification.objects.exists()


PROMPT_HOOKS = {
    "hooks/hooks.json": json.dumps({
        "hooks": session_hooks("own") | {"UserPromptSubmit": [{"matcher": "Bash", "hooks": [COMMAND]}]}
    })
}


def _before_event(plugin: Plugin, event: str) -> Plugin:
    """``plugin`` as the release before DAIV ran the hooks of ``event`` stored it."""
    data = plugin.active_version.manifest_data
    later = [part for part in data["parts"] if part["name"] == event]
    data["parts"] = [part for part in data["parts"] if part not in later]
    reason = {"code": Code.HOOK_EVENT.value, "params": {"event": event}}
    data["skipped"] = [
        {"kind": "hooks", "path": part["path"], "name": part["name"], "reason": reason} for part in later
    ]
    return _stored_as(plugin, data)


def _before_prompt_hooks(plugin: Plugin) -> Plugin:
    return _before_event(plugin, "UserPromptSubmit")


@pytest.mark.parametrize("earlier", [before_hooks, _before_prompt_hooks], ids=["no-hooks", "session-hooks-only"])
def test_the_prompt_hooks_of_an_earlier_plugin_run_from_the_next_run(member_user, earlier):
    plugin = earlier(install(member_user, PROMPT_HOOKS, has_files=True))
    assert "UserPromptSubmit" not in [hook.event for hook in plugin.active_version.manifest.hooks]

    SkippedPartsUpgrade().run()

    [run_plugin] = RunPlugin.for_user(member_user.pk)
    assert [(hook.event, hook.matcher) for hook in run_plugin.manifest.hooks] == [
        ("SessionStart", ""),
        ("UserPromptSubmit", ""),
    ]
    assert run_plugin.manifest.skipped == ()


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
@pytest.mark.parametrize("had_hooks", [False, True], ids=["no-hooks", "no-tool-hooks"])
def test_the_tool_hooks_of_an_earlier_plugin_run_from_the_next_run(member_user, had_hooks, event):
    guard = {"matcher": "Bash", "hooks": [COMMAND | {"if": "Bash(rm *)"}]}
    files = {"hooks/hooks.json": json.dumps({"hooks": session_hooks("own") | {event: [guard]}})}
    plugin = install(member_user, files, has_files=True)
    plugin = _before_event(plugin, event) if had_hooks else before_hooks(plugin)
    assert event not in [hook.event for hook in plugin.active_version.manifest.hooks]

    SkippedPartsUpgrade().run()

    [run_plugin] = RunPlugin.for_user(member_user.pk)
    assert [(hook.event, hook.matcher, hook.condition) for hook in run_plugin.manifest.hooks] == [
        ("SessionStart", "", ""),
        (event, "Bash", "Bash(rm *)"),
    ]
    assert run_plugin.manifest.skipped == ()


def test_a_plugin_whose_files_are_lost_keeps_its_version(member_user, caplog):
    plugin = before_hooks(install(member_user, HOOKS, has_files=True))
    lose_files(plugin)

    SkippedPartsUpgrade().run()

    assert hooks_of(plugin) == ([], [("", "hooks/hooks.json", "DAIV doesn’t run hooks")])
    assert [record.levelname for record in caplog.records if record.name == "daiv.plugins"] == ["ERROR"]


class TestListed:
    LISTED = entry("hookify", hooks=session_hooks("listed"), skills=["./extra/greet"])
    FILES = {"extra/greet/SKILL.md": skill("Greets")} | HOOKS

    @pytest.fixture
    def installed(self, admin_user):
        """Installs the plugin of ``LISTED`` as the release before hooks did, and gives its marketplace."""

        def install_listed(files) -> tuple[Plugin, Marketplace]:
            marketplace = store_marketplace(self.LISTED)
            plugin = install_for_everyone(
                admin_user, files, has_files=True, name="hookify", **marketplace.recorded_for("hookify")
            )
            manifest = read(files, listed=ListedManifest(self.LISTED))
            plugin.active_version.manifest_data = manifest.as_dict()
            return before_hooks(plugin), marketplace

        return install_listed

    @pytest.mark.parametrize("manifest", [{}, plugin_json()])
    def test_takes_its_entrys_hooks_from_the_stored_listing(self, installed, manifest):
        plugin, _marketplace = installed(self.FILES | manifest)
        parts = plugin.active_version.manifest.parts

        SkippedPartsUpgrade().run()

        assert hooks_of(plugin) == (["own", "listed"], [STOP])
        assert tuple(part for part in plugin.active_version.manifest.parts if part.hook is None) == parts
        assert [part.path for part in parts] == ["extra/greet/SKILL.md"]

    def test_an_entry_that_moved_on_gives_only_its_hooks(self, installed):
        plugin, marketplace = installed(self.FILES)
        parts = plugin.active_version.manifest.parts
        listed = entry("hookify", hooks=session_hooks("newer"), description="Newer", version="9")
        marketplace.document |= {"plugins": [listed]}
        marketplace.save()

        SkippedPartsUpgrade().run()

        assert hooks_of(plugin) == (["own", "newer"], [STOP])
        manifest = plugin.active_version.manifest
        assert tuple(part for part in manifest.parts if part.hook is None) == parts
        assert (manifest.version, manifest.description) == ("", "")

    def test_an_entry_a_refresh_found_under_a_new_name_gives_its_hooks(self, installed):
        plugin, marketplace = installed(self.FILES)
        marketplace.document |= {"plugins": [self.LISTED | {"name": "renamed"}]}
        marketplace.save()
        Plugin.objects.filter(pk=plugin.pk).update(found_entry="renamed")

        SkippedPartsUpgrade().run()

        assert hooks_of(plugin) == (["own", "listed"], [STOP])

    @pytest.mark.parametrize("manifest", [{}, plugin_json()])
    @pytest.mark.parametrize("change", ["removed", "delisted", "conflicting"])
    def test_one_whose_entry_can_not_be_used_loads_its_own_hooks(self, installed, manifest, change):
        plugin, marketplace = installed(self.FILES | manifest)
        if change == "removed":
            marketplace.delete()
        else:
            # Without a plugin.json nothing can conflict, so that entry has a source DAIV can't use instead.
            unusable = {"strict": False} if manifest else {"source": {"source": "npm", "package": "x"}}
            marketplace.document |= {"plugins": [] if change == "delisted" else [self.LISTED | unusable]}
            marketplace.save()

        SkippedPartsUpgrade().run()

        expected = (["own"], [("", MARKETPLACE_PATH, GONE), STOP])
        assert hooks_of(plugin) == expected
        version = plugin.active_version_id
        assert [part.path for part in plugin.active_version.manifest.prompts] == ["extra/greet/SKILL.md"]

        SkippedPartsUpgrade().run()
        assert hooks_of(plugin) == expected
        assert plugin.active_version_id == version


def test_a_migration_to_before_the_plugin_tables_leaves_them(monkeypatch, caplog):
    def _not_migrated():
        raise ProgrammingError('column "option_values_encrypted" does not exist')

    monkeypatch.setattr(SkippedPartsUpgrade, "_outdated", staticmethod(_not_migrated))

    SkippedPartsUpgrade().run()

    assert "The plugin tables are not ready" in caplog.text
