"""Installing a plugin from a marketplace: the entry it reads, the review and the install."""

from __future__ import annotations

import logging
import subprocess  # noqa: S404
from types import SimpleNamespace

from django.db.models.sql.compiler import SQLCompiler, SQLInsertCompiler
from django.urls import reverse

import pytest
from asgiref.sync import async_to_sync
from plugins.archives import ArchiveFetcher
from plugins.marketplace_entries import EntryOrigin, ListedPlugin
from plugins.marketplaces import MarketplaceService
from plugins.models import Marketplace, Plugin, PluginScope
from plugins.platform import InstallerAccess
from plugins.reasons import Reason
from plugins.runs import RunPlugin
from plugins.services import FetchStatus, PluginService
from plugins.sources import FetchedPlugin, GitSource, PluginFetcher, PluginFile
from plugins.storage import PluginArchive
from plugins.tasks import refresh_plugins_cron_task, review_plugin_task
from sessions.executor.run import _run_plugins

from accounts.models import Role
from automation.agent.plugin_skills import PluginSkills
from core.models import LoadStatus
from tests.unit_tests.plugins.fake_platform import TOKEN
from tests.unit_tests.plugins.helpers import (
    COMMIT,
    assert_nothing_stored,
    before_the_lock,
    entry,
    install,
    install_for_everyone,
    install_listed,
    marketplace_json,
    plugin_json,
    recorded_popen,
    refusal,
    skill,
    soup,
    store_marketplace,
)
from tests.unit_tests.plugins.test_archives import PUBLIC

pytestmark = pytest.mark.django_db

EXPIRED = "This review expired. Select Review again."
TAKEN = "A global plugin named formatter is already installed."
NOT_ADMIN = "Only admins can install plugins from marketplaces."
FILES = {"skills/tidy/SKILL.md": skill("Tidies")}


@pytest.fixture
def served(git_server):
    repository = git_server.repository("team/marketplace")
    repository.commit({f"plugins/formatter/{path}": content for path, content in FILES.items()})
    return repository


@pytest.fixture
def listed(git_server, served):
    """Stores the marketplace of ``served``'s last commit, or lists other plugins in it."""

    def store(*plugins, **document) -> Marketplace:
        commit = served.commit({"touched": "x"})
        return store_marketplace(
            *(plugins or [entry()]), document=document, url=git_server.url("team/marketplace"), commit=commit
        )

    return store


def relist(marketplace: Marketplace, *plugins, commit: str = "") -> None:
    marketplace.document = marketplace.document | {"plugins": list(plugins)}
    marketplace.commit = commit or marketplace.commit
    marketplace.save()


def review(user, marketplace: Marketplace, name: str = "formatter") -> dict:
    origin = EntryOrigin(marketplace.pk, marketplace.name, name)
    return PluginService(user).start_listed_review(origin).read()


def confirm(user, reviewed: dict, **kwargs) -> dict:
    return PluginService(user).start_install(reviewed["token"], **kwargs).read()


def refused(state: dict) -> str:
    assert state["status"] == FetchStatus.REFUSED
    return Reason.from_dict(state["reason"]).refusal


