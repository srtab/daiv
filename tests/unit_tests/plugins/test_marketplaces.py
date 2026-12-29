from __future__ import annotations

import logging
import os
from datetime import timedelta
from unittest.mock import Mock

from django.core.cache import cache
from django.db.models.sql.compiler import SQLCompiler, SQLUpdateCompiler
from django.urls import reverse
from django.utils import timezone

import pytest
from django_tasks_db.models import DBTaskResult
from notifications.models import Notification
from notifications.needs_you import NeedsYou
from plugins.marketplaces import MarketplaceRefreshRequest, MarketplaceService
from plugins.models import Marketplace, Plugin, RefreshState
from plugins.platform import InstallerAccess
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.services import Fetch, FetchStatus, PluginService
from plugins.sources import FetchedMarketplace, GitSource, MarketplaceFetcher
from plugins.tasks import add_marketplace_task, refresh_plugins_cron_task
from plugins.updates import RefreshRequest

from accounts.models import Role
from codebase.models import RepositoryCatalog
from tests.unit_tests.plugins.fake_platform import TOKEN
from tests.unit_tests.plugins.helpers import (
    before_the_lock,
    entry,
    install,
    install_listed,
    marketplace_json,
    recorded_popen,
    refusal,
    store_marketplace,
)

pytestmark = pytest.mark.django_db

SLUG = "team/marketplace"
NOT_FOUND = "Not found. Check the URL, or ask for access to the repository."


@pytest.fixture
def marketplace_repository(git_server):
    repository = git_server.repository("owner/marketplace")
    repository.commit(marketplace_json(entry()) | {"plugins/formatter/README.md": "x"})
    return repository


@pytest.fixture
def source(git_server, marketplace_repository):
    return GitSource.parse(git_server.url("owner/marketplace"))


@pytest.fixture
def during_fetch(monkeypatch):
    """Runs an action once the repository is fetched, before anything is stored."""

    def on_fetch(action) -> None:
        fetch = MarketplaceFetcher.fetch

        def fetched(self):
            result = fetch(self)
            action()
            return result

        monkeypatch.setattr(MarketplaceFetcher, "fetch", fetched)

    return on_fetch


def add(user, source: GitSource) -> dict:
    return MarketplaceService(user).start_add(source).read()


def refused(state: dict) -> str:
    assert state["status"] == FetchStatus.REFUSED
    return str(Reason.from_dict(state["reason"]))


def refresh() -> None:
    refresh_plugins_cron_task.enqueue()


def names(marketplace: Marketplace) -> list[str]:
    marketplace.refresh_from_db()
    return [listed["name"] for listed in marketplace.document["plugins"]]


