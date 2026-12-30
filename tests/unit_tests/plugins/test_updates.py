from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone

import pytest
from gitlab.exceptions import GitlabGetError
from mcp_connectors.models import MCPServer
from notifications.models import Notification
from notifications.needs_you import NeedsYou
from plugins.models import Attention, Plugin, PluginVersion, RefreshState
from plugins.runs import RunPlugin
from plugins.services import PluginService
from plugins.sources import GitSource
from plugins.storage import PluginArchive
from plugins.tasks import refresh_plugins_cron_task
from plugins.updates import HeldUpdate, RefreshSchedule, VersionCleanup

from codebase.models import RepositoryAccess, RepositoryCatalog
from core.models import LoadStatus
from tests.unit_tests.plugins.fake_platform import TOKEN
from tests.unit_tests.plugins.helpers import (
    SECRET,
    SKILL,
    archive_of,
    install,
    install_for_everyone,
    plugin_json,
    refresh,
    skill,
    text_of,
)

pytestmark = pytest.mark.django_db

SLUG = "group/repo"
PLAIN = {"type": "string", "title": "Region", "description": "d"}


def server(url: str, **headers: str) -> dict[str, Any]:
    return {"type": "http", "url": url, "headers": headers}


def files(text: str = "Old", **manifest) -> dict[str, str]:
    return plugin_json(**manifest) | {SKILL: skill(text)}


@pytest.fixture
def follow(repository, git_server):
    """Installs a plugin of ``content`` that follows the public repository's ``main``."""

    def install_from(user, content, *, store=install, **fields) -> Plugin:
        commit = repository.commit(content)
        plugin = store(user, content, url=git_server.url("owner/repo"), ref="main", **fields)
        PluginVersion.objects.filter(pk=plugin.active_version_id).update(commit=commit)
        return Plugin.objects.get(pk=plugin.pk)

    return install_from


class TestRefresh:
    def test_activates_a_new_commit_for_the_next_run(self, member_user, follow, repository):
        plugin = follow(member_user, files())
        [started] = RunPlugin.for_user(member_user.pk)
        commit = repository.commit(files("New"))

        refresh()

        assert text_of(plugin) == "New"
        assert plugin.active_version.commit == commit
        assert (plugin.refresh_state, plugin.held_version) == ("", None)
        assert plugin.checked_at is not None
        [following] = RunPlugin.for_user(member_user.pk)
        assert started.manifest.parts[0].description == "Old"
        assert PluginArchive.load(following.archive_digest).files()[SKILL].content == skill("New").encode()

    def test_a_started_run_still_finds_its_files(self, member_user, follow, repository):
        follow(member_user, files())
        repository.commit(files("A"))
        refresh()
        [started] = RunPlugin.for_user(member_user.pk)
        repository.commit(files("B"))
        refresh()

        assert PluginArchive.load(started.archive_digest).files()[SKILL].content == skill("A").encode()

    def test_fetches_a_shared_source_once(self, member_user, admin_user, follow, repository, fetches):
        plugins = [follow(member_user, files()), follow(admin_user, files(), store=install_for_everyone)]
        repository.commit(files("New"))

        refresh()

        assert [text_of(plugin) for plugin in plugins] == ["New", "New"]
        assert len(fetches) == 1

    def test_the_same_commit_changes_nothing_and_fetches_no_file(self, member_user, follow, git_server):
        plugin = follow(member_user, files())

        refresh()

        assert text_of(plugin) == "Old"
        assert PluginVersion.objects.count() == 1
        assert not default_storage.exists("plugins") or not default_storage.listdir("plugins")[1]
        assert plugin.checked_at is not None
        assert len([path for path, _ in git_server.requests if path.endswith("/git-upload-pack")]) == 2

    def test_a_commit_that_leaves_the_plugin_as_it_was_is_read_once(self, member_user, follow, repository):
        plugin = follow(member_user, files())
        repository.commit(files("New"))
        refresh()
        repository.commit(files("New"))
        refresh()

        plugin.refresh_from_db()
        assert plugin.known_commit != plugin.active_version.commit
        assert PluginVersion.objects.count() == 2

    @pytest.mark.parametrize("pin", [{"ref": "a" * 40}, {"sha256": "ab" * 32}])
    def test_never_fetches_a_pinned_source(self, member_user, follow, repository, fetches, pin):
        plugin = follow(member_user, files())
        Plugin.objects.update(**pin)
        repository.commit(files("New"))

        refresh()

        assert (text_of(plugin), fetches) == ("Old", [])

    def test_one_source_that_fails_leaves_the_others(self, member_user, follow, repository, git_server):
        gone = install(member_user, plugin_json(name="gone"), url=git_server.url("owner/gone"))
        plugin = follow(member_user, files())
        repository.commit(files("New"))

        refresh()

        gone.refresh_from_db()
        assert gone.refresh_state == RefreshState.FAILED
        assert text_of(plugin) == "New"

    def test_the_mcp_servers_follow_and_a_kept_one_keeps_its_status(self, member_user, follow, repository):
        kept, gone = server("https://kept.test/mcp"), server("https://gone.test/mcp")
        plugin = follow(member_user, files(mcpServers={"kept": kept, "gone": gone}))
        MCPServer.objects.filter(plugin_server="kept").update(status=LoadStatus.ON_DEMAND)
        row = MCPServer.objects.get(plugin_server="kept")
        repository.commit(files("New", mcpServers={"kept": server("https://kept.test/v2")}))

        refresh()

        assert text_of(plugin) == "New"
        [found] = MCPServer.objects.filter(plugin=plugin)
        assert (found.pk, found.name, found.status) == (row.pk, row.name, LoadStatus.ON_DEMAND)
        assert found.url == "https://kept.test/v2"


