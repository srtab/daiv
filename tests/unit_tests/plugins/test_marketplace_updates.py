"""Keeping plugins installed from a marketplace on what it lists: what moves, stops and resumes them."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import Mock

import pytest
from django_tasks_db.models import DBTaskResult
from notifications.models import Notification
from notifications.needs_you import NeedsYou
from plugins.archives import ArchiveFetcher
from plugins.marketplace_entries import EntryOrigin
from plugins.marketplaces import MarketplaceRefresh, MarketplaceService
from plugins.models import Attention, Marketplace, MarketplaceProblem, Plugin, PluginVersion, RefreshState
from plugins.platform import InstallerAccess
from plugins.reasons import Code, PluginRefusedError
from plugins.runs import RunPlugin
from plugins.services import FetchStatus, PluginService
from plugins.sources import FetchedPlugin, GitSource, PluginFetcher, PluginFile
from plugins.storage import PluginArchive
from plugins.tasks import refresh_marketplace_plugin_task
from plugins.updates import HeldUpdate, RefreshRequest, SourceKey

from codebase.models import RepositoryCatalog
from tests.unit_tests.plugins.fake_platform import TOKEN
from tests.unit_tests.plugins.git_server import git
from tests.unit_tests.plugins.helpers import (
    SECRET,
    SKILL,
    entry,
    install,
    install_listed,
    marketplace_json,
    plugin_json,
    recorded_popen,
    refresh,
    skill,
    store_marketplace,
    stored_archives,
    text_of,
)

pytestmark = pytest.mark.django_db

BROKEN = {".claude-plugin/marketplace.json": "{"}
NPM = {"source": "npm", "package": "x"}
SERVERS = {"docs": {"type": "http", "url": "https://docs.test/mcp"}}
SHA, OTHER_SHA = "ab" * 32, "cd" * 32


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


@pytest.fixture
def team(admin_user, git_server):
    team = Team(admin_user, git_server.repository("team/marketplace"), git_server.url("team/marketplace"))
    team.publish(entry(), text="Old")
    return team


@pytest.fixture
def formatter(team):
    """The plugin ``formatter``, a folder of the marketplace's repository."""
    team.add()
    return team.install()


@pytest.fixture
def tool(git_server):
    """The repository ``owner/tool``, with an entry's source for it."""
    repository = git_server.repository("owner/tool")
    repository.commit({SKILL: skill("Old")})
    return repository


@pytest.fixture
def tool_url(git_server):
    return {"source": "url", "url": git_server.url("owner/tool")}


@pytest.fixture
def archives(monkeypatch):
    """Serves each archive a skill described by the first two digits of its SHA-256."""

    def fetch(self):
        text = skill(self.source.sha256[:2])
        return FetchedPlugin(self.source.sha256, {SKILL: PluginFile(text.encode())}, "p")

    monkeypatch.setattr(ArchiveFetcher, "fetch", fetch)


def archive(host: str = "files.example.com", path: str = "p.zip", sha256: str = SHA) -> dict[str, str]:
    return {"source": "archive", "url": f"https://{host}/{path}", "sha256": sha256}