class TestAdd:
    def test_stores_the_listing_with_its_origin(self, admin_user, source, marketplace_repository, work_root):
        state = add(admin_user, source)

        marketplace = Marketplace.objects.get()
        assert (state["status"], state["marketplace_id"]) == (FetchStatus.ADDED, marketplace.pk)
        assert (marketplace.name, marketplace.url, marketplace.ref) == ("team-marketplace", source.url, "")
        assert (marketplace.plugin_count, names(marketplace)) == (1, ["formatter"])
        assert (marketplace.repository, marketplace.label) == (None, "Up to date")
        assert list(work_root.iterdir()) == []

    @pytest.mark.parametrize("ref", ["old", "v1", "commit"])
    def test_reads_it_at_the_ref(self, admin_user, git_server, marketplace_repository, ref):
        commit = marketplace_repository.commit(marketplace_json(entry("old")), branch="old")
        marketplace_repository.tag("v1")
        marketplace_repository.commit(marketplace_json(entry("new")))

        add(admin_user, GitSource.parse(git_server.url("owner/marketplace"), commit if ref == "commit" else ref))

        marketplace = Marketplace.objects.get()
        assert (names(marketplace), marketplace.commit) == (["old"], commit)
        assert marketplace.label == ("Pinned" if ref == "commit" else "Up to date")

    @pytest.mark.parametrize(
        ("files", "text"),
        [
            (
                {"README.md": "x"},
                "It has no .claude-plugin/marketplace.json, so it isn’t a marketplace. If it’s a single plugin, use "
                "Install plugin.",
            ),
            ({".claude-plugin/marketplace.json": "{"}, "Its marketplace.json isn’t valid: it isn’t valid JSON."),
            (marketplace_json(owner=None), "Its marketplace.json isn’t valid: “owner” is missing."),
            (
                marketplace_json(name="claude-plugins-official"),
                "Claude Code reserves the name claude-plugins-official, so this repository can’t use it.",
            ),
        ],
    )
    def test_refuses_what_is_not_a_marketplace(self, admin_user, git_server, files, text):
        git_server.repository("owner/other").commit(files)
        assert refused(add(admin_user, GitSource.parse(git_server.url("owner/other")))) == text
        assert not Marketplace.objects.exists()

    def test_anthropics_repository_may_use_its_name(self, admin_user, monkeypatch):
        [content] = marketplace_json(name="claude-plugins-official").values()
        fetched = FetchedMarketplace("a" * 40, content.encode())
        monkeypatch.setattr(MarketplaceFetcher, "fetch", lambda self: fetched)
        source = GitSource.parse("https://github.com/anthropics/claude-plugins-official.git")
        assert add(admin_user, source)["status"] == FetchStatus.ADDED

    def test_a_missing_repository_is_not_found(self, admin_user, git_server):
        assert refused(add(admin_user, GitSource.parse(git_server.url("owner/missing")))) == NOT_FOUND

    def test_refuses_a_name_already_added(self, admin_user, source):
        store_marketplace()
        assert refused(add(admin_user, source)) == (
            "A marketplace named team-marketplace is already added, from gitlab.example.com/team/marketplace."
        )
        assert Marketplace.objects.count() == 1

    def test_the_name_is_checked_after_a_concurrent_add_ended(self, admin_user, source):
        with before_the_lock(store_marketplace):
            assert "already added" in refused(add(admin_user, source))

    def test_at_the_limit_nothing_is_fetched(self, admin_user, source, git_server, limits):
        limits(MAX_MARKETPLACES=1)
        store_marketplace(document={"name": "other"})
        reason = refusal(MarketplaceService(admin_user).start_add, source)
        assert str(reason) == "The instance has 1 marketplace, the most allowed. Remove it first."
        assert git_server.requests == []

    def test_the_limit_may_be_reached_while_it_fetches(self, admin_user, source, limits, during_fetch):
        limits(MAX_MARKETPLACES=1)
        during_fetch(lambda: store_marketplace(document={"name": "other"}))
        assert "the most allowed" in refused(add(admin_user, source))
        assert Marketplace.objects.count() == 1

    def test_someone_demoted_meanwhile_adds_nothing(self, admin_user, source, during_fetch):
        during_fetch(lambda: type(admin_user).objects.filter(pk=admin_user.pk).update(role=Role.MEMBER))
        assert refused(add(admin_user, source)) == "Only admins can add marketplaces."
        assert not Marketplace.objects.exists()

    def test_someone_deactivated_meanwhile_adds_nothing(self, admin_user, source, during_fetch):
        during_fetch(lambda: type(admin_user).objects.filter(pk=admin_user.pk).update(is_active=False))
        assert refused(add(admin_user, source)) == "Your account is inactive."
        assert not Marketplace.objects.exists()

    def test_a_cancel_adds_nothing(self, admin_user, source, during_fetch):
        during_fetch(lambda: Fetch(admin_user.pk, cache.get(f"plugins:fetching:{admin_user.pk}")).cancel())
        assert add(admin_user, source)["reason"]["code"] == Code.CANCELLED
        assert not Marketplace.objects.exists()

    def test_an_add_that_broke_asks_to_add_again(self, admin_user, source, monkeypatch):
        monkeypatch.setattr("plugins.marketplaces.Listing.read", Mock(side_effect=RuntimeError))
        assert refused(add(admin_user, source)) == "DAIV couldn’t finish the fetch. Add the marketplace again."

    def test_one_fetch_at_a_time_across_plugins_and_marketplaces(self, admin_user, source, database_task_backend):
        PluginService(admin_user).start_review(source)
        assert refusal(MarketplaceService(admin_user).start_add, source).code == Code.FETCH_RUNNING

    def test_an_expired_add_does_nothing(self, admin_user, git_server):
        add_marketplace_task.enqueue(user_id=admin_user.pk, fetch_id="gone")
        assert git_server.requests == []


