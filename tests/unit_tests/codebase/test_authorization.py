from datetime import datetime, timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.utils import timezone

import pytest
from allauth.socialaccount.models import SocialAccount

from codebase.authorization import (
    RepositoryAccessDenied,
    RepositoryFacets,
    RepositoryMatches,
    RepositoryStanding,
    assert_can_run,
    assert_catalogued,
    can_run,
    can_view,
    catalogued_repo_id,
    get_access_level,
    is_catalogued,
    lazy_repo_ids,
    platform_account_can_view,
    platform_account_can_write,
    repository_standings,
    runnable_repo_ids,
    runnable_repository_facets,
    runnable_repository_matches,
    search_runnable_repositories,
    search_viewable_repositories,
    viewable_repo_ids,
    viewable_repo_ids_subquery,
)
from codebase.base import GitPlatform, RepoAccessLevel
from codebase.models import RepositoryAccess, RepositoryAccessSyncState, RepositoryCatalog, ServiceAccountRepository


@pytest.fixture
def fresh_sync(db):
    """A live scheduler: a sync started and succeeded recently (suppresses the backstop enqueue)."""
    now = timezone.now()
    return RepositoryAccessSyncState.objects.create(
        pk=RepositoryAccessSyncState.SINGLETON_PK,
        last_started_at=now,
        last_success_at=now,
        status=RepositoryAccessSyncState.Status.OK,
    )


@pytest.fixture
def linked_member(member_user):
    SocialAccount.objects.create(user=member_user, provider="gitlab", uid="101")
    return member_user


def _grant(uid: str, repo_id: str, level: RepoAccessLevel, synced_at: datetime | None = None):
    RepositoryAccess.objects.create(
        provider="gitlab",
        uid=uid,
        username="u",
        repo_id=repo_id,
        access_level=level,
        synced_at=synced_at or timezone.now(),
    )


def _catalog(
    slug: str,
    *,
    name: str | None = None,
    topics: list[str] | None = None,
    languages: dict[str, float] | None = None,
    synced_at: datetime | None = None,
    provider: str = "gitlab",
):
    return RepositoryCatalog.objects.create(
        provider=provider,
        slug=slug,
        name=name if name is not None else slug.split("/")[-1],
        default_branch="main",
        html_url=f"https://example/{slug}",
        topics=topics or [],
        languages=languages or {},
        synced_at=synced_at or timezone.now(),
    )


@pytest.fixture(autouse=True)
def _no_backstop_enqueue():
    # Clear the once-a-minute backstop-probe cache marker so each test evaluates the probe
    # deterministically rather than inheriting a marker set by a prior test.
    cache.delete("repo-access:backstop-probe")
    with patch("codebase.authorization._enqueue_sync") as m:
        yield m


class TestGetAccessLevel:
    def test_admin_bypasses_everything(self, admin_user, db):
        assert get_access_level(admin_user, "any/repo") == RepoAccessLevel.WRITE

    def test_member_without_social_account_denied(self, member_user, fresh_sync):
        assert get_access_level(member_user, "a/b") is None

    def test_wrong_provider_social_account_denied(self, member_user, fresh_sync):
        # A user linked to a different platform than the configured CLIENT resolves to uid=None.
        SocialAccount.objects.create(user=member_user, provider="github", uid="101")
        _grant("101", "a/b", RepoAccessLevel.WRITE)
        assert get_access_level(member_user, "a/b") is None

    def test_member_with_read_row(self, linked_member, fresh_sync):
        _grant("101", "a/b", RepoAccessLevel.READ)
        assert get_access_level(linked_member, "a/b") == RepoAccessLevel.READ
        assert can_view(linked_member, "a/b") is True
        assert can_view(linked_member, "other/repo") is False

    def test_no_rows_denies_and_enqueues_backstop(self, linked_member, db, _no_backstop_enqueue):
        # Cold start: no synced rows and no sync ever started -> deny and trigger a backstop sync.
        assert get_access_level(linked_member, "a/b") is None
        _no_backstop_enqueue.assert_called()

    def test_stale_row_beyond_hard_ttl_denies(self, linked_member, fresh_sync):
        _grant("101", "a/b", RepoAccessLevel.WRITE, synced_at=timezone.now() - timedelta(hours=25))
        assert get_access_level(linked_member, "a/b") is None

    def test_fresh_row_serves_regardless_of_global_state(self, linked_member, db):
        # Freshness is per-row: a row synced within the TTL grants access even with no sync-state row.
        _grant("101", "a/b", RepoAccessLevel.WRITE, synced_at=timezone.now() - timedelta(hours=2))
        assert get_access_level(linked_member, "a/b") == RepoAccessLevel.WRITE

    def test_per_repo_freshness_is_independent(self, linked_member, fresh_sync):
        # A stale repo is denied while a sibling fresh repo is still granted (fix for the
        # single-failing-repo global-outage regression).
        _grant("101", "fresh/repo", RepoAccessLevel.WRITE)
        _grant("101", "stale/repo", RepoAccessLevel.WRITE, synced_at=timezone.now() - timedelta(hours=30))
        assert get_access_level(linked_member, "fresh/repo") == RepoAccessLevel.WRITE
        assert get_access_level(linked_member, "stale/repo") is None

    def test_stale_started_at_enqueues_backstop(self, linked_member, db, _no_backstop_enqueue):
        # A dead scheduler (no run started within the backstop window) triggers an enqueue.
        RepositoryAccessSyncState.objects.create(
            pk=RepositoryAccessSyncState.SINGLETON_PK,
            last_started_at=timezone.now() - timedelta(hours=2),
            last_success_at=timezone.now() - timedelta(hours=2),
            status=RepositoryAccessSyncState.Status.OK,
        )
        _grant("101", "a/b", RepoAccessLevel.WRITE, synced_at=timezone.now() - timedelta(hours=2))
        assert get_access_level(linked_member, "a/b") == RepoAccessLevel.WRITE
        _no_backstop_enqueue.assert_called()

    def test_live_scheduler_does_not_enqueue(self, linked_member, fresh_sync, _no_backstop_enqueue):
        get_access_level(linked_member, "a/b")
        _no_backstop_enqueue.assert_not_called()

    def test_backstop_keys_on_started_not_success(self, linked_member, db, _no_backstop_enqueue):
        # The discriminating case: a live scheduler with a persistently-failing repo has a fresh
        # last_started_at but a stale last_success_at. The backstop must NOT fire (it keys on
        # last_started_at); a regression back to keying on last_success_at would flood the queue.
        RepositoryAccessSyncState.objects.create(
            pk=RepositoryAccessSyncState.SINGLETON_PK,
            last_started_at=timezone.now(),
            last_success_at=timezone.now() - timedelta(hours=5),
            status=RepositoryAccessSyncState.Status.FAILED,
        )
        get_access_level(linked_member, "a/b")
        _no_backstop_enqueue.assert_not_called()

    def test_unknown_access_tier_denies_instead_of_raising(self, linked_member, fresh_sync):
        # A row carrying a tier this enum doesn't know (bad migration / a future platform level)
        # must fail closed with a log, not raise ValueError and 500 the caller.
        RepositoryAccess.objects.create(
            provider="gitlab", uid="101", username="u", repo_id="a/b", access_level="owner", synced_at=timezone.now()
        )
        assert get_access_level(linked_member, "a/b") is None
        assert can_run(linked_member, "a/b") is False