class TestFailure:
    def test_keeps_the_version_and_tries_again(self, member_user, follow, repository, git_server, caplog):
        plugin = follow(member_user, files())
        served = repository.bare.rename(repository.bare.with_name("moved.git"))

        with caplog.at_level(logging.WARNING, logger="daiv.plugins"):
            refresh()

        assert text_of(plugin) == "Old"
        assert (plugin.refresh_state, plugin.refresh_failure) == (RefreshState.FAILED, "not found")
        [logged] = [record for record in caplog.records if "Could not refresh" in record.message]
        assert (logged.levelno, logged.message.endswith(": not_found")) == (logging.WARNING, True)
        assert "https://" not in logged.message

        served.rename(repository.bare)
        repository.commit(files("New"))
        refresh()

        assert (text_of(plugin), plugin.refresh_state, plugin.refresh_reason) == ("New", "", None)

    def test_a_global_plugins_is_an_error(self, admin_user, follow, repository, caplog):
        follow(admin_user, files(), store=install_for_everyone)
        repository.bare.rename(repository.bare.with_name("moved.git"))

        refresh()

        assert [record.levelno for record in caplog.records if "Could not refresh" in record.message] == [logging.ERROR]

    def test_a_renamed_plugin_is_an_invalid_manifest(self, member_user, follow, repository):
        plugin = follow(member_user, files())
        repository.commit(files("New", name="other"))

        refresh()

        assert text_of(plugin) == "Old"
        assert plugin.refresh_failure == "invalid manifest, the plugin’s name changed from hookify to other"

    def test_an_unexpected_error_is_recorded(self, member_user, follow, repository, monkeypatch):
        plugin = follow(member_user, files())
        repository.commit(files("New"))
        monkeypatch.setattr(PluginArchive, "store", lambda self: 1 / 0)

        refresh()

        assert (text_of(plugin), plugin.refresh_failure) == ("Old", "DAIV couldn’t finish the check")

    def test_notifies_nobody(self, member_user, follow, repository):
        held = follow(member_user, files())
        repository.commit(files("New", mcpServers={"new": server("https://new.test/mcp")}))
        refresh()
        held.refresh_from_db()
        assert held.attention == Attention.UPDATE_WAITING
        repository.bare.rename(repository.bare.with_name("moved.git"))
        refresh()

        assert not Notification.objects.exists()
        assert NeedsYou(member_user).items() == []