class TestReview:
    def test_leaves_the_plugin_for_the_page_and_stores_nothing(self, admin_user, listed):
        marketplace = listed()
        state = review(admin_user, marketplace)
        assert (state["status"], state["scope"]) == (FetchStatus.REVIEWED, PluginScope.GLOBAL)
        assert EntryOrigin.of(state) == EntryOrigin(marketplace.pk, "team-marketplace", "formatter")
        assert state["manifest"]["name"] == "formatter"
        assert_nothing_stored()

    @pytest.mark.parametrize(
        ("source", "text"),
        [
            ({"source": "npm", "package": "x"}, "It’s an npm package, which DAIV doesn’t install."),
            ("../x", "Its path leads outside the marketplace’s repository."),
        ],
    )
    def test_refuses_an_unusable_entry_without_a_fetch(self, admin_user, listed, git_server, monkeypatch, source, text):
        marketplace = listed(entry(source=source))
        monkeypatch.setattr(subprocess, "Popen", None)
        assert refusal(review, admin_user, marketplace).refusal == text
        assert git_server.requests == []

    def test_refuses_who_is_not_an_admin(self, member_user, listed, git_server):
        assert refusal(review, member_user, listed()).refusal == NOT_ADMIN
        assert git_server.requests == []

    def test_names_the_source_it_cannot_read(self, admin_user, listed, git_server):
        marketplace = listed(entry(source={"source": "url", "url": git_server.url("gone")}))
        source = f"git.example.com:{git_server.port}/gone"
        assert refused(review(admin_user, marketplace)) == (
            f"Not found. DAIV can’t read {source}, where this plugin lives."
        )

    def test_refuses_two_manifests_that_conflict(self, admin_user, listed, served):
        served.commit({f"plugins/formatter/{path}": text for path, text in plugin_json().items()})
        marketplace = listed(entry(strict=False, commands=["./x.md"]))
        assert refused(review(admin_user, marketplace)) == (
            "Its plugin.json and its marketplace entry both list parts, and the entry doesn’t allow that."
        )

    @pytest.mark.parametrize(
        ("limit", "text"),
        [
            ({"MAX_BYTES": 10}, "It’s larger than 10\xa0bytes or 2,000 files, the most a plugin may hold."),
            ({"MAX_PER_PERSON": 0}, "The instance has 0 global plugins, the most allowed. Remove one first."),
        ],
    )
    def test_over_a_limit_reads_as_a_direct_install(self, admin_user, listed, limits, limit, text):
        marketplace = listed()
        limits(MAX_FILES=2000, **limit)
        if "MAX_PER_PERSON" in limit:
            assert refusal(review, admin_user, marketplace).refusal == text
        else:
            assert refused(review(admin_user, marketplace)) == text
        assert_nothing_stored()

    def test_a_link_that_leads_out_is_refused(self, admin_user, listed, served):
        served.commit({}, links={"plugins/formatter/out": "../../../etc"})
        assert refused(review(admin_user, listed())).startswith("It holds a link, a special file, or a path")

    @pytest.mark.usefixtures("database_task_backend")
    def test_one_fetch_at_a_time(self, admin_user, listed):
        marketplace = listed()
        assert review(admin_user, marketplace)["status"] == FetchStatus.RUNNING
        assert refusal(review, admin_user, marketplace).refusal.startswith("DAIV is still fetching another plugin")

    @pytest.mark.usefixtures("database_task_backend")
    def test_the_worker_fetches_what_the_marketplace_lists_by_then(self, admin_user, listed, served):
        marketplace = listed()
        origin = EntryOrigin(marketplace.pk, marketplace.name, "formatter")
        fetch = PluginService(admin_user).start_listed_review(origin)
        commit = served.commit({"plugins/formatter/skills/later/SKILL.md": skill()})
        relist(marketplace, entry(), commit=commit)

        review_plugin_task.func(admin_user.pk, fetch.id)

        state = fetch.read()
        assert (state["status"], state["commit"]) == (FetchStatus.REVIEWED, commit)