class TestMoves:
    def test_one_commit_of_the_marketplace_moves_each_kind_of_plugin(self, team, git_server, member_user):
        tools = {name: git_server.repository(f"owner/{name}") for name in ("pinned", "listed")}
        first = tools["pinned"].commit({SKILL: skill("Old")})
        tools["listed"].commit({SKILL: skill("Old"), "more/x.md": skill("More")})
        pinned = {"source": "url", "url": git_server.url("owner/pinned")}
        listed = entry("listed", source={"source": "url", "url": git_server.url("owner/listed")})
        team.publish(entry(), entry("pinned", source=pinned | {"sha": first}), listed)
        team.add()
        plugins = [team.install(name) for name in ("formatter", "pinned", "listed")]
        before = [plugin.active_version_id for plugin in plugins]
        started = RunPlugin.for_user(member_user.pk)

        second = tools["pinned"].commit({SKILL: skill("New")})
        team.publish(
            entry(),
            entry("pinned", source=pinned | {"sha": second}),
            listed | {"commands": ["./more/x.md"]},
            text="New",
        )
        refresh()

        assert [text_of(plugin) for plugin in plugins[:2]] == ["New", "New"]
        text_of(plugins[2])
        assert {part.short_name for part in plugins[2].active_version.manifest.parts} == {"a", "x"}
        assert not {plugin.active_version_id for plugin in plugins} & set(before)
        assert [plugin.refresh_problem for plugin in plugins] == ["", "", ""]
        following = {plugin.name: plugin for plugin in RunPlugin.for_user(member_user.pk)}
        files = PluginArchive.load(following["formatter"].archive_digest).files()
        assert files[SKILL].content == skill("New").encode()
        old = next(plugin for plugin in started if plugin.name == "formatter")
        assert PluginArchive.load(old.archive_digest).files()[SKILL].content == skill("Old").encode()

    @pytest.mark.parametrize("change", ["ref", "path"])
    def test_an_entry_that_names_another_place_in_the_repository_moves_it(self, team, tool, tool_url, change):
        tool.commit({f"next/{SKILL}": skill("New")})
        tool.commit({SKILL: skill("New")}, branch="next")
        team.publish(entry("tool", source=tool_url | {"ref": "main", "source": "git-subdir", "path": "."}))
        tool.commit({SKILL: skill("Old")})
        team.add()
        plugin = team.install("tool")
        assert text_of(plugin) == "Old"

        moved = {"ref": "next"} if change == "ref" else {"path": "next"}
        source = tool_url | {"ref": "main", "source": "git-subdir", "path": "."} | moved
        team.publish(entry("tool", source=source))
        refresh()

        assert text_of(plugin) == "New"
        assert plugin.source == GitSource(tool_url["url"], source["ref"], "" if change == "ref" else "next")

    @pytest.mark.usefixtures("archives")
    @pytest.mark.parametrize("changed", [archive(sha256=OTHER_SHA), archive(path="v2/q.zip", sha256=OTHER_SHA)])
    def test_an_archive_of_the_same_host_moves_it(self, team, changed):
        team.publish(entry("tool", source=archive()))
        team.add()
        plugin = team.install("tool")
        team.publish(entry("tool", source=changed))

        refresh()

        assert (text_of(plugin), plugin.active_version.commit) == ("cd", OTHER_SHA)
        assert (plugin.url, plugin.sha256) == (changed["url"], OTHER_SHA)

    def test_the_entrys_text_alone_moves_it(self, team, formatter):
        team.publish(entry(description="Formats", strict=True))
        refresh()
        formatter.refresh_from_db()
        assert formatter.active_version.manifest.description == "Formats"

    @pytest.mark.parametrize("ref", ["main", "", "v1"])
    def test_a_source_that_moves_alone_moves_it(self, team, tool, tool_url, ref):
        if ref == "v1":
            tool.tag("v1")
        team.publish(entry("tool", source=tool_url | ({"ref": ref} if ref else {})))
        team.add()
        plugin = team.install("tool")
        tool.commit({SKILL: skill("New")})
        if ref == "v1":
            git(tool.worktree, "tag", "--force", "--annotate", "-m", "v1", "v1")
            git(tool.worktree, "push", "--quiet", "--force", "origin", "v1")

        refresh()

        assert text_of(plugin) == "New"

    def test_one_installed_before_digests_were_kept_moves_too(self, team, formatter):
        Plugin.objects.update(entry_digest="", checked_commit="")
        refresh()
        assert (text_of(formatter), PluginVersion.objects.count()) == ("Old", 1)
        assert formatter.entry_digest

        Plugin.objects.update(entry_digest="", checked_commit="")
        team.publish(entry(), text="New")
        refresh()
        assert text_of(formatter) == "New"