class TestLimits:
    @pytest.mark.parametrize("filtered", [True, False])
    def test_refuses_too_many_files(self, admin_user, git_server, source, marketplace_repository, limits, filtered):
        marketplace_repository.set_filter(allowed=filtered)
        limits(MARKETPLACE_MAX_FILES=1)
        assert refused(add(admin_user, source)) == (
            "It’s larger than 100.0\xa0MB or 1 files, the most a marketplace may hold."
        )

    def test_ends_the_fetch_once_too_much_arrives(
        self, admin_user, source, marketplace_repository, limits, monkeypatch
    ):
        marketplace_repository.commit({"big.bin": os.urandom(3_000_000)})
        marketplace_repository.set_filter(allowed=False)
        limits(MARKETPLACE_MAX_BYTES=1_000_000)
        monkeypatch.setattr(MarketplaceFetcher, "OVERHEAD_BYTES", 100_000)
        assert refused(add(admin_user, source)) == (
            "It’s larger than 976.6\xa0KB or 10,000 files, the most a marketplace may hold."
        )

    def test_the_trees_and_the_document_share_the_limit(self, admin_user, source, marketplace_repository, limits):
        names = {f"{os.urandom(60).hex()}": "x" for _ in range(6000)}
        [document] = marketplace_json(entry(description=os.urandom(400_000).hex())).values()
        marketplace_repository.commit(names | {".claude-plugin/marketplace.json": document})
        fetcher = MarketplaceFetcher(source)
        fetcher.OVERHEAD_BYTES = 0
        limits(MARKETPLACE_MAX_BYTES=700_000)
        with pytest.raises(PluginRefusedError) as raised:
            fetcher.fetch()
        assert raised.value.reason.code == Code.MARKETPLACE_TOO_LARGE

    def test_is_not_charged_for_files_it_does_not_fetch(self, admin_user, source, marketplace_repository, limits):
        marketplace_repository.commit({"big.bin": os.urandom(3_000_000)})
        limits(MARKETPLACE_MAX_BYTES=1_000_000, MAX_BYTES=1, MAX_FILES=1)
        assert add(admin_user, source)["status"] == FetchStatus.ADDED

    def test_ends_a_stalled_fetch(self, admin_user, source, git_server, limits):
        git_server.stall = True
        limits(FETCH_TIMEOUT_SECONDS=1)
        assert "The fetch took longer than 1 second." in refused(add(admin_user, source))

    def test_refuses_a_document_the_page_could_not_read(self, admin_user, source, monkeypatch):
        monkeypatch.setattr(MarketplaceFetcher, "MAX_DOCUMENT_BYTES", 10)
        assert refused(add(admin_user, source)) == "Its marketplace.json isn’t valid: it’s larger than 10\xa0bytes."

    def test_a_submodule_and_a_link_elsewhere_are_fine(self, admin_user, source, marketplace_repository):
        commit = marketplace_repository.commit({}, links={"outside": "../../etc/passwd"})
        marketplace_repository.commit_entries(f"160000 {commit}\tvendor/tool")
        assert add(admin_user, source)["status"] == FetchStatus.ADDED

    def test_a_document_that_is_a_link_is_missing(self, admin_user, git_server):
        [content] = marketplace_json().values()
        git_server.repository("owner/linked").commit(
            {"real.json": content}, links={".claude-plugin/marketplace.json": "../real.json"}
        )
        reason = add(admin_user, GitSource.parse(git_server.url("owner/linked")))["reason"]
        assert reason["code"] == Code.NO_MARKETPLACE