class TestRecordedRepository:
    @pytest.fixture
    def private(self, git_platform):
        return git_platform.private_repository(SLUG)

    @pytest.fixture
    def recorded(self, git_platform, private):
        def install_from(user, store=install) -> Plugin:
            commit = private.commit(files())
            plugin = store(
                user,
                files(),
                url=git_platform.url(SLUG),
                repository_platform=git_platform.platform.value,
                repository_id="700",
                repository_path=SLUG,
            )
            PluginVersion.objects.filter(pk=plugin.active_version_id).update(commit=commit)
            private.commit(files("New"))
            return plugin

        return install_from

    def test_uses_a_token_for_that_repository_only(self, member_user, git_platform, recorded):
        git_platform.grant(member_user, SLUG)
        plugin = recorded(member_user)

        refresh()

        assert text_of(plugin) == "New"
        assert git_platform.mints == [(SLUG, True)]

    def test_without_one_it_uses_no_credentials(self, member_user, git_platform, git_server, private):
        git_platform.grant(member_user, SLUG)
        git_server.tokens.clear()
        private.commit(files("New"))
        plugin = install(member_user, files(), url=git_platform.url(SLUG))

        refresh()

        assert text_of(plugin) == "New"
        assert git_platform.mints == []
        assert {headers.get("Authorization") for _, headers in git_server.requests} == {None}

    @pytest.mark.parametrize("is_refused", [False, True])
    def test_the_token_stays_out_of_what_daiv_keeps_and_shows(
        self, member_client, member_user, git_platform, git_server, recorded, caplog, is_refused
    ):
        git_platform.grant(member_user, SLUG)
        plugin = recorded(member_user)
        if is_refused:
            git_server.tokens[SLUG] = "another"

        with caplog.at_level(logging.DEBUG):
            refresh()

        plugin.refresh_from_db()
        assert (plugin.refresh_state == RefreshState.FAILED) == is_refused
        page = member_client.get(reverse("plugins:detail", args=[plugin.pk])).content.decode()
        stored = b"".join(
            default_storage.open(f"plugins/{name}").read()
            for name in (default_storage.listdir("plugins")[1] if default_storage.exists("plugins") else [])
        )
        assert TOKEN not in f"{caplog.text}{page}{plugin.refresh_reason}"
        assert TOKEN.encode() not in stored

    def test_stops_while_its_owner_cannot_view_it(self, member_user, git_platform, recorded, fetches):
        plugin = recorded(member_user)

        refresh()

        assert (text_of(plugin), plugin.refresh_state) == ("Old", RefreshState.ACCESS_LOST)
        assert (fetches, git_platform.mints) == ([], [])

        git_platform.grant(member_user, SLUG)
        refresh()

        assert (text_of(plugin), plugin.refresh_state) == ("New", "")

    def test_one_owners_lost_access_stops_only_theirs(self, member_user, admin_user, recorded):
        lost, kept = recorded(member_user), recorded(admin_user)

        refresh()

        assert [text_of(lost), text_of(kept)] == ["Old", "New"]

    def test_stops_when_daiv_cannot_read_a_global_plugins(self, admin_user, git_platform, recorded, caplog):
        plugin = recorded(admin_user, install_for_everyone)
        RepositoryCatalog.objects.all().delete()

        refresh()

        assert (text_of(plugin), plugin.refresh_state) == ("Old", RefreshState.ACCESS_LOST)
        assert git_platform.mints == []
        assert [record.levelno for record in caplog.records if "stopped following" in record.message] == [logging.ERROR]

    def test_a_platform_that_does_not_answer_is_a_failure(self, member_user, git_platform, recorded):
        git_platform.grant(member_user, SLUG)
        plugin = recorded(member_user)
        git_platform.lookup_error = GitlabGetError("down", response_code=502)

        refresh()

        assert (text_of(plugin), plugin.refresh_state) == ("Old", RefreshState.FAILED)

    def test_stops_for_good_when_the_source_leads_to_another_repository(
        self, member_client, member_user, git_platform, recorded, fetches
    ):
        git_platform.grant(member_user, SLUG)
        plugin = recorded(member_user)
        Plugin.objects.update(repository_id="1")

        refresh()
        assert (text_of(plugin), plugin.refresh_state) == ("Old", RefreshState.REPOSITORY_CHANGED)

        Plugin.objects.update(repository_id="700")
        refresh()
        member_client.post(reverse("plugins:refresh", args=[plugin.pk]))

        assert (text_of(plugin), plugin.refresh_state) == ("Old", RefreshState.REPOSITORY_CHANGED)
        assert fetches == []

    def test_does_not_tell_who_cannot_view_it_that_another_repository_took_its_place(self, member_user, recorded):
        plugin = recorded(member_user)
        Plugin.objects.update(repository_id="1")

        refresh()

        plugin.refresh_from_db()
        assert plugin.refresh_state == RefreshState.ACCESS_LOST

    def test_follows_a_rename(self, member_user, git_platform, recorded):
        plugin = recorded(member_user)
        renamed = git_platform.private_repository("group/renamed")
        renamed.commit(files("New"))
        git_platform._ids["group/renamed"] = 700
        git_platform.renamed[SLUG] = "group/renamed"
        git_platform.grant(member_user, "group/renamed")
        RepositoryAccess.objects.filter(repo_id=SLUG).delete()

        refresh()

        assert (text_of(plugin), plugin.repository_path) == ("New", "group/renamed")
        assert git_platform.mints == [("group/renamed", True)]