class TestAssertCanRun:
    def test_write_rows_pass(self, linked_member, fresh_sync):
        _grant("101", "a/b", RepoAccessLevel.WRITE)
        assert_can_run(linked_member, ["a/b"])  # no raise

    def test_read_only_repo_denied_with_ids(self, linked_member, fresh_sync):
        _grant("101", "a/b", RepoAccessLevel.WRITE)
        _grant("101", "c/d", RepoAccessLevel.READ)
        with pytest.raises(RepositoryAccessDenied) as exc:
            assert_can_run(linked_member, ["a/b", "c/d", "e/f"])
        assert exc.value.repo_ids == ["c/d", "e/f"]

    def test_admin_passes_without_rows(self, admin_user, db):
        assert_can_run(admin_user, ["any/repo"])

    def test_admin_denied_a_repo_missing_from_the_catalog(self, admin_user):
        _catalog("a/b")
        with pytest.raises(RepositoryAccessDenied) as exc:
            assert_can_run(admin_user, ["a/b", "/a/b", "x/y"])
        assert exc.value.repo_ids == ["/a/b", "x/y"]

    def test_no_rows_denies(self, linked_member, db, _no_backstop_enqueue):
        with pytest.raises(RepositoryAccessDenied) as exc:
            assert_can_run(linked_member, ["a/b"])
        assert exc.value.repo_ids == ["a/b"]

    def test_no_social_account_denies(self, member_user, fresh_sync):
        # A user with a DAIV account but no linked platform identity resolves to uid=None and
        # must get zero WRITE access — even if a stray row exists under some uid.
        _grant("101", "a/b", RepoAccessLevel.WRITE)
        with pytest.raises(RepositoryAccessDenied) as exc:
            assert_can_run(member_user, ["a/b"])
        assert exc.value.repo_ids == ["a/b"]

    def test_stale_row_beyond_hard_ttl_denies(self, linked_member, fresh_sync):
        _grant("101", "a/b", RepoAccessLevel.WRITE, synced_at=timezone.now() - timedelta(hours=25))
        with pytest.raises(RepositoryAccessDenied) as exc:
            assert_can_run(linked_member, ["a/b"])
        assert exc.value.repo_ids == ["a/b"]

    def test_fresh_repo_passes_while_stale_sibling_is_denied(self, linked_member, fresh_sync):
        # Per-repo freshness independence: a stale repo must not cause collateral denial of a
        # fresh sibling passed in the same call — only the stale one lands in repo_ids.
        _grant("101", "fresh/repo", RepoAccessLevel.WRITE)
        _grant("101", "stale/repo", RepoAccessLevel.WRITE, synced_at=timezone.now() - timedelta(hours=30))
        with pytest.raises(RepositoryAccessDenied) as exc:
            assert_can_run(linked_member, ["fresh/repo", "stale/repo"])
        assert exc.value.repo_ids == ["stale/repo"]