class TestInstall:
    def test_stores_a_global_plugin_with_its_origin(self, admin_user, second_admin, listed):
        option = {"type": "string", "title": "Style", "description": "d", "required": True}
        marketplace = listed(entry(userConfig={"style": option}))
        marketplace.repository_platform, marketplace.repository_id = "gitlab", "7"
        marketplace.save()

        reviewed = review(admin_user, marketplace)
        state = confirm(admin_user, reviewed, status=LoadStatus.ON_DEMAND, values={"style": "tight"})

        plugin = Plugin.objects.get()
        assert (state["status"], state["plugin_id"]) == (FetchStatus.INSTALLED, plugin.pk)
        assert (plugin.scope, plugin.user, plugin.installed_by) == (PluginScope.GLOBAL, None, admin_user)
        assert (plugin.status, plugin.option_values) == (LoadStatus.ON_DEMAND, {"style": "tight"})
        assert (plugin.marketplace, plugin.marketplace_name, plugin.marketplace_entry) == (
            marketplace,
            "team-marketplace",
            "formatter",
        )
        assert (plugin.marketplace_url, plugin.marketplace_platform, plugin.marketplace_repository_id) == (
            marketplace.url,
            "gitlab",
            "7",
        )
        assert plugin.source == GitSource(marketplace.url, marketplace.commit, "plugins/formatter")

        MarketplaceService.remove(marketplace)
        plugin.refresh_from_db()
        assert (plugin.marketplace, plugin.marketplace_name) == (None, "team-marketplace")
        assert plugin.marketplace_url == marketplace.url

    def test_a_run_loads_it_over_a_members_own(self, admin_user, member_user, listed):
        install(member_user, plugin_json(name="formatter") | {"skills/own/SKILL.md": skill()})
        marketplace = listed()
        confirm(admin_user, review(admin_user, marketplace))
        for _ in ("installed", "its marketplace removed"):
            [loaded] = RunPlugin.for_user(member_user.pk)
            assert [part.name for part in loaded.manifest.parts] == ["formatter:tidy"]
            Marketplace.objects.all().delete()

    @pytest.mark.parametrize(
        ("source", "root"), [("./plugins/formatter", None), ("formatter", "./plugins"), ("formatter", "plugins")]
    )
    def test_a_folder_installs_at_the_listings_commit(self, admin_user, listed, served, source, root):
        marketplace = listed(entry(source=source), metadata={"pluginRoot": root})
        served.commit({"plugins/formatter/skills/later/SKILL.md": skill()})
        confirm(admin_user, review(admin_user, marketplace))
        version = Plugin.objects.get().active_version
        assert version.commit == marketplace.commit
        assert [part.short_name for part in version.manifest.parts] == ["tidy"]

    def test_the_whole_repository_installs(self, admin_user, listed, served):
        served.commit({"skills/a/SKILL.md": skill(), "skills/b/SKILL.md": skill()})
        marketplace = listed(entry(source="./", skills=["./skills/a"]))
        confirm(admin_user, review(admin_user, marketplace))
        plugin = Plugin.objects.get()
        assert plugin.subdirectory == ""
        assert [part.name for part in plugin.active_version.manifest.parts] == ["formatter:a"]

    @pytest.mark.parametrize("is_relative", [True, False])
    def test_skills_it_adds_join_the_plugins_own_outside_the_root(
        self, admin_user, listed, served, git_server, is_relative
    ):
        files = {"skills/own/SKILL.md": skill(), "more/extra/SKILL.md": skill()}
        if is_relative:
            served.commit({f"plugins/tool/{path}": content for path, content in files.items()})
            source = "./plugins/tool"
        else:
            git_server.repository("owner/tool").commit(files)
            source = {"source": "url", "url": git_server.url("owner/tool")}
        marketplace = listed(entry(source=source, skills=["./more/extra"]))
        confirm(admin_user, review(admin_user, marketplace))
        parts = Plugin.objects.get().active_version.manifest.parts
        assert [part.short_name for part in parts] == ["extra", "own"]

    def test_a_sha_wins_over_the_ref(self, admin_user, listed, git_server):
        repository = git_server.repository("owner/tool")
        first = repository.commit({"tools/x/skills/a/SKILL.md": skill()})
        repository.commit({"tools/x/skills/b/SKILL.md": skill()}, branch="next")
        for kind in ({"source": "url"}, {"source": "git-subdir", "path": "tools/x"}):
            source = kind | {"url": git_server.url("owner/tool"), "ref": "next", "sha": first}
            marketplace = listed(entry(source=source, skills="./tools/x/skills" if "path" not in kind else None))
            confirm(admin_user, review(admin_user, marketplace))
            plugin = Plugin.objects.get()
            assert plugin.active_version.commit == plugin.ref == first
            assert [part.short_name for part in plugin.active_version.manifest.parts] == ["a"]
            plugin.delete()
            marketplace.delete()

    def test_an_archive_installs_without_credentials_under_its_digest(self, admin_user, listed, monkeypatch):
        fetchers = []

        def fetch(self):
            fetchers.append(self.source)
            return FetchedPlugin(self.source.sha256, {"skills/a/SKILL.md": PluginFile(skill().encode())}, "p")

        monkeypatch.setattr(ArchiveFetcher, "fetch", fetch)
        source = {"source": "archive", "url": "https://files.example.com/p.zip", "sha256": "ab" * 32}
        confirm(admin_user, review(admin_user, listed(entry(source=source, version=None))))
        plugin = Plugin.objects.get()
        assert plugin.source == fetchers[0] == fetchers[1]
        assert (str(plugin.active_version), plugin.repository) == (("ab" * 32)[:12], None)

    def test_an_archive_with_another_digest_is_refused(self, admin_user, fake_dns, fake_network):
        fake_dns.add("files.example.com", PUBLIC)
        fake_network.respond(body=b"other bytes")
        source = {"source": "archive", "url": "https://files.example.com/p.zip", "sha256": "ab" * 32}
        state = review(admin_user, store_marketplace(entry(source=source)))
        assert refused(state) == "The archive’s SHA-256 doesn’t match the one you gave."
        assert_nothing_stored()

    def test_an_on_demand_one_loads_in_a_run_that_switches_it_on(self, admin_user, member_user, listed):
        marketplace = listed()
        confirm(admin_user, review(admin_user, marketplace), status=LoadStatus.ON_DEMAND)

        def loaded(overrides: dict[str, str]) -> list[str]:
            spec = SimpleNamespace(acting_user_id=member_user.pk, plugin_overrides=overrides)
            plugins = async_to_sync(_run_plugins)(spec)
            return [skill["name"] for skill in PluginSkills(plugins).listed_with([])]

        assert loaded({}) == []
        assert loaded({"formatter": "on"}) == ["formatter:tidy"]

    def test_one_named_otherwise_in_its_plugin_json_keeps_both_names(self, admin_user, admin_client, listed, served):
        served.commit({f"plugins/formatter/{path}": text for path, text in plugin_json(name="tidier").items()})
        marketplace = listed()
        confirm(admin_user, review(admin_user, marketplace))
        plugin = Plugin.objects.get()
        assert (plugin.name, plugin.marketplace_entry) == ("tidier", "formatter")
        page = soup(admin_client.get(reverse("plugins:marketplace", args=[marketplace.pk])))
        [link] = page.select('[data-entry="formatter"] .marketplace-entry__installed')
        assert link["href"] == reverse("plugins:detail", args=[plugin.pk])

    @pytest.mark.parametrize("from_marketplace", [False, True])
    def test_a_taken_name_is_refused(self, admin_user, listed, from_marketplace):
        marketplace = listed()
        reviewed = review(admin_user, marketplace)
        if from_marketplace:
            install_listed(admin_user, store_marketplace(document={"name": "other"}), "formatter")
        else:
            install_for_everyone(admin_user, plugin_json(name="formatter"))
        assert refused(confirm(admin_user, reviewed)) == TAKEN
        assert refused(review(admin_user, marketplace)) == TAKEN
        assert Plugin.objects.count() == 1