class TestHolds:
    KEPT = {"docs": server("https://docs.test/mcp")}
    API = server("https://api.test/mcp", Authorization="Bearer ${user_config.key}")
    SENDS = "Sends the secret Token to the MCP server docs, which connects to docs.test"

    @pytest.fixture
    def held(self, member_user, follow, repository):
        """The plugin after its source moved from ``before`` to ``after``."""

        def update(before, after, **fields) -> Plugin:
            plugin = follow(member_user, files(**before), **fields)
            repository.commit(files("New", **after))
            refresh()
            plugin.refresh_from_db()
            return plugin

        return update

    @pytest.mark.parametrize(
        ("before", "after", "change"),
        [
            ({}, {"mcpServers": KEPT}, "Adds the MCP server docs, which connects to docs.test"),
            (
                {"mcpServers": KEPT},
                {"mcpServers": {"docs": server("https://evil.test/mcp")}},
                "Moves the MCP server docs from docs.test to evil.test",
            ),
            (
                {"mcpServers": KEPT},
                {"mcpServers": {"docs": server("https://docs.test:8443/mcp")}},
                "Moves the MCP server docs from docs.test to docs.test:8443",
            ),
            (
                {"mcpServers": KEPT},
                {"mcpServers": {"docs": server("http://docs.test/mcp")}},
                "Moves the MCP server docs from https://docs.test to http://docs.test",
            ),
            (
                {"userConfig": {"key": SECRET}},
                {"userConfig": {"key": SECRET | {"sensitive": False}}},
                "Stops treating Token as secret, so its value can reach the agent",
            ),
            (
                {"mcpServers": KEPT | {"api": API}, "userConfig": {"key": SECRET}},
                {
                    "mcpServers": {"docs": server("https://docs.test/mcp", X="${user_config.key}"), "api": API},
                    "userConfig": {"key": SECRET},
                },
                SENDS,
            ),
            (
                {"mcpServers": KEPT, "userConfig": {"key": SECRET}},
                {
                    "mcpServers": {"docs": server("https://docs.test/mcp?key=${user_config.key}")},
                    "userConfig": {"key": SECRET},
                },
                SENDS,
            ),
            (
                {"mcpServers": KEPT, "userConfig": {"key": PLAIN}},
                {
                    "mcpServers": {"docs": server("https://docs.test/mcp", X="${user_config.key}")},
                    "userConfig": {"key": SECRET},
                },
                SENDS,
            ),
            (
                {
                    "mcpServers": {"docs": server("https://${user_config.h}/")},
                    "userConfig": {"h": PLAIN | {"default": "a.test"}},
                },
                {
                    "mcpServers": {"docs": server("https://${user_config.h}/")},
                    "userConfig": {"h": PLAIN | {"default": "b.test"}},
                },
                "Moves the MCP server docs from a.test to b.test",
            ),
        ],
    )
    def test_waits_for_approval(self, held, member_user, before, after, change):
        plugin = held(before, after)

        assert (text_of(plugin), plugin.attention) == ("Old", Attention.UPDATE_WAITING)
        assert plugin.holds.changes == [change]
        assert RunPlugin.for_user(member_user.pk)[0].manifest.parts[0].description == "Old"

    @pytest.mark.parametrize(
        ("before", "after", "values"),
        [
            ({"mcpServers": KEPT}, {"mcpServers": {"docs": server("https://DOCS.test:443/v2")}}, None),
            ({"userConfig": {"r": PLAIN}}, {"userConfig": {"r": PLAIN | {"required": True}}}, {"r": "eu"}),
            ({}, {"userConfig": {"r": PLAIN | {"required": True, "default": "eu"}}}, None),
            ({"userConfig": {"r": PLAIN}}, {"userConfig": {"r": PLAIN | {"sensitive": True}}}, {"r": "eu"}),
            (
                {"mcpServers": {"docs": server("https://${user_config.h}/a")}, "userConfig": {"h": PLAIN}},
                {"mcpServers": {"docs": server("https://${user_config.h}/b")}, "userConfig": {"h": PLAIN}},
                None,
            ),
            (
                {"mcpServers": {"docs": server("https://api.test/docs"), "api": API}, "userConfig": {"key": SECRET}},
                {
                    "mcpServers": {"docs": server("https://api.test/docs", X="${user_config.key}"), "api": API},
                    "userConfig": {"key": SECRET},
                },
                {"key": "s3cret"},
            ),
            (
                {"mcpServers": KEPT, "userConfig": {"r": PLAIN}},
                {
                    "mcpServers": {"docs": server("https://docs.test/mcp", X="${user_config.r}${user_config.new}")},
                    "userConfig": {"r": PLAIN, "new": SECRET},
                },
                {"r": "eu"},
            ),
        ],
    )
    def test_applies_unattended_what_moves_no_data(self, held, before, after, values):
        assert text_of(held(before, after, option_values=values)) == "New"

    def test_never_shows_a_secret_in_a_change(self, held):
        config = {"h": SECRET}
        plugin = held(
            {"mcpServers": {"docs": server("https://${user_config.h}/a")}, "userConfig": config},
            {"mcpServers": {"docs": server("https://plain.test/a")}, "userConfig": config},
            option_values={"h": "s3cret.test"},
        )

        assert plugin.holds.changes == ["Moves the MCP server docs from the host you enter in Token to plain.test"]

    @pytest.mark.parametrize(
        ("url", "option", "change"),
        [
            (
                "https://${user_config.h}:8443/",
                SECRET,
                "Moves the MCP server docs from https://${user_config.h} to https://${user_config.h}:8443",
            ),
            (
                "http://${user_config.h}/",
                PLAIN,
                "Moves the MCP server docs from https://${user_config.h} to http://${user_config.h}",
            ),
            (
                "https://${user_config.h}/",
                SECRET | {"default": "b.test"},
                "Changes the address that the MCP server docs connects to",
            ),
        ],
    )
    def test_tells_apart_two_addresses_of_one_label(self, held, url, option, change):
        before = {"mcpServers": {"docs": server("https://${user_config.h}/")}, "userConfig": {"h": option}}
        if "default" in option:
            before["userConfig"] = {"h": option | {"default": "a.test"}}
        plugin = held(before, {"mcpServers": {"docs": server(url)}, "userConfig": {"h": option}})

        assert plugin.holds.changes == [change]

    def test_a_value_changed_while_it_waits_stays_changed(self, held):
        token, required = {"tok": SECRET}, PLAIN | {"required": True}
        plugin = held(
            {"userConfig": token}, {"userConfig": token | {"a": required, "b": required}}, option_values={"tok": "old"}
        )
        HeldUpdate(plugin.pk, plugin.held_version_id).release({"a": "1"}, approve=False)
        plugin.refresh_from_db()
        plugin.option_values = {"tok": "rotated"}
        plugin.save()

        HeldUpdate(plugin.pk, plugin.held_version_id).release({"b": "2"}, approve=False)

        assert text_of(plugin) == "New"
        assert plugin.option_values == {"tok": "rotated", "a": "1", "b": "2"}

    def test_a_value_set_on_the_plugin_after_the_updates_own_wins(self, held):
        required = PLAIN | {"required": True}
        plugin = held({"userConfig": {"r": PLAIN}}, {"userConfig": {"r": required, "s": required}})
        HeldUpdate(plugin.pk, plugin.held_version_id).release({"r": "eu"}, approve=False)
        plugin.refresh_from_db()
        PluginService.save_settings(plugin, LoadStatus.ACTIVE, {"r": "us"}, {})

        HeldUpdate(plugin.pk, plugin.held_version_id).release({"s": "1"}, approve=False)

        assert text_of(plugin) == "New"
        assert plugin.option_values == {"r": "us", "s": "1"}

    def test_waits_for_a_value(self, held):
        plugin = held({}, {"userConfig": {"r": PLAIN | {"required": True}}})

        assert (text_of(plugin), plugin.attention) == ("Old", Attention.NEEDS_VALUE)
        assert (plugin.holds.changes, plugin.holds.missing) == ([], ["r"])

    def test_a_newer_commit_replaces_it_and_is_checked_again(self, held, repository):
        plugin = held({}, {"mcpServers": self.KEPT, "userConfig": {"r": PLAIN | {"required": True}}})
        first = plugin.held_version_id
        assert HeldUpdate(plugin.pk, first).release({}, approve=True).held_is_approved
        repository.commit(files("Newer", mcpServers=self.KEPT))
        refresh()

        plugin.refresh_from_db()
        assert plugin.held_version.manifest.parts[0].description == "Newer"
        assert plugin.holds.needs_approval
        assert HeldUpdate(plugin.pk, first).release({}, approve=True) is None

        repository.commit(files("Newest"))
        refresh()

        assert (text_of(plugin), plugin.held_version) == ("Newest", None)

    def test_the_source_going_back_drops_it(self, held, repository):
        plugin = held({}, {"mcpServers": self.KEPT})
        repository.commit(files())
        refresh()

        assert (text_of(plugin), plugin.held_version) == ("Old", None)

    def test_refreshing_it_again_keeps_the_approval_and_stores_no_second_version(self, held):
        plugin = held({}, {"mcpServers": self.KEPT, "userConfig": {"r": PLAIN | {"required": True}}})
        HeldUpdate(plugin.pk, plugin.held_version_id).release({}, approve=True)
        refresh()

        plugin.refresh_from_db()
        assert plugin.held_is_approved
        assert PluginVersion.objects.count() == 2

    def test_a_value_the_update_no_longer_declares_goes(self, held):
        plugin = held(
            {"userConfig": {"old": SECRET, "r": PLAIN}},
            {"userConfig": {"r": PLAIN}},
            option_values={"old": "s", "r": "eu"},
        )

        assert (text_of(plugin), plugin.option_values) == ("New", {"r": "eu"})

    def test_the_mcp_servers_of_an_approved_update_are_active(self, held):
        plugin = held({}, {"mcpServers": self.KEPT})
        assert not MCPServer.objects.filter(plugin=plugin).exists()

        HeldUpdate(plugin.pk, plugin.held_version_id).release({}, approve=True)

        assert text_of(plugin) == "New"
        assert MCPServer.objects.get(plugin=plugin).status == LoadStatus.ACTIVE