class TestViewableFilters:
    def test_viewable_repo_ids_subset(self, linked_member, fresh_sync):
        _grant("101", "a/b", RepoAccessLevel.READ)
        assert viewable_repo_ids(linked_member, ["a/b", "x/y"]) == {"a/b"}

    def test_stale_rows_excluded(self, linked_member, fresh_sync):
        _grant("101", "a/b", RepoAccessLevel.READ)
        _grant("101", "c/d", RepoAccessLevel.READ, synced_at=timezone.now() - timedelta(hours=25))
        assert viewable_repo_ids(linked_member, ["a/b", "c/d"]) == {"a/b"}

    def test_no_rows_returns_empty(self, linked_member, db, _no_backstop_enqueue):
        assert viewable_repo_ids(linked_member, ["a/b"]) == set()

    def test_no_social_account_returns_empty(self, member_user, fresh_sync):
        # No linked platform identity (uid=None) -> empty viewable set, regardless of any rows.
        _grant("101", "a/b", RepoAccessLevel.READ)
        assert viewable_repo_ids(member_user, ["a/b"]) == set()


class TestRunnableRepoIds:
    def test_only_fresh_write_rows(self, linked_member, fresh_sync):
        _grant("101", "w/rite", RepoAccessLevel.WRITE)
        _grant("101", "r/ead", RepoAccessLevel.READ)
        _grant("101", "s/tale", RepoAccessLevel.WRITE, synced_at=timezone.now() - timedelta(hours=30))
        assert runnable_repo_ids(linked_member, ["w/rite", "r/ead", "s/tale", "x/y"]) == {"w/rite"}

    def test_admin_runs_on_every_repo_before_the_first_catalog_sync(self, admin_user):
        RepositoryCatalog.objects.create(provider="github", slug="o/r", synced_at=timezone.now())
        assert runnable_repo_ids(admin_user, ["a/b", "c/d"]) == {"a/b", "c/d"}

    def test_admin_runs_only_on_catalogued_repos(self, admin_user):
        _catalog("a/b")
        assert runnable_repo_ids(admin_user, ["a/b", "x/y"]) == {"a/b"}

    def test_admin_keeps_running_on_repos_a_dead_sync_left_stale(self, admin_user):
        _catalog("a/b", synced_at=timezone.now() - timedelta(hours=30))
        assert runnable_repo_ids(admin_user, ["a/b"]) == {"a/b"}

    def test_can_run_agrees_with_the_catalog_for_admins(self, admin_user):
        _catalog("a/b")
        assert (can_run(admin_user, "a/b"), can_run(admin_user, "x/y")) == (True, False)

    def test_no_social_account_returns_empty(self, member_user, fresh_sync):
        _grant("101", "a/b", RepoAccessLevel.WRITE)
        assert runnable_repo_ids(member_user, ["a/b"]) == set()