class TestNothingNew:
    def test_a_marketplace_that_moves_elsewhere_stores_no_version(self, team, formatter):
        commit = team.publish(entry(), entry("other"))
        refresh()
        formatter.refresh_from_db()
        assert (PluginVersion.objects.count(), formatter.refresh_problem) == (1, "")
        assert (formatter.checked_commit, formatter.checked_at is not None) == (commit, True)

    @pytest.mark.usefixtures("archives")
    def test_a_fixed_source_is_not_fetched_again(self, team, tool, tool_url, fetches):
        sha = tool.commit({SKILL: skill("Old")})
        team.publish(
            entry(), entry("tool", source=tool_url | {"sha": sha}), entry("packed", source=archive()), text="Old"
        )
        team.add()
        plugins = [team.install(name) for name in ("formatter", "tool", "packed")]
        fetches.clear()

        refresh()

        assert fetches == []
        for plugin in plugins:
            plugin.refresh_from_db()
            assert plugin.checked_at is not None


class TestMarketplaceAtACommit:
    def test_moves_only_the_plugins_that_live_elsewhere(self, team, tool, tool_url):
        commit = team.publish(entry(), entry("tool", source=tool_url))
        team.add(commit)
        inside, outside = team.install(), team.install("tool")
        marketplace = Marketplace.objects.get()

        for number, act in enumerate((refresh, MarketplaceRefresh(marketplace.pk).run)):
            team.publish(entry(), entry("tool", source=NPM), text="New")
            tool.commit({SKILL: skill(f"New {number}")})
            act()
            assert (text_of(inside), text_of(outside)) == ("Old", f"New {number}")


class TestMarketplaceProblems:
    def test_a_failed_marketplace_keeps_its_plugins_until_a_repair(self, team, tool, tool_url, fetches, caplog):
        team.publish(entry(), entry("tool", source=tool_url))
        team.add()
        plugins = [team.install(), team.install("tool")]
        tool.commit({SKILL: skill("New")})
        team.repository.commit(BROKEN)
        fetches.clear()

        refresh()

        assert fetches == []
        assert [(text_of(plugin), problem_of(plugin)) for plugin in plugins] == [
            ("Old", MarketplaceProblem.FAILED),
            ("Old", MarketplaceProblem.FAILED),
        ]
        assert [plugin.attention for plugin in plugins] == [Attention.REFRESH_FAILED] * 2
        [message] = messages_of(caplog)
        assert str([plugin.pk for plugin in plugins]) in message
        assert message.endswith(": invalid_marketplace")

        team.publish(entry(), entry("tool", source=tool_url), text="New")
        refresh()

        assert [(text_of(plugin), problem_of(plugin)) for plugin in plugins] == [("New", ""), ("New", "")]

    def test_a_plugins_own_refresh_tells_that_the_marketplace_failed(self, team, formatter, admin_user):
        team.repository.commit(BROKEN)
        RefreshRequest(formatter).start(admin_user)
        formatter.refresh_from_db()
        assert not RefreshRequest(formatter).is_running
        assert formatter.refresh_problem == MarketplaceProblem.FAILED

    def test_a_removed_one_leaves_its_plugins_as_they_are(self, team, formatter, git_server, caplog):
        with caplog.at_level(logging.WARNING, "daiv.plugins"):
            MarketplaceService.remove(Marketplace.objects.get())
        [record] = [record for record in caplog.records if record.name == "daiv.plugins"]
        assert record.levelno == logging.WARNING
        assert record.message.endswith(": marketplace_removed")
        assert f"[{formatter.pk}]" in record.message
        assert team.url.removeprefix("https://") not in record.message
        team.publish(entry(), text="New")
        git_server.requests.clear()

        refresh()
        refresh_marketplace_plugin_task.enqueue(plugin_id=formatter.pk)

        assert (text_of(formatter), formatter.refresh_problem) == ("Old", MarketplaceProblem.REMOVED)
        assert (formatter.attention, formatter.has_refresh) == (Attention.NOT_UPDATING, False)
        assert formatter.checked_at is not None
        assert git_server.requests == []


