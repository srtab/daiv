from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from asgiref.sync import sync_to_async

from codebase.base import RepoAccessLevel
from codebase.conf import settings
from codebase.models import (
    RepositoryAccess,
    RepositoryAccessSyncState,
    RepositoryCatalog,
    ServiceAccountRepository,
    matched_languages,
    matches_language,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from django.db.models import QuerySet

    from accounts.models import User

logger = logging.getLogger("daiv.codebase")

REPO_ACCESS_DENIED_MESSAGE = "Repository not found or not accessible."

# Enqueue a backstop sync when no sync has *started* within this window — covers a dead
# crontask scheduler well before the per-repo hard TTL starts denying access.
_BACKSTOP_STALENESS = timedelta(hours=1)

# The backstop only needs to detect a scheduler that has been dead for an hour, so probing the
# sync-state row on every authorization check is wildly over-sampled. This cache marker collapses
# the probe to at most once per minute process-wide, keeping it off the hot path.
_BACKSTOP_PROBE_KEY = "repo-access:backstop-probe"
_BACKSTOP_PROBE_INTERVAL = 60


class RepositoryAccessDenied(Exception):  # noqa: N818
    """The user lacks the required access level on one or more repositories."""

    def __init__(self, repo_ids: list[str]):
        self.repo_ids = repo_ids
        super().__init__(REPO_ACCESS_DENIED_MESSAGE)


def _provider() -> str:
    return settings.CLIENT.value


def _identity(user: User) -> str | None:
    """Return the user's verified platform uid, or None when no OAuth link exists."""
    from allauth.socialaccount.models import SocialAccount

    account = SocialAccount.objects.filter(user=user, provider=_provider()).only("uid").first()
    return account.uid if account else None


def _enqueue_sync() -> None:
    from codebase.tasks import sync_repository_access_cron_task

    try:
        sync_repository_access_cron_task.enqueue()
    except Exception:
        logger.exception("Failed to enqueue repository access sync")


def _fresh_rows(uid: str):
    """Fresh (within-hard-TTL) access rows for ``uid`` on the configured provider.

    Centralizes the provider + identity + freshness scoping shared by every authorization
    query so no call site can drift on the security-load-bearing freshness filter.
    """
    return _fresh_rows_of([uid])


def _fresh_rows_of(uids: Iterable[str] | QuerySet):
    """:func:`_fresh_rows` for several uids at once, or for those a subquery picks."""
    return RepositoryAccess.objects.fresh().filter(provider=_provider(), uid__in=uids)  # ty: ignore[missing-attribute]


def _maybe_enqueue_backstop() -> None:
    """Enqueue a backstop sync when the scheduler looks dead.

    Keyed on ``last_started_at`` (scheduler liveness), not ``last_success_at``: a single
    persistently-failing repository never lets ``last_success_at`` advance, and gating on it
    would flood the task queue with an enqueue on every authorization check. A running
    scheduler advances ``last_started_at`` every cycle even when some repos fail, so this
    only fires when no sync has *started* recently. The task's lock dedupes concurrent
    triggers.

    The sync-state row is probed at most once per ``_BACKSTOP_PROBE_INTERVAL`` (cache marker)
    to keep this off the per-request hot path.
    """
    if not cache.add(_BACKSTOP_PROBE_KEY, 1, timeout=_BACKSTOP_PROBE_INTERVAL):
        return
    state = RepositoryAccessSyncState.objects.filter(pk=RepositoryAccessSyncState.SINGLETON_PK).first()
    last_started = state.last_started_at if state else None
    now = timezone.now()
    if last_started is None or now - last_started > _BACKSTOP_STALENESS:
        _enqueue_sync()


def _service_account_reach(user: User):
    """The slugs a service account reaches, at WRITE: those its list names on the connected platform that a fresh
    catalog row holds. A lazy values-queryset, so building it reads no row; the one reader of the list here."""
    listed = ServiceAccountRepository.objects.listed_for(user).values("repo_id")
    return (
        RepositoryCatalog.objects.fresh().filter(provider=_provider(), slug__in=listed).values_list("slug", flat=True)  # ty: ignore[missing-attribute]
    )


def _resolve_reach(user: User):
    """Probe the backstop, then :func:`_service_account_reach`: :func:`_resolve_uid` for a service account."""
    _maybe_enqueue_backstop()
    return _service_account_reach(user)


def _resolve_uid(user: User) -> str | None:
    """Probe the backstop, then resolve ``user`` to their platform uid (``None`` if unlinked).

    Groups the two steps every non-admin authorization entry point shares, so the
    security-load-bearing "keep the sync alive, then map to a platform identity" ordering
    lives in one place and cannot drift between call sites.
    """
    _maybe_enqueue_backstop()
    return _identity(user)


def get_access_level(user: User, repo_id: str) -> RepoAccessLevel | None:
    """Effective access tier of ``user`` on ``repo_id``. Admins always hold WRITE, a service account WRITE within its
    reach.

    Freshness is enforced per repository: a row is trusted only while its own ``synced_at``
    is within the hard TTL, so a repo whose sync keeps failing eventually denies access to
    that repo alone without affecting repos that are still syncing cleanly.
    """
    if user.is_admin:
        return RepoAccessLevel.WRITE
    if user.is_service_account:
        return RepoAccessLevel.WRITE if _resolve_reach(user).filter(slug=repo_id).exists() else None
    uid = _resolve_uid(user)
    if uid is None:
        return None
    row = _fresh_rows(uid).filter(repo_id=repo_id).only("access_level").first()
    if row is None:
        return None
    try:
        return RepoAccessLevel(row.access_level)
    except ValueError:
        # An unknown tier (bad migration, a platform level this enum hasn't learned) must
        # deny rather than 500 the caller — this is a security decision, so fail closed.
        logger.warning("Unknown access_level %r on %s for uid %s; denying", row.access_level, repo_id, uid)
        return None


def can_view(user: User, repo_id: str) -> bool:
    """Whether ``user`` holds at least READ access on ``repo_id``."""
    return get_access_level(user, repo_id) is not None


def assert_can_run(user: User, repo_ids: Iterable[str]) -> None:
    """Require WRITE access on every repo (fresh within the hard TTL).

    Raises:
        RepositoryAccessDenied: carrying the denied repo ids.
    """
    repo_ids = list(repo_ids)
    writable = runnable_repo_ids(user, repo_ids)
    denied = [repo_id for repo_id in repo_ids if repo_id not in writable]
    if denied:
        raise RepositoryAccessDenied(denied)


def runnable_repo_ids(user: User, repo_ids: Iterable[str]) -> set[str]:
    """Subset of ``repo_ids`` on which the user holds WRITE access (fresh within the hard TTL); one query.

    Admins may run on any repository in the catalog, stale rows included so a dead sync doesn't lock them out, and on
    any repository at all while the catalog is still empty. A service account runs only within its reach, which an
    empty or stale catalog leaves empty.
    """
    repo_ids = list(repo_ids)
    if user.is_admin:
        found = _catalogued_repo_ids(repo_ids)
        if found or RepositoryCatalog.objects.filter(provider=_provider()).exists():
            return found
        return set(repo_ids)
    if user.is_service_account:
        return set(_resolve_reach(user).filter(slug__in=repo_ids))
    uid = _resolve_uid(user)
    if uid is None:
        return set()
    return set(
        _fresh_rows(uid)
        .filter(repo_id__in=repo_ids, access_level=RepoAccessLevel.WRITE)
        .values_list("repo_id", flat=True)
    )


def assert_catalogued(repo_ids: Iterable[str]) -> None:
    """Require every repo to be in DAIV's catalog, the repositories DAIV's bot can reach.
    For a caller whose access the platform itself proved, such as a CI identity token's pipeline.

    Raises:
        RepositoryAccessDenied: carrying the uncatalogued repo ids.
    """
    repo_ids = list(repo_ids)
    _maybe_enqueue_backstop()
    found = _catalogued_repo_ids(repo_ids)
    if denied := [repo_id for repo_id in repo_ids if repo_id not in found]:
        raise RepositoryAccessDenied(denied)


def _catalogued_repo_ids(repo_ids: list[str]) -> set[str]:
    return set(RepositoryCatalog.objects.filter(provider=_provider(), slug__in=repo_ids).values_list("slug", flat=True))


def viewable_repo_ids(user: User, repo_ids: Iterable[str]) -> set[str]:
    """Subset of ``repo_ids`` on which the user holds at least READ access (fresh within the hard TTL)."""
    repo_ids = list(repo_ids)
    if user.is_admin:
        return set(repo_ids)
    if user.is_service_account:
        return set(_resolve_reach(user).filter(slug__in=repo_ids))
    uid = _resolve_uid(user)
    if uid is None:
        return set()
    return set(_fresh_rows(uid).filter(repo_id__in=repo_ids).values_list("repo_id", flat=True))


def viewable_repo_ids_subquery(user: User):
    """A lazy ``repo_id`` values-queryset of the repos the user can read (fresh READ+).

    Intended for ``repo_id__in=<subquery>`` filters over large tables (e.g. ``Activity``)
    so the id set is never materialized in Python. Returns an empty values-queryset when
    the user has no linked platform identity.

    Callers MUST handle admins (who are unrestricted) before calling this: an admin with
    no OAuth link would otherwise resolve to an empty set. A service account's is its reach.
    """
    if user.is_service_account:
        return _resolve_reach(user)
    uid = _resolve_uid(user)
    if uid is None:
        return RepositoryAccess.objects.none().values_list("repo_id", flat=True)
    return _fresh_rows(uid).values_list("repo_id", flat=True)


def lazy_repo_ids(user: User, *, min_level: RepoAccessLevel):
    """A lazy ``repo_id`` values-queryset of the repos the user holds at least ``min_level`` on (fresh within the hard
    TTL); a service account's is its reach.

    Unlike :func:`viewable_repo_ids_subquery` it matches the user's platform account inside the subquery, the one
    ``_identity`` picks, and probes no backstop, so building it reads no row and async code may build it. Callers MUST
    handle admins first, as with :func:`viewable_repo_ids_subquery`.
    """
    from allauth.socialaccount.models import SocialAccount

    if user.is_service_account:
        return _service_account_reach(user)
    uid = SocialAccount.objects.filter(user=user, provider=_provider()).order_by("pk").values("uid")[:1]
    rows = _fresh_rows_of(uid)
    if min_level == RepoAccessLevel.WRITE:
        rows = rows.filter(access_level=RepoAccessLevel.WRITE)
    return rows.values_list("repo_id", flat=True)


def platform_account_can_view(uid: str, repo_id: str) -> bool:
    """Whether the platform account ``uid`` holds at least READ access on ``repo_id`` (fresh within the hard TTL), for
    a run started by an account no DAIV user signed in with."""
    _maybe_enqueue_backstop()
    return _fresh_rows(uid).filter(repo_id=repo_id).exists()


def platform_account_can_write(uid: str, repo_id: str) -> bool:
    """Whether the platform account ``uid`` holds WRITE access on ``repo_id`` (fresh within the hard TTL)."""
    _maybe_enqueue_backstop()
    return _fresh_rows(uid).filter(repo_id=repo_id, access_level=RepoAccessLevel.WRITE).exists()


def is_catalogued(repo_id: str) -> bool:
    """Whether ``repo_id`` is in DAIV's catalog."""
    return RepositoryCatalog.objects.filter(provider=_provider(), slug=repo_id).exists()


def catalogued_repo_id(path: str) -> str | None:
    """The repository in DAIV's catalog that ``path`` names, spelled as the platform does: both platforms ignore the
    case of a path, and a person may type another one."""
    found = RepositoryCatalog.objects.filter(provider=_provider(), slug__iexact=path).order_by("slug")
    slugs = list(found.values_list("slug", flat=True))
    return path if path in slugs else next(iter(slugs), None)


def can_run(user: User, repo_id: str) -> bool:
    """Whether ``user`` may run on ``repo_id``: see :func:`runnable_repo_ids`."""
    return repo_id in runnable_repo_ids(user, [repo_id])


def _listable_rows(user: User, *, min_level: RepoAccessLevel):
    """Fresh catalog rows ``user`` holds at least ``min_level`` on; admins get the whole fresh catalog, a service
    account its reach, a member with no linked platform identity none."""
    _maybe_enqueue_backstop()
    rows = RepositoryCatalog.objects.fresh().filter(provider=_provider())  # ty: ignore[missing-attribute]
    if user.is_admin:
        return rows
    if user.is_service_account:
        return rows.filter(slug__in=_service_account_reach(user))
    uid = _identity(user)
    if uid is None:
        return rows.none()
    access = _fresh_rows(uid)
    if min_level == RepoAccessLevel.WRITE:
        access = access.filter(access_level=RepoAccessLevel.WRITE)
    return rows.filter(slug__in=access.values_list("repo_id", flat=True))


def _text_filtered(rows, search: str | None):
    if search:
        rows = rows.filter(Q(slug__icontains=search) | Q(name__icontains=search))
    return rows.order_by("slug")


def _row_matches(
    row_topics: list[str], row_languages: dict[str, float], topics: Iterable[str] | None, language: str | None
) -> bool:
    """Topics are AND-matched and, like the language, compared case-insensitively."""
    if topics:
        have = {topic.casefold() for topic in row_topics}
        if any(topic.casefold() not in have for topic in topics):
            return False
    return not language or matches_language(row_languages, language)


def _search_catalog(
    user: User,
    *,
    min_level: RepoAccessLevel,
    search: str | None,
    topics: list[str] | None,
    language: str | None,
    limit: int,
    after_slug: str | None,
    exclude: Iterable[str] = (),
) -> list[RepositoryCatalog]:
    rows = _listable_rows(user, min_level=min_level)
    if after_slug:
        rows = rows.filter(slug__gt=after_slug)
    if exclude := list(exclude):
        rows = rows.exclude(slug__in=exclude)
    rows = _text_filtered(rows, search)
    if not topics and not language:
        return list(rows[:limit])
    matched: list[RepositoryCatalog] = []
    # Django's default chunk_size is 2000; paging a filtered catalog would re-pay that full fetch
    # per page even though the loop stops at ``limit``.
    for row in rows.iterator(chunk_size=max(limit * 4, 50)):
        if _row_matches(row.topics, row.languages, topics, language):
            matched.append(row)
            if len(matched) >= limit:
                break
    return matched


def search_viewable_repositories(
    user: User,
    *,
    search: str | None = None,
    topics: list[str] | None = None,
    language: str | None = None,
    limit: int,
    after_slug: str | None = None,
) -> list[RepositoryCatalog]:
    """Repositories the user may view (READ+), served from the local ``RepositoryCatalog`` mirror.

    Members are restricted to repos with a fresh ``RepositoryAccess`` row for their platform uid, a service account to
    its reach; admins see the whole fresh catalog. Results are ordered by ``slug`` and capped at ``limit``.
    ``after_slug`` resumes strictly after that slug (keyset pagination); ``slug`` is unique per
    provider, so a page boundary cannot repeat or skip a row the way an ``OFFSET`` can. Rows
    synced in or aged past the freshness TTL between pages are still missed — ``fresh()`` is
    re-evaluated per call, so a walk is not a snapshot.
    ``topics`` (AND-matched) and ``language`` (``LANGUAGE_MATCH_MIN_SHARE`` or more of the code) are
    matched in Python because the SQLite test backend does not support the ``JSONField __contains``
    lookup used on Postgres. The match streams slug-ordered rows and stops once ``limit`` are found,
    so it never materializes more of the catalog than the window needs.
    """
    return _search_catalog(
        user,
        min_level=RepoAccessLevel.READ,
        search=search,
        topics=topics,
        language=language,
        limit=limit,
        after_slug=after_slug,
    )


def search_runnable_repositories(
    user: User,
    *,
    search: str | None = None,
    topics: list[str] | None = None,
    language: str | None = None,
    limit: int,
    after_slug: str | None = None,
    exclude: Iterable[str] = (),
) -> list[RepositoryCatalog]:
    """:func:`search_viewable_repositories` narrowed to repositories the user can run on (WRITE), less the ``exclude``
    slugs, which leave every page before it is cut to ``limit``."""
    return _search_catalog(
        user,
        min_level=RepoAccessLevel.WRITE,
        search=search,
        topics=topics,
        language=language,
        limit=limit,
        after_slug=after_slug,
        exclude=exclude,
    )


@dataclass(frozen=True)
class RepositoryFacets:
    """Languages and topics among the runnable repositories, each with how many repositories it narrows to."""

    languages: list[tuple[str, int]]
    topics: list[tuple[str, int]]


def _ranked(counts: Counter[str]) -> list[tuple[str, int]]:
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def runnable_repository_facets(
    user: User, *, topics: list[str] | None = None, language: str | None = None
) -> RepositoryFacets:
    """Each dimension's counts honour the other dimension's selection, never the typed search; a topic's spellings
    count together under the most common one."""
    rows = _listable_rows(user, min_level=RepoAccessLevel.WRITE)
    languages: Counter[str] = Counter()
    spellings: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for row_topics, row_languages in rows.values_list("topics", "languages").iterator():
        if _row_matches(row_topics, row_languages, topics, None):
            languages.update(matched_languages(row_languages))
        if _row_matches(row_topics, row_languages, None, language):
            for key, name in {name.casefold(): name for name in reversed(row_topics)}.items():
                spellings[key][name] += 1
    topic_counts = Counter({_ranked(variants)[0][0]: variants.total() for variants in spellings.values()})
    return RepositoryFacets(languages=_ranked(languages), topics=_ranked(topic_counts))


@dataclass(frozen=True)
class RepositoryMatches:
    """What a "select all" needs: the match count, the first matches as ``(slug, default_branch)``, and which selected
    slugs match."""

    total: int
    candidates: list[tuple[str, str]]
    matching_selected: list[str]


def runnable_repository_matches(
    user: User,
    *,
    search: str | None = None,
    topics: list[str] | None = None,
    language: str | None = None,
    selected: Sequence[str] = (),
    candidate_limit: int,
) -> RepositoryMatches:
    """Candidates include selected matches, so one unselected after the list loaded can still be re-added."""
    rows = _text_filtered(_listable_rows(user, min_level=RepoAccessLevel.WRITE), search)
    selected_set = set(selected)
    limit = candidate_limit + len(selected_set)
    if not topics and not language:
        return RepositoryMatches(
            total=rows.count(),
            candidates=list(rows.values_list("slug", "default_branch")[:limit]),
            matching_selected=list(rows.filter(slug__in=selected_set).values_list("slug", flat=True)),
        )
    total = 0
    candidates: list[tuple[str, str]] = []
    matching_selected: list[str] = []
    for slug, default_branch, row_topics, row_languages in rows.values_list(
        "slug", "default_branch", "topics", "languages"
    ).iterator():
        if not _row_matches(row_topics, row_languages, topics, language):
            continue
        total += 1
        if slug in selected_set:
            matching_selected.append(slug)
        if len(candidates) < limit:
            candidates.append((slug, default_branch))
    return RepositoryMatches(total=total, candidates=candidates, matching_selected=matching_selected)


class RepositoryStanding(StrEnum):
    """What a user may do on one repository, as the subscriber picker and chips say it."""

    WRITE = "write"
    READ = "read"
    UNREADABLE = "unreadable"
    UNLINKED = "unlinked"


def repository_standings(users: Iterable[User], repo_id: str) -> dict[int, RepositoryStanding]:
    """Each user's standing on ``repo_id`` by pk, reading the people's links and access rows in one query each: a
    person with no platform account linked on the connected platform is ``UNLINKED``; an admin is ``WRITE``; a service
    account stands on its reach."""
    from allauth.socialaccount.models import SocialAccount

    users = list(users)
    _maybe_enqueue_backstop()
    standings: dict[int, RepositoryStanding] = {}
    people = []
    for user in users:
        if user.is_admin:
            standings[user.pk] = RepositoryStanding.WRITE
        elif user.is_service_account:
            reached = _service_account_reach(user).filter(slug=repo_id).exists()
            standings[user.pk] = RepositoryStanding.WRITE if reached else RepositoryStanding.UNREADABLE
        else:
            people.append(user)
    if not people:
        return standings
    # dict() keeps the last uid per user: the lowest pk, as `_identity`'s `.first()` picks.
    uids = dict(
        SocialAccount.objects
        .filter(user_id__in=[person.pk for person in people], provider=_provider())
        .order_by("-pk")
        .values_list("user_id", "uid")
    )
    levels = dict(_fresh_rows_of(uids.values()).filter(repo_id=repo_id).values_list("uid", "access_level"))
    for person in people:
        uid = uids.get(person.pk)
        if uid is None:
            standings[person.pk] = RepositoryStanding.UNLINKED
        elif levels.get(uid) == RepoAccessLevel.WRITE:
            standings[person.pk] = RepositoryStanding.WRITE
        elif levels.get(uid) == RepoAccessLevel.READ:
            standings[person.pk] = RepositoryStanding.READ
        else:
            standings[person.pk] = RepositoryStanding.UNREADABLE
    return standings


# Only the wrappers with async call sites are exported; add more via ``sync_to_async`` as needed.
aassert_can_run = sync_to_async(assert_can_run)
asearch_viewable_repositories = sync_to_async(search_viewable_repositories)