class TestSearchViewableRepositories:
    def test_member_sees_only_accessible_repos(self, linked_member, fresh_sync):
        _catalog("a/one")
        _catalog("a/two")
        _grant("101", "a/one", RepoAccessLevel.READ)

        result = search_viewable_repositories(linked_member, limit=10)

        assert [r.slug for r in result] == ["a/one"]

    def test_admin_sees_all_fresh_catalog(self, admin_user, fresh_sync):
        _catalog("a/one")
        _catalog("b/two")

        result = search_viewable_repositories(admin_user, limit=10)

        assert {r.slug for r in result} == {"a/one", "b/two"}

    def test_excludes_stale_catalog_rows(self, admin_user, fresh_sync):
        _catalog("a/one")
        _catalog("b/stale", synced_at=timezone.now() - timedelta(hours=48))

        result = search_viewable_repositories(admin_user, limit=10)

        assert {r.slug for r in result} == {"a/one"}

    def test_search_matches_slug_or_name(self, admin_user, fresh_sync):
        _catalog("team/alpha", name="Alpha service")
        _catalog("team/beta", name="Beta service")

        result = search_viewable_repositories(admin_user, search="alph", limit=10)

        assert [r.slug for r in result] == ["team/alpha"]

    def test_topics_are_and_matched(self, admin_user, fresh_sync):
        _catalog("a/one", topics=["python", "api"])
        _catalog("a/two", topics=["python"])

        result = search_viewable_repositories(admin_user, topics=["python", "api"], limit=10)

        assert [r.slug for r in result] == ["a/one"]

    def test_topics_are_case_insensitive(self, admin_user, fresh_sync):
        _catalog("a/one", topics=["Django"])
        _catalog("a/two", topics=["flask"])

        result = search_viewable_repositories(admin_user, topics=["django"], limit=10)

        assert [r.slug for r in result] == ["a/one"]

    def test_unlinked_member_sees_nothing(self, member_user, fresh_sync):
        _catalog("a/one")
        _grant("999", "a/one", RepoAccessLevel.READ)

        assert search_viewable_repositories(member_user, limit=10) == []

    def test_language_filter_uses_threshold(self, admin_user, fresh_sync):
        _catalog("a/at", languages={"Python": 10.0})
        _catalog("a/below", languages={"Python": 9.9})

        result = search_viewable_repositories(admin_user, language="Python", limit=10)

        assert [r.slug for r in result] == ["a/at"]

    def test_language_filter_is_case_insensitive(self, admin_user, fresh_sync):
        _catalog("a/one", languages={"Python": 80.0})

        result = search_viewable_repositories(admin_user, language="PYTHON", limit=10)

        assert [r.slug for r in result] == ["a/one"]

    def test_limit_caps_results(self, admin_user, fresh_sync):
        for i in range(5):
            _catalog(f"a/r{i}")

        assert len(search_viewable_repositories(admin_user, limit=3)) == 3

    def test_topics_filter_respects_limit_in_slug_order(self, admin_user, fresh_sync):
        # More topic matches than the limit: the cap applies *after* the Python topic filter, and
        # the slug-first matches win (guards against re-ordering the slice before the filter).
        for i in range(5):
            _catalog(f"a/r{i}", topics=["python"])
        _catalog("a/other", topics=["rust"])  # non-match must not consume a slot

        result = search_viewable_repositories(admin_user, topics=["python"], limit=3)

        assert [r.slug for r in result] == ["a/r0", "a/r1", "a/r2"]

    def test_after_slug_resumes_strictly_after_that_slug(self, admin_user, fresh_sync):
        for i in range(5):
            _catalog(f"a/r{i}")

        result = search_viewable_repositories(admin_user, limit=2, after_slug="a/r1")

        assert [r.slug for r in result] == ["a/r2", "a/r3"]

    def test_after_slug_skips_non_matching_rows_while_filling_the_topics_window(self, admin_user, fresh_sync):
        # Interleaved matches: the stream must skip the rust rows *after* the cursor without
        # letting them consume window slots or anchor the next page.
        for i in range(5):
            _catalog(f"a/r{i}", topics=["python"] if i % 2 == 0 else ["rust"])

        result = search_viewable_repositories(admin_user, topics=["python"], limit=2, after_slug="a/r0")

        assert [r.slug for r in result] == ["a/r2", "a/r4"]

    def test_member_paging_keeps_the_keyset_within_granted_repos(self, linked_member, fresh_sync):
        for i in range(5):
            _catalog(f"a/r{i}")
        for i in (0, 2, 4):
            _grant("101", f"a/r{i}", RepoAccessLevel.READ)

        # The cursor names a repo the member cannot see; it must still only advance the window.
        first = search_viewable_repositories(linked_member, limit=2)
        second = search_viewable_repositories(linked_member, limit=2, after_slug="a/r1")

        assert [r.slug for r in first] == ["a/r0", "a/r2"]
        assert [r.slug for r in second] == ["a/r2", "a/r4"]

    def test_after_slug_combines_with_a_name_match(self, admin_user, fresh_sync):
        # The search can match on ``name`` while the cursor is a ``slug`` — ordering is by slug,
        # so the two must not disagree.
        _catalog("a/r0", name="alpha")
        _catalog("a/r1", name="beta")
        _catalog("a/r2", name="beta-two")

        result = search_viewable_repositories(admin_user, search="beta", limit=10, after_slug="a/r1")

        assert [r.slug for r in result] == ["a/r2"]

    @pytest.mark.parametrize(
        ("topics", "expected"),
        [(None, [f"a/r{i}" for i in range(7)]), (["python"], ["a/r0", "a/r2", "a/r4", "a/r6"])],
        ids=["no-filter", "topics-branch"],
    )
    def test_paging_by_after_slug_covers_every_match_once(self, admin_user, fresh_sync, topics, expected):
        for i in range(7):
            _catalog(f"a/r{i}", topics=["python"] if i % 2 == 0 else ["rust"])

        seen: list[str] = []
        after = None
        for _ in range(10):
            page = search_viewable_repositories(admin_user, topics=topics, limit=2, after_slug=after)
            if not page:
                break
            seen.extend(r.slug for r in page)
            after = page[-1].slug

        assert seen == expected


class TestViewableRepoIdsSubquery:
    def test_returns_fresh_read_and_write_repos(self, linked_member, fresh_sync):

        _grant("101", "a/read", RepoAccessLevel.READ)
        _grant("101", "a/write", RepoAccessLevel.WRITE)
        assert set(viewable_repo_ids_subquery(linked_member)) == {"a/read", "a/write"}

    def test_excludes_stale_rows(self, linked_member, fresh_sync):

        _grant("101", "a/fresh", RepoAccessLevel.READ)
        _grant("101", "a/stale", RepoAccessLevel.READ, synced_at=timezone.now() - timedelta(hours=25))
        assert set(viewable_repo_ids_subquery(linked_member)) == {"a/fresh"}

    def test_unlinked_member_returns_empty(self, member_user, fresh_sync):

        assert list(viewable_repo_ids_subquery(member_user)) == []


class TestCanRun:
    def test_write_row_can_run(self, linked_member, fresh_sync):

        _grant("101", "a/b", RepoAccessLevel.WRITE)
        assert can_run(linked_member, "a/b") is True

    def test_read_row_cannot_run(self, linked_member, fresh_sync):

        _grant("101", "a/b", RepoAccessLevel.READ)
        assert can_run(linked_member, "a/b") is False

    def test_no_row_cannot_run(self, linked_member, fresh_sync):

        assert can_run(linked_member, "a/b") is False

    def test_admin_can_run(self, admin_user, db):

        assert can_run(admin_user, "any/repo") is True