class TestEntryProblems:
    @pytest.mark.parametrize(
        ("changed", "document"),
        [
            ([entry("other")], {}),
            ([entry("renamed", source="./plugins/formatter")], {"renames": {"formatter": "renamed"}}),
            ([entry("other")], {"forceRemoveDeletedPlugins": True}),
        ],
    )
    def test_one_no_longer_listed_stays_until_it_is_again(self, team, formatter, caplog, changed, document):
        team.publish(*changed, text="New", **document)
        for _ in range(2):
            refresh()

        assert (text_of(formatter), formatter.refresh_problem) == ("Old", RefreshState.DELISTED)
        [message] = messages_of(caplog)
        assert message == (
            f"The plugin {formatter.pk} stopped following its marketplace source {source_id()}: delisted"
        )

        team.publish(entry())
        refresh()

        assert (text_of(formatter), formatter.refresh_problem) == ("New", "")

    @pytest.mark.parametrize(
        ("changed", "problem", "code"),
        [
            (entry(source=NPM), "it’s an npm package, which DAIV doesn’t install.", "entry_npm"),
            (entry(source=None), "its entry isn’t valid: “source” is missing.", "entry_invalid"),
        ],
    )
    def test_an_unusable_entry_stops_it_until_a_repair(self, team, formatter, caplog, changed, problem, code):
        team.publish(changed, text="New")
        for _ in range(2):
            refresh()

        assert (text_of(formatter), formatter.refresh_problem) == ("Old", RefreshState.ENTRY_UNUSABLE)
        assert formatter.entry_problem == problem
        [message] = messages_of(caplog)
        assert message.endswith(f": {code}")

        team.publish(entry())
        refresh()

        assert (text_of(formatter), formatter.refresh_problem, formatter.entry_problem) == ("New", "", "")

    @pytest.mark.parametrize(
        ("changed", "files", "failure", "code"),
        [
            (
                entry(strict=False, commands=["./x.md"]),
                plugin_json(name="formatter"),
                "its plugin.json and its marketplace entry both list parts",
                "conflicting_manifests",
            ),
            (entry(source="../x"), {}, "its path leads outside the marketplace’s repository", "entry_escapes"),
            (
                entry(),
                plugin_json(name="tidier"),
                "invalid manifest, the plugin’s name changed from formatter to tidier",
                "invalid_manifest",
            ),
        ],
    )
    def test_a_refused_update_fails_with_its_reason(self, team, formatter, caplog, changed, files, failure, code):
        team.repository.commit({f"plugins/formatter/{path}": content for path, content in files.items()})
        team.publish(changed, text="New")

        refresh()

        assert (text_of(formatter), formatter.refresh_problem) == ("Old", RefreshState.FAILED)
        assert formatter.refresh_failure == failure
        [message] = messages_of(caplog)
        assert message == (
            f"Could not refresh the plugin {formatter.pk} from its marketplace source {source_id()}: {code}"
        )

    @pytest.mark.usefixtures("archives")
    @pytest.mark.parametrize(
        ("code", "failure"),
        [
            (Code.DIGEST_MISMATCH, "the archive’s SHA-256 doesn’t match the one its entry gives"),
            (Code.UNSUPPORTED_SOURCE, "the archive isn’t a tar or zip DAIV can read"),
        ],
    )
    def test_a_refused_archive_fails_with_its_reason(self, team, monkeypatch, code, failure):
        team.publish(entry("tool", source=archive()))
        team.add()
        plugin = team.install("tool")
        version = plugin.active_version_id
        team.publish(entry("tool", source=archive(sha256=OTHER_SHA)))
        monkeypatch.setattr(ArchiveFetcher, "fetch", Mock(side_effect=PluginRefusedError(code)))

        refresh()

        plugin.refresh_from_db()
        assert (plugin.active_version_id, plugin.refresh_problem) == (version, RefreshState.FAILED)
        assert plugin.refresh_failure == failure

    def test_a_failure_that_daiv_caused_reads_so_and_is_tried_again(self, team, formatter, monkeypatch):
        team.publish(entry(), text="New")
        with monkeypatch.context() as patched:
            patched.setattr("plugins.marketplace_updates.PluginArchive.build", Mock(side_effect=RuntimeError))
            refresh()
        assert (text_of(formatter), formatter.refresh_failure) == ("Old", "DAIV couldn’t finish the check")
        refresh()
        assert (text_of(formatter), formatter.refresh_problem) == ("New", "")

    def test_a_stop_notifies_nobody(self, team, formatter, admin_user):
        team.publish(entry("other"))
        refresh()
        assert NeedsYou(admin_user).items() == []
        assert not Notification.objects.exists()


