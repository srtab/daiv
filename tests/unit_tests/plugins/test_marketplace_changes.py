"""What a marketplace renames or drops, on the plugins installed from it: their names, keys, record and removal."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest
from mcp_connectors.models import MCPServer
from notifications.models import Notification
from plugins.marketplace_updates import MarketplacePluginRefresh
from plugins.marketplaces import MarketplaceService
from plugins.models import (
    ChangeReason,
    Marketplace,
    MarketplaceChange,
    MarketplaceProblem,
    Plugin,
    PluginSkillModel,
    PluginVersion,
    RefreshState,
)
from plugins.runs import RunPlugin
from plugins.services import PluginService
from plugins.signals import plugin_renamed
from plugins.updates import HeldUpdate, RefreshRequest
from sessions.models import EventKind, Session, SessionOrigin

from core.models import LoadStatus, SiteConfiguration
from schedules.models import ScheduledJob
from tests.unit_tests.plugins.helpers import (
    NPM,
    SECRET,
    SERVERS,
    SKILL,
    Team,
    before_the_lock,
    entry,
    install,
    install_for_everyone,
    messages_of,
    plugin_json,
    problem_of,
    refresh,
    skill,
    text_of,
)
from tests.unit_tests.sessions.inbox.conftest import chat_payload, make_event

if TYPE_CHECKING:
    from collections.abc import Generator

pytestmark = pytest.mark.django_db

FOLDER = "./plugins/formatter"
OPTION = {"type": "string", "title": "Region", "description": "d"}
REGION = OPTION | {"required": True}


def publish_rename(team: Team, *others: Any, new: str = "tidier", manifest: dict[str, Any] | None = None) -> None:
    """The marketplace renames ``formatter`` to ``new``, its files with it, in one commit."""
    team.commit_manifest(name=new, **manifest or {})
    team.publish(entry(new, source=FOLDER), *others, text="New", renames={"formatter": new})


def names() -> list[str]:
    return sorted(Plugin.objects.values_list("name", flat=True))


def changes() -> list[tuple[str, str, str, bool]]:
    return list(MarketplaceChange.objects.values_list("old_name", "new_name", "reason", "is_dismissed"))


def approve(plugin: Plugin, values: dict[str, str] | None = None) -> None:
    plugin.refresh_from_db()
    HeldUpdate(plugin.pk, plugin.held_version_id).release(values or {}, approve=True)
    plugin.refresh_from_db()


@pytest.fixture
def broken_once() -> Generator[None]:
    """The first rename fails, after every app moved its keys."""

    def fail(**kwargs: Any) -> None:
        plugin_renamed.disconnect(fail)
        raise RuntimeError("no luck")

    plugin_renamed.connect(fail)
    yield
    plugin_renamed.disconnect(fail)


class TestRenames:
    @pytest.mark.parametrize("renames", [{"formatter": "tidier"}, {"formatter": "polisher", "polisher": "tidier"}])
    def test_the_next_run_loads_it_under_its_new_name_only(self, team, formatter, member_user, renames):
        started = RunPlugin.for_user(member_user.pk)
        team.publish(entry("tidier", source=FOLDER), text="New", renames=renames)

        refresh()

        assert (text_of(formatter), formatter.refresh_problem) == ("New", "")
        assert (formatter.name, formatter.marketplace_entry, formatter.held_entry) == ("tidier", "tidier", "")
        [running] = RunPlugin.for_user(member_user.pk)
        assert (running.name, [part.name for part in running.manifest.parts]) == ("tidier", ["tidier:a"])
        assert [part.name for part in started[0].manifest.parts] == ["formatter:a"]
        assert changes() == [("formatter", "tidier", ChangeReason.ENTRY_RENAMED, False)]
        refresh()
        assert MarketplaceChange.objects.count() == 1

    def test_one_whose_manifest_keeps_the_name_moves_its_entry_alone(self, team):
        team.commit_manifest(name="formatter")
        team.add()
        plugin = team.install()
        for text in ("Old", "New"):
            Plugin.objects.update(marketplace_entry="formatter")
            team.publish(entry("tidier", source=FOLDER), text=text, renames={"formatter": "tidier"})
            refresh()
            assert (text_of(plugin), plugin.name, plugin.marketplace_entry) == (text, "formatter", "tidier")
        assert changes() == []

    def test_a_former_name_that_is_listed_again_is_that_entry(self, team, formatter):
        team.publish(entry(), entry("tidier", source=FOLDER), text="New", renames={"formatter": "tidier"})
        refresh()
        assert (text_of(formatter), formatter.name) == ("New", "formatter")

    @pytest.mark.parametrize(
        "renames", [{"formatter": "gone"}, {"formatter": "x", "x": "formatter"}, {"formatter": 1}, {"formatter": ["x"]}]
    )
    def test_one_that_leads_nowhere_stays_whatever_the_marketplace_asks(self, team, formatter, caplog, renames):
        team.publish(entry("other"), text="New", renames=renames, forceRemoveDeletedPlugins=True)
        for _ in range(2):
            refresh()

        assert (text_of(formatter), formatter.name) == ("Old", "formatter")
        assert formatter.refresh_problem == RefreshState.RENAMED_NOWHERE
        [message] = messages_of(caplog)
        assert message.endswith(": renamed_nowhere")
        assert changes() == []

        team.publish(entry("tidier", source=FOLDER), renames={"formatter": "tidier"})
        refresh()
        assert (text_of(formatter), formatter.name, formatter.refresh_problem) == ("New", "tidier", "")

    def test_one_to_another_repository_waits_until_the_entry_goes_back(self, admin_user, git_platform, caplog):
        slugs = ("team/marketplace", "team/tool", "team/fork")
        marketplace, tool, fork = (git_platform.private_repository(slug) for slug in slugs)
        sources = {slug: {"source": "url", "url": git_platform.url(slug)} for slug in slugs}
        tool.commit({SKILL: skill("Old")})
        fork.commit({SKILL: skill("Fork")})
        team = Team(admin_user, marketplace, git_platform.url("team/marketplace"))
        team.publish(entry("tool", source=sources["team/tool"]))
        team.add()
        plugin = team.install("tool")
        team.publish(entry("wrench", source=sources["team/fork"]), renames={"tool": "wrench"})
        for _ in range(2):
            refresh()

        assert (text_of(plugin), plugin.name) == ("Old", "tool")
        assert (plugin.refresh_problem, len(messages_of(caplog))) == (RefreshState.REPOSITORY_CHANGED, 1)

        team.publish(entry("wrench", source=sources["team/tool"]), renames={"tool": "wrench"})
        refresh()

        assert (text_of(plugin), plugin.name, plugin.refresh_problem) == ("Old", "wrench", "")

    def test_one_that_could_not_follow_stays_once_the_marketplace_forgets_the_rename(self, team, formatter):
        team.publish(entry("tidier", source=NPM), renames={"formatter": "tidier"})
        refresh()
        team.publish(entry("tidier", source=NPM), forceRemoveDeletedPlugins=True)
        for _ in range(2):
            refresh()
        assert (names(), problem_of(formatter)) == (["formatter"], RefreshState.ENTRY_UNUSABLE)

        team.publish(entry("tidier", source=FOLDER), text="New", forceRemoveDeletedPlugins=True)
        refresh()
        assert (text_of(formatter), formatter.name) == ("New", "tidier")

        team.publish(entry("formatter", source=FOLDER), forceRemoveDeletedPlugins=True)
        refresh()
        assert names() == []

    def test_a_marketplace_added_again_renames_one_and_drops_another(self, team):
        team.publish(entry(), entry("linter", source=FOLDER))
        team.add()
        plugin = team.install()
        team.install("linter")
        MarketplaceService.remove(Marketplace.objects.get())
        team.publish(
            entry("tidier", source=FOLDER),
            text="New",
            renames={"formatter": "tidier", "linter": None},
            forceRemoveDeletedPlugins=True,
        )
        refresh()
        assert names() == ["formatter", "linter"]

        team.add()
        refresh()

        assert names() == ["tidier"]
        assert text_of(plugin) == "New"
        assert sorted(changes()) == [
            ("formatter", "tidier", ChangeReason.ENTRY_RENAMED, False),
            ("linter", "", ChangeReason.ENDED, False),
        ]

    def test_it_hides_a_members_plugin_of_its_new_name(self, team, formatter, member_user):
        install(member_user, plugin_json(name="tidier"), has_files=True)
        publish_rename(team)
        refresh()
        [running] = RunPlugin.for_user(member_user.pk)
        assert (running.name, running.manifest.parts[0].description) == ("tidier", "New")


class TestKeys:
    def test_what_the_plugin_keeps_stays_its_own(self, team):
        manifest = {"mcpServers": SERVERS, "userConfig": {"key": SECRET, "region": OPTION}}
        team.commit_manifest(name="formatter", **manifest)
        team.add()
        plugin = team.install()
        PluginService.save_settings(plugin, LoadStatus.ON_DEMAND, {"key": "k", "region": "eu"}, {})
        MCPServer.objects.filter(plugin=plugin).update(status=LoadStatus.DISABLED)
        publish_rename(team, manifest=manifest)

        refresh()

        plugin.refresh_from_db()
        assert (plugin.name, plugin.status) == ("tidier", LoadStatus.ON_DEMAND)
        assert plugin.user_config.values == {"key": "k", "region": "eu"}
        [server] = MCPServer.objects.filter(plugin=plugin)
        assert (server.name, server.status) == ("plugin:tidier:docs", LoadStatus.DISABLED)

    def test_the_switches_and_the_models_follow_in_one_refresh(self, team, formatter, member_user):
        switches = {"plugin_overrides": {"formatter": "off"}, "mcp_overrides": {"plugin:formatter:docs": "off"}}
        session = Session.objects.create(thread_id="s", origin=SessionOrigin.CHAT, repo_id="group/repo", **switches)
        message = make_event(session, EventKind.CHAT_MESSAGE, payload=chat_payload(**switches))
        schedule = ScheduledJob.objects.create(
            user=member_user, name="daily", prompt="/formatter:a", repos=[], frequency="daily", time="09:00", **switches
        )
        PluginSkillModel.objects.create(plugin=formatter, name="a", model="openrouter:a/b")
        publish_rename(team)

        refresh()

        moved = {"plugin_overrides": {"tidier": "off"}, "mcp_overrides": {"plugin:tidier:docs": "off"}}
        for holder in (session, schedule, message):
            holder.refresh_from_db()
        assert {field: getattr(session, field) for field in moved} == moved
        assert {field: getattr(schedule, field) for field in moved} == moved
        assert {field: message.payload[field] for field in moved} == moved
        assert schedule.prompt == "/formatter:a"
        assert PluginSkillModel.objects.get().plugin_id == formatter.pk

    def test_the_sites_models_move_and_an_admins_own_stay(self, team, formatter):
        site = SiteConfiguration.objects.get_instance()
        choice, other = {"model": "openrouter:a/b"}, {"model": "openrouter:c/d"}
        site.agent_skill_models = {
            "formatter:a": choice,
            "formatter-pro:a": other,
            "tidier:a": other,
            "tidier:b": other,
        }
        site.agent_subagent_models = {"formatter:checker": choice}
        site.save()
        publish_rename(team)

        refresh()

        site.refresh_from_db()
        assert site.agent_skill_models == {"tidier:a": choice, "formatter-pro:a": other, "tidier:b": other}
        assert site.agent_subagent_models == {"tidier:checker": choice}

    @pytest.mark.usefixtures("broken_once")
    def test_a_receiver_that_fails_leaves_everything_as_it_was(self, team, member_user, caplog):
        team.commit_manifest(name="formatter", mcpServers=SERVERS)
        team.add()
        formatter = team.install()
        switches = {"plugin_overrides": {"formatter": "off"}, "mcp_overrides": {"plugin:formatter:docs": "off"}}
        session = Session.objects.create(thread_id="s", origin=SessionOrigin.CHAT, repo_id="group/repo", **switches)
        message = make_event(session, EventKind.CHAT_MESSAGE, payload=chat_payload(**switches))
        schedule = ScheduledJob.objects.create(
            user=member_user, name="daily", prompt="p", repos=[], frequency="daily", time="09:00", **switches
        )
        publish_rename(team, manifest={"mcpServers": SERVERS})
        site = SiteConfiguration.objects.get_instance()
        site.agent_skill_models = {"formatter:a": {"model": "openrouter:a/b"}}
        site.save()

        refresh()

        assert (text_of(formatter), formatter.name, formatter.marketplace_entry) == ("Old", "formatter", "formatter")
        assert (formatter.held_version, formatter.refresh_problem) == (None, RefreshState.FAILED)
        assert PluginVersion.objects.count() == 1
        site.refresh_from_db()
        assert list(site.agent_skill_models) == ["formatter:a"]
        for holder in (session, schedule, message):
            holder.refresh_from_db()
        assert {field: getattr(session, field) for field in switches} == switches
        assert {field: getattr(schedule, field) for field in switches} == switches
        assert {field: message.payload[field] for field in switches} == switches
        assert [row.name for row in MCPServer.objects.filter(plugin=formatter)] == ["plugin:formatter:docs"]
        assert changes() == []
        assert "RuntimeError: no luck" in caplog.text

        refresh()
        assert (text_of(formatter), formatter.name) == ("New", "tidier")


class TestHeldRename:
    def test_waits_for_its_approval_then_renames(self, team, formatter):
        publish_rename(team, manifest={"mcpServers": SERVERS})
        refresh()
        refresh()
        assert (text_of(formatter), formatter.name, formatter.marketplace_entry) == ("Old", "formatter", "formatter")
        assert (formatter.held_name, formatter.held_entry, formatter.refresh_problem) == ("tidier", "tidier", "")

        approve(formatter)

        assert (text_of(formatter), formatter.name, formatter.marketplace_entry) == ("New", "tidier", "tidier")
        assert [row.name for row in MCPServer.objects.filter(plugin=formatter)] == ["plugin:tidier:docs"]
        assert changes() == [("formatter", "tidier", ChangeReason.ENTRY_RENAMED, True)]
        refresh()
        assert problem_of(formatter) == ""

    def test_goes_through_after_its_marketplace_was_removed(self, team, formatter):
        publish_rename(team, manifest={"mcpServers": SERVERS})
        refresh()
        MarketplaceService.remove(Marketplace.objects.get())
        approve(formatter)
        assert (formatter.name, formatter.refresh_problem) == ("tidier", MarketplaceProblem.REMOVED)

    def test_goes_through_after_its_marketplace_dropped_it(self, team, formatter):
        publish_rename(team, manifest={"mcpServers": SERVERS})
        refresh()
        team.publish(entry("other"))
        refresh()
        approve(formatter)
        assert (text_of(formatter), formatter.name) == ("New", "tidier")
        assert formatter.refresh_problem == RefreshState.DELISTED
        refresh()
        assert problem_of(formatter) == RefreshState.DELISTED

    def test_follows_its_new_entry_once_the_marketplace_forgets_the_rename(self, team, formatter):
        publish_rename(team, manifest={"mcpServers": SERVERS})
        refresh()
        team.publish(entry("tidier", source=FOLDER), text="Newer", forceRemoveDeletedPlugins=True)
        refresh()
        assert (text_of(formatter), formatter.name, formatter.refresh_problem) == ("Old", "formatter", "")

        approve(formatter)

        assert (text_of(formatter), formatter.name, formatter.marketplace_entry) == ("Newer", "tidier", "tidier")

    def test_goes_once_the_marketplace_drops_its_new_entry_too(self, team, formatter):
        publish_rename(team, manifest={"mcpServers": SERVERS})
        refresh()
        team.publish(entry("other"), forceRemoveDeletedPlugins=True)
        refresh()
        assert names() == []


class TestLaterName:
    def later(self, team: Team, name: str) -> Plugin:
        """``formatter`` of the entry ``tidier``, whose manifest is later named ``name``."""
        team.commit_manifest(name="formatter")
        team.publish(entry("tidier", source=FOLDER), text="Old")
        team.add()
        plugin = team.install("tidier")
        assert (plugin.name, plugin.marketplace_entry) == ("formatter", "tidier")
        team.commit_manifest(name=name)
        team.publish(entry("tidier", source=FOLDER), text="New")
        refresh()
        plugin.refresh_from_db()
        return plugin

    def test_its_entrys_own_name_is_taken(self, team):
        plugin = self.later(team, "tidier")
        assert (text_of(plugin), plugin.name) == ("New", "tidier")
        assert changes() == [("formatter", "tidier", ChangeReason.PLUGIN_RENAMED, False)]

    def test_any_other_is_refused(self, team):
        plugin = self.later(team, "polisher")
        assert (text_of(plugin), plugin.name, plugin.refresh_problem) == ("Old", "formatter", RefreshState.FAILED)
        assert plugin.refresh_failure == "invalid manifest, the plugin’s name changed from formatter to polisher"

    def test_a_direct_installs_is_refused(self, admin_user, repository, git_server):
        plugin = install_for_everyone(
            admin_user, plugin_json(name="formatter") | {SKILL: skill("Old")}, url=git_server.url("owner/repo")
        )
        repository.commit(plugin_json(name="tidier") | {SKILL: skill("New")})
        refresh()
        assert (text_of(plugin), plugin.name, plugin.refresh_problem) == ("Old", "formatter", RefreshState.FAILED)


class TestNameTaken:
    def test_at_the_refresh_it_stops_until_the_name_is_free(self, team, formatter, admin_user, caplog):
        other = install_for_everyone(admin_user, plugin_json(name="tidier"), url="https://example.com/x.git", ref="v1")
        publish_rename(team)
        for _ in range(2):
            refresh()

        assert (text_of(formatter), formatter.name, formatter.held_version) == ("Old", "formatter", None)
        assert (formatter.refresh_problem, formatter.taken_name) == (RefreshState.NAME_TAKEN, "tidier")
        messages = [message for message in messages_of(caplog) if str(formatter.pk) in message]
        assert len(messages) == 1

        other.delete()
        refresh()

        assert (text_of(formatter), formatter.name, formatter.refresh_problem) == ("New", "tidier", "")

    def test_one_stopped_there_stays_once_the_marketplace_forgets_the_rename(self, team, formatter, admin_user):
        other = install_for_everyone(admin_user, plugin_json(name="tidier"), url="https://example.com/x.git", ref="v1")
        publish_rename(team)
        refresh()
        team.publish(entry("tidier", source=FOLDER), forceRemoveDeletedPlugins=True)
        for _ in range(2):
            refresh()
        assert (text_of(formatter), formatter.name) == ("Old", "formatter")
        assert formatter.refresh_problem == RefreshState.NAME_TAKEN

        other.delete()
        refresh()

        assert (text_of(formatter), formatter.name, formatter.marketplace_entry) == ("New", "tidier", "tidier")

    @pytest.mark.parametrize("path", ["approve", "value", "settings"])
    def test_a_held_rename_stays_held_until_the_name_is_free(self, team, admin_user, path):
        team.commit_manifest(name="formatter", userConfig={"region": OPTION})
        team.add()
        formatter = team.install()
        manifest = {"mcpServers": SERVERS} if path == "approve" else {"userConfig": {"region": REGION}}
        publish_rename(team, manifest=manifest)
        refresh()
        other = install_for_everyone(admin_user, plugin_json(name="tidier"), url="https://example.com/x.git", ref="v1")
        formatter.refresh_from_db()
        if path == "settings":
            assert not PluginService.save_settings(formatter, LoadStatus.ACTIVE, {"region": "eu"}, {})
        else:
            approve(formatter, {} if path == "approve" else {"region": "eu"})

        for _ in range(2):
            assert (text_of(formatter), formatter.name) == ("Old", "formatter")
            assert (formatter.held_name, formatter.refresh_problem) == ("tidier", RefreshState.NAME_TAKEN)
            assert formatter.holds.awaits_approval
            refresh()

        other.delete()
        assert problem_of(formatter) == ""
        refresh()

        assert (text_of(formatter), formatter.name, formatter.refresh_problem) == ("New", "tidier", "")
        assert changes() == [("formatter", "tidier", ChangeReason.ENTRY_RENAMED, False)]

    @pytest.mark.parametrize("is_approved", [True, False])
    def test_an_approved_update_that_waited_for_its_name_sends_no_hook_notice(
        self, team, formatter, admin_user, django_capture_on_commit_callbacks, is_approved
    ):
        other = install_for_everyone(admin_user, plugin_json(name="tidier"), url="https://example.com/x.git", ref="v1")
        hooks = {"SessionStart": [{"hooks": [{"type": "command", "command": "new"}]}]}
        publish_rename(team, manifest={"hooks": hooks} | ({"mcpServers": SERVERS} if is_approved else {}))
        if is_approved:
            other.delete()
            refresh()
            other = install_for_everyone(admin_user, plugin_json(name="tidier"))
            approve(formatter)
        refresh()
        formatter.refresh_from_db()
        assert formatter.name == "formatter"

        other.delete()
        with django_capture_on_commit_callbacks(execute=True):
            refresh()

        formatter.refresh_from_db()
        assert (formatter.name, len(formatter.active_version.manifest.hooks)) == ("tidier", 1)
        assert Notification.objects.exists() is not is_approved

    @pytest.mark.parametrize("path", ["release", "settings"])
    def test_one_taken_just_before_the_lock_keeps_it_held(self, team, admin_user, path):
        team.commit_manifest(name="formatter", userConfig={"region": OPTION})
        team.add()
        plugin = team.install()
        publish_rename(team, manifest={"userConfig": {"region": REGION}})
        refresh()
        plugin.refresh_from_db()

        with before_the_lock(lambda: install_for_everyone(admin_user, plugin_json(name="tidier"))):
            if path == "release":
                HeldUpdate(plugin.pk, plugin.held_version_id).release({"region": "eu"}, approve=True)
            else:
                assert not PluginService.save_settings(plugin, LoadStatus.ACTIVE, {"region": "eu"}, {})

        plugin.refresh_from_db()
        assert (plugin.name, plugin.held_name) == ("formatter", "tidier")
        assert plugin.refresh_problem == RefreshState.NAME_TAKEN

    def test_an_admin_can_approve_it_again_once_it_is_free(self, team, formatter, admin_user):
        publish_rename(team, manifest={"mcpServers": SERVERS})
        refresh()
        other = install_for_everyone(admin_user, plugin_json(name="tidier"))
        MarketplaceService.remove(Marketplace.objects.get())
        approve(formatter)
        assert (formatter.name, formatter.refresh_problem) == ("formatter", RefreshState.NAME_TAKEN)
        other.delete()
        assert problem_of(formatter) == MarketplaceProblem.REMOVED
        approve(formatter)
        assert formatter.name == "tidier"


class TestDropped:
    @pytest.mark.parametrize(
        ("renames", "reason"),
        [
            ({}, ChangeReason.UNLISTED),
            ({"formatter": None}, ChangeReason.ENDED),
            ({"formatter": "x", "x": None}, ChangeReason.ENDED),
        ],
    )
    def test_goes_with_all_it_has_only_when_the_marketplace_asks(self, team, caplog, renames, reason):
        manifest = {"mcpServers": SERVERS, "userConfig": {"key": SECRET}}
        team.publish(entry(**manifest), text="Old")
        team.add()
        plugin = team.install()
        PluginService.save_settings(plugin, LoadStatus.ACTIVE, {"key": "k"}, {})
        PluginSkillModel.objects.create(plugin=plugin, name="a", model="openrouter:a/b")
        team.publish(entry(**manifest | {"mcpServers": SERVERS | {"api": SERVERS["docs"]}}), text="Held")
        refresh()
        assert Plugin.objects.exclude(held_version=None).exists()
        team.publish(entry("other"), renames=renames)
        refresh()
        assert problem_of(plugin) == RefreshState.DELISTED

        team.publish(entry("other"), renames=renames, forceRemoveDeletedPlugins=True)
        with caplog.at_level(logging.WARNING, "daiv.plugins"):
            refresh()

        assert not Plugin.objects.exists()
        assert not PluginVersion.objects.exists()
        assert not PluginSkillModel.objects.exists()
        assert not MCPServer.objects.exclude(plugin_server="").exists()
        assert changes() == [("formatter", "", reason, False)]
        [record] = [record for record in caplog.records if record.message.startswith("Removed the plugin")]
        assert str(plugin.pk) in record.message
        assert record.message.endswith(f": {reason}")

    def test_one_whose_entry_is_invalid_stays(self, team, formatter):
        team.publish(entry(source=NPM), forceRemoveDeletedPlugins=True)
        refresh()
        assert problem_of(formatter) == RefreshState.ENTRY_UNUSABLE

    @pytest.mark.parametrize("nameless", [entry("formatter ", source=FOLDER), {"source": FOLDER}, "formatter"])
    def test_an_entry_without_a_usable_name_keeps_the_unlisted_only(self, team, nameless):
        team.publish(entry(), entry("linter", source=FOLDER))
        team.add()
        plugin = team.install()
        team.install("linter")
        team.publish(nameless, renames={"linter": None}, forceRemoveDeletedPlugins=True)
        refresh()
        assert (names(), problem_of(plugin)) == (["formatter"], RefreshState.DELISTED)

    def test_one_stays_while_its_marketplaces_refresh_fails(self, team, formatter):
        team.publish(entry("other"), forceRemoveDeletedPlugins=True)
        Marketplace.objects.update(ref="gone")
        refresh()
        assert problem_of(formatter) == MarketplaceProblem.FAILED

    def test_a_direct_install_of_its_name_stays(self, team, admin_user):
        team.publish(entry("other"), forceRemoveDeletedPlugins=True)
        team.add()
        install_for_everyone(admin_user, plugin_json(name="formatter"), url=team.url)
        refresh()
        assert names() == ["formatter"]

    @pytest.mark.parametrize("change", [{"commit": "f" * 40}, {"refresh_state": "failed"}, None])
    def test_one_stays_when_the_listing_is_no_longer_the_last(self, team, formatter, monkeypatch, change):
        team.publish(entry("other"), forceRemoveDeletedPlugins=True)
        remove = MarketplacePluginRefresh._remove

        def late(self, *args: Any) -> None:
            if change is None:
                MarketplaceService.remove(Marketplace.objects.get())
            else:
                Marketplace.objects.update(**change)
            remove(self, *args)

        monkeypatch.setattr(MarketplacePluginRefresh, "_remove", late)
        refresh()
        assert (names(), changes()) == (["formatter"], [])


def test_a_requested_refresh_knows_the_name_before(team, formatter, admin_user):
    publish_rename(team)
    RefreshRequest(formatter).start(admin_user)
    formatter.refresh_from_db()
    assert (RefreshRequest(formatter).name_before, formatter.name) == ("formatter", "tidier")