@pytest.mark.django_db
class TestAssertCatalogued:
    def test_catalogued_repos_pass_with_no_access_rows(self):
        _catalog("a/b")

        assert_catalogued(["a/b"])

    def test_a_repo_missing_from_the_catalog_is_denied(self):
        _catalog("a/b")

        with pytest.raises(RepositoryAccessDenied) as denied:
            assert_catalogued(["a/b", "x/y"])

        assert denied.value.repo_ids == ["x/y"]

    def test_no_repo_passes_before_the_first_catalog_sync(self):
        with pytest.raises(RepositoryAccessDenied) as denied:
            assert_catalogued(["x/y"])

        assert denied.value.repo_ids == ["x/y"]

    def test_a_refusal_with_no_sync_ever_started_enqueues_a_backstop_sync(self, _no_backstop_enqueue):
        with pytest.raises(RepositoryAccessDenied):
            assert_catalogued(["x/y"])

        _no_backstop_enqueue.assert_called()


class TestSearchRunnableRepositories:
    def test_member_sees_only_write_repos(self, linked_member, fresh_sync):
        _catalog("a/one")
        _catalog("a/two")
        _grant("101", "a/one", RepoAccessLevel.READ)
        _grant("101", "a/two", RepoAccessLevel.WRITE)

        result = search_runnable_repositories(linked_member, limit=10)

        assert [r.slug for r in result] == ["a/two"]

    def test_admin_sees_whole_fresh_catalog(self, admin_user, fresh_sync):
        _catalog("a/one")
        _catalog("b/two")
        _catalog("c/stale", synced_at=timezone.now() - timedelta(hours=48))

        result = search_runnable_repositories(admin_user, limit=10)

        assert [r.slug for r in result] == ["a/one", "b/two"]

    def test_filters_and_paginates_like_viewable(self, admin_user, fresh_sync):
        _catalog("team/api-a", topics=["api"], languages={"Python": 90.0})
        _catalog("team/api-b", topics=["api"], languages={"Python": 60.0})
        _catalog("team/api-go", topics=["api"], languages={"Go": 99.0})
        _catalog("team/etl", topics=["etl"], languages={"Python": 99.0})

        result = search_runnable_repositories(
            admin_user, search="api", topics=["api"], language="python", limit=10, after_slug="team/api-a"
        )

        assert [r.slug for r in result] == ["team/api-b"]


class TestRunnableRepositoryFacets:
    def test_counts_respect_the_other_filter(self, admin_user, fresh_sync):
        _catalog("a/one", topics=["api"], languages={"Python": 80.0})
        _catalog("a/two", topics=["etl"], languages={"Python": 70.0})
        _catalog("a/three", topics=["api"], languages={"Go": 90.0})

        assert runnable_repository_facets(admin_user, topics=["api"]).languages == [("Go", 1), ("Python", 1)]
        assert runnable_repository_facets(admin_user, language="Python").topics == [("api", 1), ("etl", 1)]

    def test_languages_below_threshold_are_not_listed(self, admin_user, fresh_sync):
        _catalog("a/one", languages={"TypeScript": 95.0, "Python": 5.0})

        assert runnable_repository_facets(admin_user).languages == [("TypeScript", 1)]

    def test_ordered_by_count_then_name(self, admin_user, fresh_sync):
        _catalog("a/one", topics=["web", "api"])
        _catalog("a/two", topics=["web", "zeta"])

        assert runnable_repository_facets(admin_user).topics == [("web", 2), ("api", 1), ("zeta", 1)]

    def test_topic_spellings_merge_under_the_most_common(self, admin_user, fresh_sync):
        _catalog("a/one", topics=["Django"])
        _catalog("a/two", topics=["django"])
        _catalog("a/three", topics=["django", "DJANGO"])

        assert runnable_repository_facets(admin_user).topics == [("django", 3)]

    def test_counts_without_building_catalog_rows(self, admin_user, fresh_sync):
        _catalog("a/one", topics=["api"], languages={"Python": 80.0})

        with patch.object(RepositoryCatalog, "from_db", side_effect=AssertionError("row instantiated")):
            facets = runnable_repository_facets(admin_user, topics=["api"], language="Python")

        assert (facets.languages, facets.topics) == ([("Python", 1)], [("api", 1)])

    def test_excludes_read_only_repos_for_members(self, linked_member, fresh_sync):
        _catalog("a/read", topics=["api"])
        _catalog("a/write", topics=["etl"])
        _grant("101", "a/read", RepoAccessLevel.READ)
        _grant("101", "a/write", RepoAccessLevel.WRITE)

        assert runnable_repository_facets(linked_member) == RepositoryFacets(languages=[], topics=[("etl", 1)])