class TestOrigin:
    def test_another_repository_stops_it_until_the_entry_goes_back(self, team, tool, tool_url, git_server, caplog):
        git_server.repository("owner/fork").commit({SKILL: skill("Fork")})
        team.publish(entry("tool", source=tool_url))
        team.add()
        plugin = team.install("tool")
        team.publish(entry("tool", source=tool_url | {"url": git_server.url("owner/fork")}))
        for _ in range(2):
            refresh()

        assert (text_of(plugin), plugin.refresh_problem) == ("Old", RefreshState.REPOSITORY_CHANGED)
        assert (plugin.url, len(messages_of(caplog))) == (tool_url["url"], 1)

        tool.commit({SKILL: skill("New")})
        team.publish(entry("tool", source=tool_url))
        refresh()

        assert (text_of(plugin), plugin.refresh_problem) == ("New", "")

    def test_its_own_refresh_moves_a_stopped_one_whose_entry_went_back(
        self, team, tool, tool_url, git_server, admin_user
    ):
        git_server.repository("owner/fork").commit({SKILL: skill("Fork")})
        team.publish(entry("tool", source=tool_url))
        team.add()
        plugin = team.install("tool")
        team.publish(entry("tool", source=tool_url | {"url": git_server.url("owner/fork")}))
        refresh()
        plugin.refresh_from_db()
        assert plugin.refresh_problem == RefreshState.REPOSITORY_CHANGED
        tool.commit({SKILL: skill("New")})
        team.publish(entry("tool", source=tool_url))

        RefreshRequest(plugin).start(admin_user)

        assert (text_of(plugin), plugin.refresh_problem) == ("New", "")

    @pytest.mark.usefixtures("archives")
    @pytest.mark.parametrize(
        ("before", "after", "state"),
        [
            (archive(), archive("other.example.com", sha256=OTHER_SHA), RefreshState.HOST_CHANGED),
            (archive(), "./plugins/formatter", RefreshState.REPOSITORY_CHANGED),
            ("./plugins/formatter", archive(), RefreshState.HOST_CHANGED),
            ("./plugins/formatter", archive("git.example.com"), RefreshState.REPOSITORY_CHANGED),
        ],
    )
    def test_an_archive_elsewhere_or_another_kind_of_source_stops_it(self, team, before, after, state):
        team.publish(entry(source=before))
        team.add()
        plugin = team.install()
        version = plugin.active_version_id
        team.publish(entry(source=after))
        refresh()
        plugin.refresh_from_db()
        assert (plugin.active_version_id, plugin.refresh_problem) == (version, state)

        team.publish(entry(source=before))
        refresh()
        assert problem_of(plugin) == ""