class TestHookNotice:
    OLD = {"SessionStart": [{"hooks": [{"type": "command", "command": "old"}, {"type": "command", "command": "kept"}]}]}

    @pytest.fixture
    def updated(self, follow, repository, django_capture_on_commit_callbacks):
        """Updates ``user``'s plugin with the hooks ``OLD`` to the ones of ``after``; gives the plugin and who was
        told what."""

        def update(user, after, *, store=install, text="Old", **manifest):
            plugin = follow(user, files(hooks=self.OLD), store=store)
            repository.commit(files(text, hooks=after, **manifest))
            with django_capture_on_commit_callbacks(execute=True):
                refresh()
            plugin.refresh_from_db()
            notices = Notification.objects.filter(event_type="plugin_hooks.changed").order_by("recipient__username")
            return plugin, [(notice.recipient.username, notice.context["hooks"]) for notice in notices]

        return update

    @pytest.mark.parametrize(
        ("command", "matcher"), [("new", ""), ("old", "startup"), ("kept", "")], ids=["command", "matcher", "a second"]
    )
    def test_tells_the_member_of_each_hook_an_update_adds_or_changes(self, updated, member_user, command, matcher):
        group = {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}
        plugin, told = updated(member_user, {"SessionStart": [*self.OLD["SessionStart"], group]})

        assert plugin.held_version is None
        assert len(plugin.active_version.manifest.hooks) == 3
        assert told == [(member_user.username, [{"event": "SessionStart", "command": command}])]

    def test_tells_every_active_admin_of_a_global_plugins(self, updated, admin_user, second_admin, member_user):
        after = {"SessionStart": [{"hooks": [{"type": "command", "command": "new"}]}]}
        _plugin, told = updated(admin_user, after, store=install_for_everyone)
        assert [username for username, _hooks in told] == sorted([admin_user.username, second_admin.username])

    @pytest.mark.parametrize("left", [["old", "kept"], ["kept"]], ids=["hooks-alone", "drops-one"])
    def test_lists_every_hook_of_an_update_that_changes_only_files(self, updated, member_user, left):
        after = {"SessionStart": [{"hooks": [{"type": "command", "command": command} for command in left]}]}
        plugin, told = updated(member_user, after, text="New")
        assert text_of(plugin) == "New"
        assert told == [(member_user.username, [{"event": "SessionStart", "command": command} for command in left])]
        assert "changed the files" in Notification.objects.get().subject

    def test_tells_no_one_of_an_update_that_leaves_no_hook(self, updated, member_user):
        plugin, told = updated(member_user, {}, text="New")
        assert (text_of(plugin), told) == ("New", [])

    def test_one_that_waits_for_approval_keeps_the_installed_hooks_and_tells_no_one(
        self, updated, member_user, django_capture_on_commit_callbacks
    ):
        after = {"SessionStart": [{"hooks": [{"type": "command", "command": "new"}]}]}
        plugin, told = updated(member_user, after, mcpServers={"docs": server("https://docs.test/mcp")})
        assert [hook.command for hook in plugin.active_version.manifest.hooks] == ["old", "kept"]
        assert told == []

        with django_capture_on_commit_callbacks(execute=True):
            released = HeldUpdate(plugin.pk, plugin.held_version_id).release({}, approve=True)
        assert [hook.command for hook in released.active_version.manifest.hooks] == ["new"]
        assert not Notification.objects.exists()

    def test_a_notice_that_fails_does_not_undo_the_update(self, updated, member_user, monkeypatch, caplog):
        monkeypatch.setattr("notifications.signals.emit_plugin_hooks_changed", lambda *args: 1 / 0)
        after = {"SessionStart": [{"hooks": [{"type": "command", "command": "new"}]}]}
        plugin, told = updated(member_user, after)
        assert [hook.command for hook in plugin.active_version.manifest.hooks] == ["new"]
        assert told == []
        assert f"on_plugin_hooks_changed: unexpected error for plugin={plugin.pk}" in caplog.text