class TestPlatform:
    @pytest.fixture
    def private(self, git_platform):
        repository = git_platform.private_repository(SLUG)
        repository.commit(marketplace_json(entry()))
        return repository

    @pytest.fixture
    def platform_source(self, git_platform):
        return GitSource.parse(git_platform.url(SLUG), platform=InstallerAccess(None).addresses)

    @pytest.fixture
    def added(self, admin_user, private, platform_source):
        assert add(admin_user, platform_source)["status"] == FetchStatus.ADDED
        return Marketplace.objects.get()

    def test_a_catalogued_repository_is_fetched_with_its_token(self, git_platform, added):
        assert git_platform.mints == [(SLUG, True)]
        assert (added.repository_platform, added.repository_id, added.repository_path) == (
            git_platform.platform.value,
            "700",
            SLUG,
        )

    def test_one_outside_the_catalogue_is_fetched_without(self, admin_user, git_platform, git_server, platform_source):
        git_platform.private_repository(SLUG, catalogued=False).commit(marketplace_json())
        assert refused(add(admin_user, platform_source)) == NOT_FOUND

        git_server.tokens.clear()
        assert add(admin_user, platform_source)["status"] == FetchStatus.ADDED
        assert git_platform.mints == []
        assert {headers.get("Authorization") for _, headers in git_server.requests} == {None}

    @pytest.mark.parametrize("is_refused", [False, True])
    def test_the_token_stays_out_of_what_daiv_keeps_and_shows(
        self, admin_client, git_platform, git_server, private, added, caplog, monkeypatch, is_refused
    ):
        commands = []
        monkeypatch.setattr("plugins.sources.subprocess.Popen", recorded_popen(commands))
        private.commit(marketplace_json(entry("new")))
        if is_refused:
            git_server.tokens[SLUG] = "another"

        with caplog.at_level(logging.DEBUG):
            refresh()

        added.refresh_from_db()
        assert (added.refresh_state == RefreshState.FAILED) == is_refused
        page = admin_client.get(reverse("plugins:marketplace", args=[added.pk])).content.decode()
        assert commands
        assert TOKEN not in f"{caplog.text}{page}{added.refresh_reason}{added.document}{commands}"

    def test_a_renamed_one_keeps_updating(self, git_platform, private, added):
        git_platform.renamed[SLUG] = "team/renamed"
        git_platform._ids["team/renamed"] = 700
        git_platform.catalog("team/renamed")
        served = git_platform.server.repository("team/renamed")
        served.commit(marketplace_json(entry("new")))

        refresh()

        assert (names(added), added.refresh_state) == (["new"], "")
        assert added.repository_path == "team/renamed"

    def test_another_repository_at_its_path_stops_it_until_it_is_back(self, git_platform, private, added, caplog):
        private.commit(marketplace_json(entry("new")))
        git_platform._ids[SLUG] = 999

        for _ in range(2):
            refresh()

        assert (names(added), added.refresh_state) == (["formatter"], RefreshState.REPOSITORY_CHANGED)
        assert added.label == "Not updating"
        assert [record.levelno for record in caplog.records if "stopped being followed" in record.message] == [
            logging.ERROR
        ]

        git_platform._ids[SLUG] = 700
        refresh()

        assert (names(added), added.label) == (["new"], "Up to date")

    def test_lost_access_stops_it_until_it_returns(self, git_platform, private, added):
        private.commit(marketplace_json(entry("new")))
        RepositoryCatalog.objects.all().delete()

        refresh()

        assert (names(added), added.refresh_state) == (["formatter"], RefreshState.ACCESS_LOST)
        assert added.label == "Not updating"

        git_platform.catalog(SLUG)
        refresh()

        assert (names(added), added.refresh_state) == (["new"], "")


class TestRemove:
    def test_the_marketplace_is_locked_before_its_plugins_are_detached(self, admin_user, monkeypatch):
        marketplace = store_marketplace(entry())
        plugin = install_listed(admin_user, marketplace, "formatter")
        steps = []
        compile_select, compile_update = SQLCompiler.as_sql, SQLUpdateCompiler.as_sql

        def note_lock(compiler, *args, **kwargs):
            if compiler.query.select_for_update:
                steps.append(("lock", compiler.query.model))
            return compile_select(compiler, *args, **kwargs)

        def note_update(compiler, *args, **kwargs):
            steps.append(("update", compiler.query.model))
            return compile_update(compiler, *args, **kwargs)

        monkeypatch.setattr(SQLCompiler, "as_sql", note_lock)
        monkeypatch.setattr(SQLUpdateCompiler, "as_sql", note_update)
        MarketplaceService.remove(marketplace)

        assert steps == [("lock", Marketplace), ("update", Plugin)]
        plugin.refresh_from_db()
        assert plugin.marketplace is None

    def test_one_already_gone_stays_gone(self):
        marketplace = store_marketplace(entry())
        Marketplace.objects.all().delete()
        MarketplaceService.remove(marketplace)
        assert not Marketplace.objects.exists()