class TestRunnableRepositoryMatches:
    def test_total_candidates_and_matching_selected(self, admin_user, fresh_sync):
        for i in range(1, 6):
            _catalog(f"p/{i}", languages={"Python": 90.0})
        _catalog("x/other", languages={"Go": 90.0})

        result = runnable_repository_matches(
            admin_user, language="Python", selected=["p/2", "x/other"], candidate_limit=2
        )

        assert result.total == 5
        assert result.candidates == [("p/1", "main"), ("p/2", "main"), ("p/3", "main"), ("p/4", "main")]
        assert result.matching_selected == ["p/2"]

    def test_applies_text_search(self, admin_user, fresh_sync):
        _catalog("team/billing", languages={"Python": 90.0})
        _catalog("team/etl", languages={"Python": 90.0})

        result = runnable_repository_matches(admin_user, search="bill", language="Python", candidate_limit=20)

        assert result.total == 1
        assert result.candidates == [("team/billing", "main")]

    def test_topic_matches_any_spelling(self, admin_user, fresh_sync):
        _catalog("a/one", topics=["Django"])
        _catalog("a/two", topics=["django"])

        result = runnable_repository_matches(admin_user, topics=["django"], candidate_limit=20)

        assert result.total == 2

    def test_filtered_matches_without_building_catalog_rows(self, admin_user, fresh_sync):
        _catalog("a/one", languages={"Python": 80.0})

        with patch.object(RepositoryCatalog, "from_db", side_effect=AssertionError("row instantiated")):
            result = runnable_repository_matches(admin_user, language="Python", candidate_limit=20)

        assert (result.total, result.candidates) == (1, [("a/one", "main")])

    def test_unlinked_member_gets_nothing(self, member_user, fresh_sync):
        _catalog("a/one", languages={"Python": 90.0})

        assert runnable_repository_matches(member_user, language="Python", candidate_limit=20) == RepositoryMatches(
            total=0, candidates=[], matching_selected=[]
        )

    def test_excludes_read_only_repos_for_members(self, linked_member, fresh_sync):
        _catalog("a/read", languages={"Python": 90.0})
        _catalog("a/write", languages={"Python": 90.0})
        _grant("101", "a/read", RepoAccessLevel.READ)
        _grant("101", "a/write", RepoAccessLevel.WRITE)

        result = runnable_repository_matches(
            linked_member, language="Python", selected=["a/read", "a/write"], candidate_limit=20
        )

        assert result.total == 1
        assert result.matching_selected == ["a/write"]

    def test_search_only_matches_run_in_sql(self, admin_user, fresh_sync):
        _catalog("team/billing")
        _catalog("team/etl")

        with patch("codebase.authorization._row_matches", side_effect=AssertionError("rows iterated in Python")):
            result = runnable_repository_matches(admin_user, search="team", selected=["team/etl"], candidate_limit=1)

        assert result.total == 2
        assert result.candidates == [("team/billing", "main"), ("team/etl", "main")]
        assert result.matching_selected == ["team/etl"]


class TestPlatformAccountAccess:
    def test_a_fresh_row_lets_the_account_read(self, fresh_sync):
        _grant("555", "a/b", RepoAccessLevel.READ)

        assert platform_account_can_view("555", "a/b") is True
        assert platform_account_can_write("555", "a/b") is False

    def test_a_write_row_lets_the_account_write(self, fresh_sync):
        _grant("555", "a/b", RepoAccessLevel.WRITE)

        assert platform_account_can_write("555", "a/b") is True

    def test_no_row_a_stale_row_or_another_providers_row_denies(self, fresh_sync):
        _grant("555", "stale/repo", RepoAccessLevel.WRITE, synced_at=timezone.now() - timedelta(hours=30))
        RepositoryAccess.objects.create(
            provider="github",
            uid="555",
            username="u",
            repo_id="gh/repo",
            access_level="write",
            synced_at=timezone.now(),
        )

        for repo_id in ("missing/repo", "stale/repo", "gh/repo"):
            assert platform_account_can_view("555", repo_id) is False
            assert platform_account_can_write("555", repo_id) is False


class TestIsCatalogued:
    def test_only_a_catalogued_repository(self, db):
        _catalog("a/b")

        assert is_catalogued("a/b") is True
        assert is_catalogued("c/d") is False

    def test_an_empty_catalog_holds_nothing(self, db):
        assert is_catalogued("a/b") is False


def _other(provider: str) -> str:
    return GitPlatform.GITHUB.value if provider == GitPlatform.GITLAB.value else GitPlatform.GITLAB.value


def _list(account, provider: str, *slugs: str) -> None:
    for slug in slugs:
        ServiceAccountRepository.objects.create(service_account=account, provider=provider, repo_id=slug)


_STALE = timedelta(hours=25)