class TestSinceTheReview:
    @pytest.fixture
    def marketplace(self, listed):
        return listed()

    @pytest.fixture
    def reviewed(self, admin_user, marketplace):
        return review(admin_user, marketplace)

    def test_a_newer_commit_with_the_same_entry_installs_the_reviewed_one(
        self, admin_user, marketplace, reviewed, served
    ):
        commit = served.commit({"plugins/formatter/skills/later/SKILL.md": skill()})
        relist(marketplace, entry(), commit=commit)
        assert confirm(admin_user, reviewed)["status"] == FetchStatus.INSTALLED
        assert Plugin.objects.get().active_version.commit == reviewed["commit"] != commit

    @pytest.mark.parametrize(
        "changed",
        [
            entry(description="Another text"),
            entry(hooks={"Stop": []}),
            entry(source="./plugins/other"),
            entry(source={"source": "url", "url": "https://git.example.com/other.git"}),
        ],
    )
    def test_an_entry_that_changed_expires_it(self, admin_user, marketplace, reviewed, changed):
        relist(marketplace, changed)
        assert refused(confirm(admin_user, reviewed)) == EXPIRED
        assert_nothing_stored()

    def test_an_entry_that_now_gives_a_sha_does_not(self, admin_user, listed, git_server):
        repository = git_server.repository("owner/tool")
        first = repository.commit({"skills/a/SKILL.md": skill()})
        source = {"source": "url", "url": git_server.url("owner/tool")}
        marketplace = listed(entry(source=source))
        reviewed = review(admin_user, marketplace)
        second = repository.commit({"skills/b/SKILL.md": skill()})
        relist(marketplace, entry(source=source | {"sha": second}))
        assert confirm(admin_user, reviewed)["status"] == FetchStatus.INSTALLED
        assert Plugin.objects.get().active_version.commit == first

    def test_other_files_at_the_commit_expire_it(self, admin_user, reviewed, monkeypatch):
        fetch = PluginFetcher.fetch

        def another(self):
            found = fetch(self)
            return FetchedPlugin(found.commit, {**found.files, "x": PluginFile(b"x")}, found.folder_name)

        monkeypatch.setattr(PluginFetcher, "fetch", another)
        assert refused(confirm(admin_user, reviewed)) == EXPIRED
        assert_nothing_stored()

    def test_a_commit_the_repository_lost_expires_it(self, admin_user, reviewed, served):
        served.replace_history({"README.md": "x"})
        assert refused(confirm(admin_user, reviewed)) == EXPIRED

    def test_an_entry_that_is_gone_or_unusable_says_so_first(self, admin_user, marketplace, reviewed, git_server):
        git_server.requests.clear()
        relist(marketplace, entry("other"))
        assert refused(confirm(admin_user, reviewed)) == "team-marketplace no longer lists formatter."
        relist(marketplace, entry(source={"source": "npm", "package": "x"}))
        assert refused(confirm(admin_user, reviewed)) == "It’s an npm package, which DAIV doesn’t install."
        marketplace.delete()
        assert refused(confirm(admin_user, reviewed)) == "The marketplace team-marketplace was removed."
        assert git_server.requests == []
        assert_nothing_stored()

    @pytest.mark.parametrize(
        ("changed", "text"),
        [
            (entry(description="Another"), EXPIRED),
            (entry(source="./plugins/other"), EXPIRED),
            (entry("other"), "team-marketplace no longer lists formatter."),
            (None, "The marketplace team-marketplace was removed."),
        ],
    )
    def test_the_entry_is_read_again_under_the_lock(self, admin_user, marketplace, reviewed, changed, text):
        def change() -> None:
            relist(marketplace, changed) if changed else marketplace.delete()

        assert refused(self._before_the_lock(admin_user, reviewed, change)) == text
        assert_nothing_stored()

    def test_the_marketplace_stays_locked_until_the_plugin_is_stored(self, admin_user, reviewed, monkeypatch):
        steps = []
        compile_select, compile_insert = SQLCompiler.as_sql, SQLInsertCompiler.as_sql

        def note_lock(compiler, *args, **kwargs):
            if compiler.query.select_for_update and compiler.query.model is Marketplace:
                steps.append("lock")
            return compile_select(compiler, *args, **kwargs)

        def note_insert(compiler, *args, **kwargs):
            if compiler.query.model is Plugin:
                steps.append("insert")
            return compile_insert(compiler, *args, **kwargs)

        monkeypatch.setattr(SQLCompiler, "as_sql", note_lock)
        monkeypatch.setattr(SQLInsertCompiler, "as_sql", note_insert)
        assert confirm(admin_user, reviewed)["status"] == FetchStatus.INSTALLED
        assert steps == ["lock", "insert"]

    def test_who_is_demoted_before_the_store_installs_nothing_not_even_for_themselves(self, admin_user, reviewed):
        def demote() -> None:
            type(admin_user).objects.filter(pk=admin_user.pk).update(role=Role.MEMBER)

        assert refused(self._before_the_lock(admin_user, reviewed, demote)) == NOT_ADMIN
        assert_nothing_stored()

    @staticmethod
    def _before_the_lock(admin_user, reviewed: dict, act) -> dict:
        with before_the_lock(act):
            return confirm(admin_user, reviewed)