class TestPlatform:
    """A private marketplace, and a plugin in another private repository of the platform."""

    SLUG = "team/tool"

    @pytest.fixture
    def private(self, git_platform):
        repository = git_platform.private_repository(self.SLUG)
        repository.commit({SKILL: skill("Old")})
        return repository

    @pytest.fixture
    def source(self, git_platform):
        return {"source": "url", "url": git_platform.url(self.SLUG)}

    @pytest.fixture
    def team(self, admin_user, git_platform, private, source):
        slug = "team/marketplace"
        team = Team(admin_user, git_platform.private_repository(slug), git_platform.url(slug))
        team.publish(entry(), entry("tool", source=source), text="Old")
        team.add()
        return team

    @pytest.fixture
    def plugin(self, team):
        return team.install("tool")

    def test_the_token_stays_out_of_what_daiv_keeps(self, team, private, git_platform, caplog, monkeypatch):
        commands = []
        monkeypatch.setattr("plugins.sources.subprocess.Popen", recorded_popen(commands))
        plugins = [team.install(), team.install("tool")]
        private.commit({SKILL: skill("New")})
        team.publish(entry(), entry("tool", source={"source": "url", "url": git_platform.url(self.SLUG)}), text="New")
        git_platform.mints.clear()

        with caplog.at_level(logging.DEBUG):
            refresh()
            git_platform.server.tokens[self.SLUG] = "another"
            private.commit({SKILL: skill("Newer")})
            refresh()

        assert [text_of(plugin) for plugin in plugins] == ["New", "New"]
        assert [plugin.refresh_problem for plugin in plugins] == ["", RefreshState.FAILED]
        assert {slug for slug, _ in git_platform.mints} == {"team/marketplace", self.SLUG}
        rows = [*Plugin.objects.values(), *PluginVersion.objects.values(), *Marketplace.objects.values()]
        contents = [PluginArchive.load(digest).content for digest in stored_archives()]
        assert commands
        assert contents
        assert TOKEN not in f"{caplog.text}{commands}{rows}{contents}"

    def test_lost_access_stops_it_until_it_returns(self, team, plugin, private, git_platform, caplog):
        private.commit({SKILL: skill("New")})
        RepositoryCatalog.objects.filter(slug=self.SLUG).delete()
        for _ in range(2):
            refresh()

        assert (text_of(plugin), plugin.refresh_problem) == ("Old", RefreshState.ACCESS_LOST)
        assert len(messages_of(caplog)) == 1

        git_platform.catalog(self.SLUG)
        refresh()

        assert (text_of(plugin), plugin.refresh_problem) == ("New", "")

    def test_a_repository_that_is_gone_is_lost_access(self, plugin, git_platform):
        del git_platform._ids[self.SLUG]
        refresh()
        assert problem_of(plugin) == RefreshState.ACCESS_LOST

    @pytest.mark.parametrize("is_readable", [True, False])
    def test_an_entry_that_names_another_one_is_not_lost_access(self, team, plugin, git_platform, is_readable):
        if is_readable:
            git_platform.private_repository("team/fork").commit({SKILL: skill("Fork")})
        git_platform.mints.clear()
        team.publish(entry("tool", source={"source": "url", "url": git_platform.url("team/fork")}))

        refresh()

        assert (text_of(plugin), plugin.refresh_problem) == ("Old", RefreshState.REPOSITORY_CHANGED)
        assert ("team/fork", True) not in git_platform.mints

    def test_another_repository_at_its_path_stops_it(self, plugin, private, git_platform):
        private.commit({SKILL: skill("New")})
        git_platform._ids[self.SLUG] = 999
        refresh()
        assert (text_of(plugin), plugin.refresh_problem) == ("Old", RefreshState.REPOSITORY_CHANGED)

    @pytest.mark.parametrize("is_entry_changed", [True, False])
    def test_a_rename_is_followed(self, team, plugin, git_platform, is_entry_changed):
        git_platform.private_repository("team/renamed").commit({SKILL: skill("New")})
        git_platform._ids["team/renamed"] = git_platform._ids[self.SLUG]
        git_platform.renamed[self.SLUG] = "team/renamed"
        if is_entry_changed:
            team.publish(entry("tool", source={"source": "url", "url": git_platform.url("team/renamed")}))

        refresh()

        assert (text_of(plugin), plugin.refresh_problem) == ("New", "")
        assert plugin.repository_path == "team/renamed"

    def test_a_plugin_in_a_renamed_marketplace_moves_with_it(self, team, git_platform):
        plugin = team.install()
        files = marketplace_json(entry()) | {f"plugins/formatter/{SKILL}": skill("New")}
        git_platform.private_repository("team/renamed").commit(files)
        git_platform._ids["team/renamed"] = git_platform._ids["team/marketplace"]
        git_platform.renamed["team/marketplace"] = "team/renamed"

        refresh()

        assert (text_of(plugin), plugin.repository_path) == ("New", "team/renamed")

    def test_a_marketplace_at_another_repository_stops_its_plugins_until_it_is_back(self, team, git_platform, private):
        plugins = [team.install(), team.install("tool")]
        private.commit({SKILL: skill("New")})
        own = git_platform._ids["team/marketplace"]
        git_platform._ids["team/marketplace"] = 999
        refresh()
        assert [(text_of(plugin), problem_of(plugin)) for plugin in plugins] == [
            ("Old", MarketplaceProblem.STOPPED),
            ("Old", MarketplaceProblem.STOPPED),
        ]

        git_platform._ids["team/marketplace"] = own
        refresh()
        assert [text_of(plugin) for plugin in plugins] == ["Old", "New"]
        assert [problem_of(plugin) for plugin in plugins] == ["", ""]