class TestServiceAccountReach:
    def test_it_reaches_a_listed_repository_a_fresh_catalog_row_holds_at_write(
        self, service_account, fresh_sync, platform
    ):
        _catalog("acme/web-shop", provider=platform)
        _list(service_account, platform, "acme/web-shop")

        assert get_access_level(service_account, "acme/web-shop") == RepoAccessLevel.WRITE
        assert can_view(service_account, "acme/web-shop")
        assert can_run(service_account, "acme/web-shop")
        assert_can_run(service_account, ["acme/web-shop"])
        assert runnable_repo_ids(service_account, ["acme/web-shop"]) == {"acme/web-shop"}
        assert viewable_repo_ids(service_account, ["acme/web-shop"]) == {"acme/web-shop"}
        assert set(viewable_repo_ids_subquery(service_account)) == {"acme/web-shop"}

    @pytest.mark.parametrize("case", ["unlisted", "listed_stale", "empty_catalog", "other_provider_row", "removed"])
    def test_it_reaches_nothing_outside_its_list_and_the_fresh_catalog(
        self, service_account, fresh_sync, platform, case
    ):
        if case != "empty_catalog":
            stale = timezone.now() - _STALE if case == "listed_stale" else None
            _catalog("acme/web-shop", provider=platform, synced_at=stale)
        if case in ("listed_stale", "empty_catalog", "removed"):
            _list(service_account, platform, "acme/web-shop")
        if case == "other_provider_row":
            _catalog("acme/web-shop", provider=_other(platform))
            _list(service_account, _other(platform), "acme/web-shop")
        if case == "removed":
            ServiceAccountRepository.objects.remove(service_account, "acme/web-shop")

        assert get_access_level(service_account, "acme/web-shop") is None
        assert not can_view(service_account, "acme/web-shop")
        assert not can_run(service_account, "acme/web-shop")
        with pytest.raises(RepositoryAccessDenied) as denied:
            assert_can_run(service_account, ["acme/web-shop"])
        assert denied.value.repo_ids == ["acme/web-shop"]
        assert runnable_repo_ids(service_account, ["acme/web-shop"]) == set()
        assert viewable_repo_ids(service_account, ["acme/web-shop"]) == set()
        assert list(viewable_repo_ids_subquery(service_account)) == []
        assert search_runnable_repositories(service_account, limit=10) == []
        assert search_viewable_repositories(service_account, limit=10) == []

    def test_it_reaches_a_listed_repository_again_once_its_catalog_row_is_fresh(
        self, service_account, fresh_sync, platform
    ):
        row = _catalog("acme/infra", provider=platform, synced_at=timezone.now() - _STALE)
        _list(service_account, platform, "acme/infra")
        assert not can_run(service_account, "acme/infra")

        row.synced_at = timezone.now()
        row.save(update_fields=["synced_at"])

        assert can_run(service_account, "acme/infra")

    def test_a_platform_link_or_access_row_never_widens_its_reach(self, service_account, fresh_sync):
        SocialAccount.objects.create(user=service_account, provider="gitlab", uid="777")
        _grant("777", "acme/secret", RepoAccessLevel.WRITE)
        _catalog("acme/secret")

        assert get_access_level(service_account, "acme/secret") is None
        assert runnable_repo_ids(service_account, ["acme/secret"]) == set()

    def test_the_admin_allowance_before_the_first_catalog_sync_does_not_apply(
        self, service_account, admin_user, fresh_sync
    ):
        _list(service_account, "gitlab", "acme/web-shop")

        assert runnable_repo_ids(admin_user, ["acme/web-shop"]) == {"acme/web-shop"}
        assert runnable_repo_ids(service_account, ["acme/web-shop"]) == set()

    def test_listings_hold_only_its_reach(self, service_account, fresh_sync, platform):
        _catalog("acme/web-shop", provider=platform, topics=["shop"], languages={"Python": 90.0})
        _catalog("acme/infra", provider=platform, topics=["ops"], languages={"Go": 90.0})
        _catalog("acme/stale", provider=platform, synced_at=timezone.now() - _STALE)
        _list(service_account, platform, "acme/web-shop", "acme/stale")

        assert [r.slug for r in search_runnable_repositories(service_account, limit=10)] == ["acme/web-shop"]
        assert [r.slug for r in search_viewable_repositories(service_account, limit=10)] == ["acme/web-shop"]
        facets = runnable_repository_facets(service_account)
        assert (facets.languages, facets.topics) == ([("Python", 1)], [("shop", 1)])
        matches = runnable_repository_matches(service_account, candidate_limit=10)
        assert (matches.total, matches.candidates) == (1, [("acme/web-shop", "main")])

    def test_the_subquery_reads_no_row_while_it_is_built(self, service_account, fresh_sync, django_assert_num_queries):
        _catalog("acme/web-shop")
        _list(service_account, "gitlab", "acme/web-shop")
        cache.set("repo-access:backstop-probe", True, 60)

        with django_assert_num_queries(0):
            subquery = viewable_repo_ids_subquery(service_account)

        assert list(subquery) == ["acme/web-shop"]

    def test_a_refusal_with_no_sync_ever_started_enqueues_a_backstop_sync(self, service_account, _no_backstop_enqueue):
        assert not can_run(service_account, "acme/web-shop")

        _no_backstop_enqueue.assert_called()


class TestSearchRunnableRepositoriesExclude:
    def test_excluded_slugs_leave_the_page_before_it_is_cut(self, admin_user, fresh_sync):
        for slug in ("a/one", "a/two", "a/three", "a/four"):
            _catalog(slug)

        result = search_runnable_repositories(admin_user, limit=2, exclude=["a/four", "a/one"])

        assert [r.slug for r in result] == ["a/three", "a/two"]