class TestPlatform:
    SLUG = "team/private"

    @pytest.mark.parametrize("is_relative", [True, False])
    def test_a_private_repository_is_fetched_with_a_token_nobody_sees(
        self, admin_user, admin_client, git_platform, caplog, monkeypatch, is_relative
    ):
        commands = []
        monkeypatch.setattr("plugins.sources.subprocess.Popen", recorded_popen(commands))
        commit = git_platform.private_repository(self.SLUG).commit({"x/skills/a/SKILL.md": skill()})
        url = GitSource.parse(git_platform.url(self.SLUG), platform=InstallerAccess(None).addresses).url
        if is_relative:
            marketplace = store_marketplace(entry(source="./x"), url=url, commit=commit)
        else:
            marketplace = store_marketplace(entry(source={"source": "git-subdir", "url": url, "path": "x"}))

        with caplog.at_level(logging.DEBUG):
            reviewed = review(admin_user, marketplace)
            state = confirm(admin_user, reviewed)

        plugin = Plugin.objects.get()
        assert set(git_platform.mints) == {(self.SLUG, True)}
        assert (plugin.repository.id, plugin.repository.path) == ("700", self.SLUG)
        page = admin_client.get(reverse("plugins:detail", args=[plugin.pk])).content.decode()
        files = PluginArchive.load(plugin.active_version.archive_digest).files("")
        assert commands
        assert files
        kept = f"{caplog.text}{commands}{reviewed}{state}{page}{files}{plugin.active_version.manifest_data}"
        assert TOKEN not in kept

    def test_a_folder_installs_from_a_marketplace_whose_repository_was_renamed(self, admin_user, git_platform):
        files = marketplace_json(entry()) | {"plugins/formatter/skills/a/SKILL.md": skill()}
        git_platform.private_repository(self.SLUG).commit(files)
        url = GitSource.parse(git_platform.url(self.SLUG), platform=InstallerAccess(None).addresses).url
        MarketplaceService(admin_user).start_add(GitSource(url))
        git_platform.private_repository("team/renamed").commit(files)
        git_platform._ids["team/renamed"] = git_platform._ids[self.SLUG]
        git_platform.renamed[self.SLUG] = "team/renamed"
        refresh_plugins_cron_task.enqueue()

        state = confirm(admin_user, review(admin_user, Marketplace.objects.get()))

        assert state["status"] == FetchStatus.INSTALLED
        assert Plugin.objects.get().repository.path == "team/renamed"

    def test_a_private_repository_that_fails_to_fetch_does_not_tell_the_token(
        self, admin_user, git_platform, git_server, caplog
    ):
        git_platform.private_repository(self.SLUG).commit({"skills/a/SKILL.md": skill()})
        git_server.tokens[self.SLUG] = "another"
        url = GitSource.parse(git_platform.url(self.SLUG), platform=InstallerAccess(None).addresses).url
        marketplace = store_marketplace(entry(source={"source": "url", "url": url}))

        with caplog.at_level(logging.DEBUG):
            state = review(admin_user, marketplace)

        assert git_platform.mints == [(self.SLUG, True)]
        assert refused(state)
        assert self.SLUG in caplog.text
        assert TOKEN not in f"{caplog.text}{state}{refused(state)}"