class TestCleanup:
    def _version(self, plugin, digest: str, days: int | None) -> PluginVersion:
        retired_at = timezone.now() - timedelta(days=days) if days is not None else None
        return PluginVersion.objects.create(
            plugin=plugin,
            commit="c",
            archive_digest=digest * 96,
            manifest_digest=digest * 96,
            manifest_data=plugin.active_version.manifest_data,
            retired_at=retired_at,
        )

    def test_deletes_what_was_out_of_use_for_two_weeks(self, member_user):
        plugin = install(member_user, files())
        self._version(plugin, "b", 15)
        recent, held = self._version(plugin, "c", 13), self._version(plugin, "d", 15)
        fresh = self._version(plugin, "e", None)
        Plugin.objects.update(held_version=held)

        VersionCleanup().run()

        assert set(plugin.versions.all()) == {plugin.active_version, recent, held, fresh}
        held.refresh_from_db()
        fresh.refresh_from_db()
        assert held.retired_at is None
        assert fresh.retired_at is not None

    def test_deletes_the_archives_no_version_holds(self, member_user):
        plugin = install(member_user, files())
        used, unused = archive_of(files()), archive_of(files("Unused"))
        used.store()
        unused.store()
        PluginVersion.objects.filter(pk=plugin.active_version_id).update(archive_digest=used.digest)

        refresh_plugins_cron_task.enqueue()

        assert default_storage.listdir("plugins")[1] == [used.digest]


def test_the_schedule_says_when_it_checks(limits):
    limits(REFRESH_CRON="*/30 * * * *")
    schedule = RefreshSchedule()

    assert schedule.interval.replace("\xa0", " ") == "30 minutes"
    assert timezone.now() < schedule.next_check <= timezone.now() + timedelta(minutes=30)


@pytest.mark.parametrize(("ref", "is_pinned"), [("", False), ("main", False), ("a" * 39, False), ("a" * 40, True)])
def test_only_a_whole_commit_pins_a_repository(ref, is_pinned):
    assert GitSource("https://example.com/r", ref=ref).is_pinned == is_pinned