class TestRepositoryStandings:
    def _person(self, django_user_model, username: str, provider: str | None, level: RepoAccessLevel | None = None):
        person = django_user_model.objects.create_user(username=username, email=f"{username}@test.com")
        if provider is not None:
            SocialAccount.objects.create(user=person, provider=provider, uid=f"uid-{username}")
        if level is not None:
            RepositoryAccess.objects.create(
                provider=provider,
                uid=f"uid-{username}",
                username=username,
                repo_id="acme/web-shop",
                access_level=level,
                synced_at=timezone.now(),
            )
        return person

    def test_each_user_stands_on_their_access_on_the_connected_platform(
        self, django_user_model, admin_user, service_account, fresh_sync, platform, django_assert_max_num_queries
    ):
        carla = self._person(django_user_model, "carla", platform, RepoAccessLevel.WRITE)
        bruno = self._person(django_user_model, "bruno", platform, RepoAccessLevel.READ)
        brenda = self._person(django_user_model, "brenda", platform)
        bernardo = self._person(django_user_model, "bernardo", None)
        elsewhere = self._person(django_user_model, "elsewhere", _other(platform))
        _catalog("acme/web-shop", provider=platform)
        _list(service_account, platform, "acme/web-shop")
        users = [carla, bruno, brenda, bernardo, elsewhere, admin_user, service_account]
        cache.set("repo-access:backstop-probe", True, 60)

        with django_assert_max_num_queries(3):
            standings = repository_standings(users, "acme/web-shop")

        assert standings == {
            carla.pk: RepositoryStanding.WRITE,
            bruno.pk: RepositoryStanding.READ,
            brenda.pk: RepositoryStanding.UNREADABLE,
            bernardo.pk: RepositoryStanding.UNLINKED,
            elsewhere.pk: RepositoryStanding.UNLINKED,
            admin_user.pk: RepositoryStanding.WRITE,
            service_account.pk: RepositoryStanding.WRITE,
        }

    def test_a_stale_row_or_an_unknown_level_cant_read(self, django_user_model, fresh_sync):
        stale = self._person(django_user_model, "stale", "gitlab")
        _grant("uid-stale", "acme/web-shop", RepoAccessLevel.WRITE, synced_at=timezone.now() - _STALE)
        odd = self._person(django_user_model, "odd", "gitlab")
        _grant("uid-odd", "acme/web-shop", "owner")

        standings = repository_standings([stale, odd], "acme/web-shop")

        assert standings == {stale.pk: RepositoryStanding.UNREADABLE, odd.pk: RepositoryStanding.UNREADABLE}


def _grant_on(provider: str, uid: str, repo_id: str, level: RepoAccessLevel, synced_at: datetime | None = None):
    RepositoryAccess.objects.create(
        provider=provider,
        uid=uid,
        username="u",
        repo_id=repo_id,
        access_level=level,
        synced_at=synced_at or timezone.now(),
    )


class TestLazyRepoIdSubqueries:
    def test_a_person_writes_and_reads_their_fresh_rows_on_the_connected_platform(
        self, member_user, fresh_sync, platform
    ):
        SocialAccount.objects.create(user=member_user, provider=platform, uid="101")
        _grant_on(platform, "101", "a/write", RepoAccessLevel.WRITE)
        _grant_on(platform, "101", "a/read", RepoAccessLevel.READ)
        _grant_on(platform, "101", "a/stale", RepoAccessLevel.WRITE, synced_at=timezone.now() - _STALE)
        _grant_on(_other(platform), "101", "a/other", RepoAccessLevel.WRITE)

        assert set(lazy_repo_ids(member_user, min_level=RepoAccessLevel.WRITE)) == {"a/write"}
        assert set(lazy_repo_ids(member_user, min_level=RepoAccessLevel.READ)) == {"a/write", "a/read"}

    def test_they_follow_the_platform_link_access_checks_pick(self, member_user, fresh_sync):
        SocialAccount.objects.create(user=member_user, provider="gitlab", uid="101")
        SocialAccount.objects.create(user=member_user, provider="gitlab", uid="202")
        _grant("101", "a/first", RepoAccessLevel.WRITE)
        _grant("202", "a/second", RepoAccessLevel.WRITE)

        assert set(lazy_repo_ids(member_user, min_level=RepoAccessLevel.WRITE)) == {"a/first"}
        assert set(lazy_repo_ids(member_user, min_level=RepoAccessLevel.READ)) == {"a/first"}
        assert (can_run(member_user, "a/first"), can_run(member_user, "a/second")) == (True, False)

    def test_an_unlinked_person_has_none(self, member_user, fresh_sync):
        _grant("101", "a/write", RepoAccessLevel.WRITE)

        assert list(lazy_repo_ids(member_user, min_level=RepoAccessLevel.WRITE)) == []
        assert list(lazy_repo_ids(member_user, min_level=RepoAccessLevel.READ)) == []

    def test_a_service_account_s_are_its_reach(self, service_account, fresh_sync, platform):
        _catalog("acme/web-shop", provider=platform)
        _catalog("acme/infra", provider=platform)
        _list(service_account, platform, "acme/web-shop")

        assert set(lazy_repo_ids(service_account, min_level=RepoAccessLevel.WRITE)) == {"acme/web-shop"}
        assert set(lazy_repo_ids(service_account, min_level=RepoAccessLevel.READ)) == {"acme/web-shop"}

    @pytest.mark.parametrize("who", ["person", "service_account"])
    def test_building_them_reads_no_row(
        self, linked_member, service_account, fresh_sync, django_assert_num_queries, who
    ):
        user = linked_member if who == "person" else service_account
        _grant("101", "a/write", RepoAccessLevel.WRITE)
        _catalog("a/write")
        _list(service_account, "gitlab", "a/write")

        with django_assert_num_queries(0):
            writable = lazy_repo_ids(user, min_level=RepoAccessLevel.WRITE)
            readable = lazy_repo_ids(user, min_level=RepoAccessLevel.READ)

        assert (list(writable), list(readable)) == (["a/write"], ["a/write"])


@pytest.mark.django_db
def test_a_catalogued_repository_is_found_in_any_case():
    _catalog("Group/Repo")
    _catalog("group/other", provider="github")
    assert catalogued_repo_id("group/repo") == "Group/Repo"
    assert catalogued_repo_id("group/other") is None
    _catalog("group/repo")
    assert catalogued_repo_id("group/repo") == "group/repo"