class TestRefresh:
    @pytest.fixture
    def added(self, admin_user, source):
        add(admin_user, source)
        marketplace = Marketplace.objects.get()
        Marketplace.objects.update(refreshed_at=timezone.now() - timedelta(days=1))
        return marketplace

    def test_a_new_commit_replaces_the_listing(self, added, marketplace_repository):
        commit = marketplace_repository.commit(marketplace_json(entry("a"), entry("b")))
        refresh()
        assert names(added) == ["a", "b"]
        assert (added.commit, added.plugin_count) == (commit, 2)

    def test_one_added_at_a_commit_keeps_its_own(self, added, marketplace_repository, git_server):
        Marketplace.objects.update(ref=added.commit)
        marketplace_repository.commit(marketplace_json(entry("new")))
        git_server.requests.clear()

        refresh()

        assert (names(added), added.label) == (["formatter"], "Pinned")
        assert git_server.requests == []

    def test_one_added_at_a_commit_is_tried_again_after_a_failure(self, added):
        Marketplace.objects.update(ref=added.commit, refresh_state=RefreshState.FAILED)
        refresh()
        added.refresh_from_db()
        assert added.label == "Pinned"

    @pytest.mark.parametrize(
        ("files", "failure"),
        [
            ({".claude-plugin/marketplace.json": "{"}, "its marketplace.json isn’t valid, it isn’t valid JSON"),
            (marketplace_json(name="other"), "it now calls itself other"),
            (marketplace_json(name="claude-plugins-official"), "it now calls itself claude-plugins-official"),
        ],
    )
    def test_a_failure_keeps_the_listing_until_a_repair(self, added, marketplace_repository, caplog, files, failure):
        commit, source_url = added.commit, added.url
        marketplace_repository.commit(files)

        refresh()

        added.refresh_from_db()
        assert (names(added), added.commit) == (["formatter"], commit)
        assert (added.label, added.tone, added.refresh_failure) == ("Refresh failed", "failed", failure)
        assert timezone.now() - added.refreshed_at > timedelta(hours=23)
        [record] = [record for record in caplog.records if "Could not refresh the marketplace" in record.message]
        assert record.levelno == logging.ERROR
        assert record.message.endswith(f": {added.refresh_reason['code']}")
        assert source_url.removeprefix("https://") not in record.message

        marketplace_repository.commit(marketplace_json(entry("repaired")))
        refresh()

        assert names(added) == ["repaired"]
        assert (added.label, added.refresh_reason) == ("Up to date", None)
        assert timezone.now() - added.refreshed_at < timedelta(hours=1)

    def test_an_unchanged_commit_clears_a_failure(self, added):
        Marketplace.objects.update(refresh_state=RefreshState.FAILED, refresh_reason={"code": "not_found"})
        refresh()
        added.refresh_from_db()
        assert (added.refresh_state, added.refresh_reason) == ("", None)

    def test_a_failure_that_daiv_caused_reads_so(self, added, marketplace_repository, monkeypatch):
        marketplace_repository.commit(marketplace_json(entry("new")))
        monkeypatch.setattr("plugins.marketplaces.Listing.read", Mock(side_effect=RuntimeError))
        refresh()
        added.refresh_from_db()
        assert added.refresh_failure == "DAIV couldn’t finish the check"

    def test_one_removed_meanwhile_stays_removed(self, added, marketplace_repository, during_fetch):
        marketplace_repository.commit(marketplace_json(entry("new")))
        during_fetch(lambda: Marketplace.objects.all().delete())
        refresh()
        assert not Marketplace.objects.exists()

    def test_a_failure_notifies_nobody(self, added, admin_user, marketplace_repository):
        marketplace_repository.commit({".claude-plugin/marketplace.json": "{"})
        refresh()
        assert NeedsYou(admin_user).items() == []
        assert not Notification.objects.exists()


@pytest.mark.usefixtures("database_task_backend")
def test_refreshing_one_again_goes_ahead_of_long_runs_too(admin_user):
    marketplace = store_marketplace()
    MarketplaceRefreshRequest(marketplace).start(admin_user)
    Marketplace.objects.update(checked_at=timezone.now())
    marketplace.refresh_from_db()
    MarketplaceRefreshRequest(marketplace).start(admin_user)
    assert list(DBTaskResult.objects.values_list("queue_name", flat=True)) == ["interactive", "interactive"]


def test_a_person_holds_one_interactive_worker_across_plugins_and_marketplaces(admin_user, database_task_backend):
    plugin, marketplace = install(admin_user), store_marketplace()
    RefreshRequest(plugin).start(admin_user)
    MarketplaceRefreshRequest(marketplace).start(admin_user)
    MarketplaceRefreshRequest(marketplace).start(admin_user)
    queues = DBTaskResult.objects.order_by("enqueued_at").values_list("queue_name", flat=True)
    assert list(queues) == ["interactive", "default"]