class TestAddedAgain:
    def test_resumes_the_plugins_at_any_branch(self, team, tool, tool_url):
        team.publish(entry(), entry("tool", source=tool_url))
        team.add()
        plugins = [team.install(), team.install("tool")]
        MarketplaceService.remove(Marketplace.objects.get())
        files = marketplace_json(entry(), entry("tool", source=tool_url | {"ref": "next"}))
        tool.commit({SKILL: skill("New")}, branch="next")
        team.repository.commit(files | {f"plugins/formatter/{SKILL}": skill("New")}, branch="next")

        state = team.add("next")

        assert state["resumed"] == 2
        assert [problem_of(plugin) for plugin in plugins] == ["", ""]
        refresh()
        assert [(text_of(plugin), plugin.refresh_problem) for plugin in plugins] == [("New", ""), ("New", "")]

    def test_a_fork_resumes_none(self, team, formatter, git_server, admin_user):
        MarketplaceService.remove(Marketplace.objects.get())
        fork = Team(admin_user, git_server.repository("fork/marketplace"), git_server.url("fork/marketplace"))
        fork.publish(entry(), text="Fork")
        assert fork.add()["resumed"] == 0
        refresh()
        assert (text_of(formatter), formatter.refresh_problem) == ("Old", MarketplaceProblem.REMOVED)

    @pytest.mark.parametrize("is_same", [True, False])
    def test_a_recorded_repository_counts_by_its_id(self, admin_user, git_platform, is_same):
        slug = "team/marketplace"
        team = Team(admin_user, git_platform.private_repository(slug), git_platform.url(slug))
        team.publish(entry(), text="Old")
        team.add()
        plugin = team.install()
        MarketplaceService.remove(Marketplace.objects.get())
        if is_same:
            git_platform.private_repository("team/renamed").commit(marketplace_json(entry()))
            git_platform._ids["team/renamed"] = git_platform._ids[slug]
            team.url = git_platform.url("team/renamed")
        else:
            git_platform._ids[slug] = 999

        assert team.add()["resumed"] == is_same

        plugin.refresh_from_db()
        assert (plugin.marketplace is not None) == is_same
        assert ("renamed" in plugin.marketplace_url) == is_same

    def test_a_renamed_one_can_be_added_again_from_what_its_plugins_keep(self, admin_user, git_platform):
        slug, renamed = "team/marketplace", "team/renamed"
        team = Team(admin_user, git_platform.private_repository(slug), git_platform.url(slug))
        team.publish(entry(), text="Old")
        team.add()
        plugin = team.install()
        git_platform.private_repository(renamed).commit(marketplace_json(entry()) | {f"plugins/formatter/{SKILL}": "x"})
        git_platform._ids[renamed] = git_platform._ids[slug]
        git_platform.renamed[slug] = renamed
        refresh()

        MarketplaceService.remove(Marketplace.objects.get())

        plugin.refresh_from_db()
        team.url = plugin.marketplace_url
        assert GitSource(team.url).repository.endswith(renamed)
        assert team.add()["resumed"] == 1