class TestNoUpdates:
    def test_the_cron_leaves_it_as_installed(self, admin_user, listed, served, git_server):
        source = {"source": "url", "url": git_server.url("owner/tool")}
        tool = git_server.repository("owner/tool")
        tool.commit({"skills/a/SKILL.md": skill()})
        marketplace = listed(entry("tool", source=source))
        confirm(admin_user, review(admin_user, marketplace, "tool"))
        plugin = Plugin.objects.get()
        tool.commit({"skills/b/SKILL.md": skill()})
        served.commit(marketplace_json(entry("tool", source=source)))

        for _ in ("listed", "its marketplace removed"):
            git_server.requests.clear()
            refresh_plugins_cron_task.enqueue()
            assert not any("owner/tool" in path for path, _headers in git_server.requests)
            Marketplace.objects.all().delete()
        assert Plugin.objects.get().active_version_id == plugin.active_version_id


def test_a_folder_is_not_the_repository_of_the_same_path():
    url = "https://git.example.com/a/b"
    marketplace = store_marketplace(entry(source={"source": "git-subdir", "url": f"{url}.git", "path": "c"}))
    listed = ListedPlugin.read(EntryOrigin(marketplace.pk, marketplace.name, "formatter"))
    assert listed.is_at(GitSource(f"{url}.git", COMMIT, "c"))
    assert not listed.is_at(GitSource(f"{url}/c.git"))


def test_reads_the_entry_as_the_marketplace_lists_it_now():
    marketplace = store_marketplace(entry(description="Before"))
    first = ListedPlugin.read(EntryOrigin(marketplace.pk, marketplace.name, "formatter"))
    relist(marketplace, entry(description="After"))
    assert ListedPlugin.read(first.origin).entry.description == "After"