class TestHolds:
    KEPT = {"api": {"type": "http", "url": "https://api.test/mcp"}}
    SENDS = {"api": {"type": "http", "url": "https://api.test/mcp", "headers": {"X": "${user_config.key}"}}}
    REGION = {"type": "string", "title": "Region", "description": "d", "required": True}

    @pytest.mark.parametrize("by_entry", [True, False])
    @pytest.mark.parametrize(
        ("before", "after", "attention"),
        [
            ({}, {"mcpServers": SERVERS}, Attention.UPDATE_WAITING),
            ({}, {"userConfig": {"r": REGION}}, Attention.NEEDS_VALUE),
            (
                {"mcpServers": KEPT, "userConfig": {"key": SECRET}},
                {"mcpServers": SENDS, "userConfig": {"key": SECRET}},
                Attention.UPDATE_WAITING,
            ),
        ],
    )
    def test_an_update_waits_as_a_direct_installs_does(self, team, member_user, before, after, attention, by_entry):
        def publish(fields: dict[str, Any], text: str) -> None:
            if not by_entry:
                [(path, content)] = plugin_json(name="formatter", **fields).items()
                team.repository.commit({f"plugins/formatter/{path}": content})
            team.publish(entry(**fields if by_entry else {}), text=text)

        publish(before, "Old")
        team.add()
        plugin = team.install()
        publish(after, "New")

        refresh()

        assert (text_of(plugin), plugin.attention) == ("Old", attention)
        [running] = RunPlugin.for_user(member_user.pk)
        assert running.manifest.parts[0].description == "Old"
        HeldUpdate(plugin.pk, plugin.held_version_id).release({"r": "eu"} if "r" in str(after) else {}, approve=True)
        assert text_of(plugin) == "New"

    @pytest.mark.parametrize("stop", ["dropped", "removed"])
    def test_a_held_update_can_be_released_after_updates_stopped(self, team, formatter, stop):
        team.publish(entry(mcpServers=SERVERS), text="New")
        refresh()
        if stop == "dropped":
            team.publish(entry("other"))
            refresh()
        else:
            MarketplaceService.remove(Marketplace.objects.get())
        plugin = Plugin.objects.get(pk=formatter.pk)
        assert (plugin.attention, bool(plugin.refresh_problem)) == (Attention.UPDATE_WAITING, True)

        HeldUpdate(plugin.pk, plugin.held_version_id).release({}, approve=True)

        assert text_of(plugin) == "New"
        assert plugin.attention == Attention.NOT_UPDATING


class TestRaces:
    @pytest.mark.parametrize("is_added_again", [True, False])
    def test_a_marketplace_that_goes_meanwhile_applies_nothing(self, team, formatter, during_fetch, is_added_again):
        team.publish(entry(), text="New")

        def remove() -> None:
            MarketplaceService.remove(Marketplace.objects.get())
            if is_added_again:
                team.add()

        during_fetch(PluginFetcher, remove)
        refresh()

        assert text_of(formatter) == "Old"
        assert (formatter.checked_commit, formatter.checked_at) == ("", None)
        assert (formatter.marketplace is None) != is_added_again

    @pytest.mark.usefixtures("database_task_backend")
    @pytest.mark.parametrize(
        ("changes", "state", "queued"), [({"commit": "b" * 40}, "", 2), ({}, "", 1), ({}, RefreshState.ACCESS_LOST, 2)]
    )
    def test_a_refresh_already_queued_stands_in_only_when_the_listing_stayed(
        self, admin_user, monkeypatch, changes, state, queued
    ):
        marketplace = store_marketplace(entry())
        plugin = install_listed(admin_user, marketplace, "formatter")
        refresh_marketplace_plugin_task.enqueue(plugin_id=plugin.pk)
        Marketplace.objects.update(refresh_state=state)
        monkeypatch.setattr(MarketplaceRefresh, "_changes", staticmethod(lambda *_: changes))

        MarketplaceRefresh(marketplace.pk).run()

        assert DBTaskResult.objects.filter(task_path__endswith="refresh_marketplace_plugin_task").count() == queued


def test_a_direct_install_is_left_out_of_it(admin_user):
    plugin = install(admin_user)
    refresh_marketplace_plugin_task.enqueue(plugin_id=plugin.pk)
    plugin.refresh_from_db()
    assert plugin.checked_at is None
