import logging
from datetime import UTC, timedelta
from typing import TYPE_CHECKING

from django.core.cache import cache
from django.tasks import task

from crontask import cron

from codebase.clients import RepoClient
from codebase.clients.base import PLATFORM_ERRORS
from codebase.conf import settings as codebase_settings
from core.constants import TASK_PRIORITY_MERGE_HISTORY
from core.utils import locked_task

if TYPE_CHECKING:
    from codebase.base import Repository

logger = logging.getLogger("daiv.tasks")

# GitLab refreshes last_activity_at at most hourly and both platforms detect languages in the
# background after a push, so an empty breakdown is only trusted once the activity is this old.
LANGUAGES_SETTLE_WINDOW = timedelta(hours=2)
UNCHANGED_REFRESH_CHUNK = 500
MERGE_HISTORY_TURN_KEY = "codebase:merge-history-turn"
# Longer than any turn, and shorter than the cron's two minutes, so the next scheduled turn always finds it gone.
MERGE_HISTORY_TURN_KEY_SECONDS = 110


@cron(codebase_settings.REPO_ACCESS_SYNC_CRON)
@task
@locked_task(key="repo-access")
def sync_repository_access_cron_task():
    """
    Mirror per-user repository access levels and the repository catalog from the git platform
    into ``RepositoryAccess`` and ``RepositoryCatalog``.

    The catalog (repo metadata + the admin-visible universe) is upserted from the same universe
    listing and pruned under the same non-empty guard as the access rows, so repository listings
    never surface a repo the bot has lost. The catalog is not security-load-bearing, so its writes
    are isolated: a catalog failure marks the run degraded but never aborts the access sync.

    Repo-centric: one member-list call per bot-visible repository covers all users at once. A repo
    whose members are unchanged since the last sync only has its rows' ``synced_at`` refreshed.
    A per-repo failure keeps that repo's previous rows (serve-stale) and leaves their
    ``synced_at`` untouched, so authorization expires them per-repo once they age past the
    hard TTL — a repo whose sync keeps failing eventually denies access to that repo alone,
    without affecting repos that are still syncing cleanly. Rows aged past the hard TTL are
    pruned each run: they already grant no access, and clearing them lets a repo that
    legitimately dropped to zero members stop tripping the empty-member guard once its stale
    rows expire. ``last_success_at`` advances only on a fully clean run and is used purely for
    observability, not the access decision (which is per-row) nor the backstop enqueue (keyed
    on ``last_started_at``).
    """
    from django.db import transaction
    from django.utils import timezone

    from codebase.models import RepositoryAccess, RepositoryAccessSyncState, RepositoryCatalog

    provider = codebase_settings.CLIENT.value
    state, _ = RepositoryAccessSyncState.objects.get_or_create(pk=RepositoryAccessSyncState.SINGLETON_PK)
    state.last_started_at = timezone.now()
    state.save(update_fields=["last_started_at"])

    client = RepoClient.create_instance()
    try:
        universe = client.list_repositories()
    except Exception:
        logger.exception("Repository access sync: failed to list repositories")
        state.status = RepositoryAccessSyncState.Status.FAILED
        state.save(update_fields=["status"])
        return

    previous_members: dict[str, set[tuple[str, str, str]]] = {}
    for repo_id, uid, username, access_level in RepositoryAccess.objects.filter(provider=provider).values_list(
        "repo_id", "uid", "username", "access_level"
    ):
        previous_members.setdefault(repo_id, set()).add((uid, username, access_level))

    failures = 0

    # Mirror the repository catalog (metadata + admin-visible universe) from the same universe
    # listing, so repo listings are served from this table instead of live platform fetches. The
    # catalog is not security-load-bearing, so a failure here is isolated: it marks the run
    # degraded but must not abort the access sync below. An empty universe yields an empty
    # bulk_create (no-op); the prune below is guarded on it.
    catalog_synced_at = timezone.now()
    catalog_upserted = False
    try:
        RepositoryCatalog.objects.bulk_create(
            [
                RepositoryCatalog(
                    provider=provider,
                    slug=repo.slug,
                    name=repo.name,
                    default_branch=repo.default_branch or "",
                    html_url=repo.html_url,
                    topics=repo.topics,
                    activity_at=repo.activity_at,
                    synced_at=catalog_synced_at,
                )
                for repo in universe
            ],
            update_conflicts=True,
            unique_fields=["provider", "slug"],
            update_fields=["name", "default_branch", "html_url", "topics", "activity_at", "synced_at"],
        )
        catalog_upserted = True
    except Exception:
        failures += 1
        logger.exception("Repository access sync: failed to upsert repository catalog (%d repos)", len(universe))

    unchanged: list[str] = []
    unchanged_synced_at = timezone.now()
    for repo in universe:
        try:
            members = client.list_repository_members(repo.slug)
            # An empty member list is almost always a degraded/partial API response (paginated
            # endpoints can return an empty first page without raising) rather than a genuine
            # membership wipe. For a repo that previously had rows, treat it as a failure and keep
            # those rows (serve-stale) instead of silently locking everyone out. A first-ever sync
            # has no rows to preserve, but an empty result is still suspicious, so log it — a
            # genuinely degraded first sync must be visible in logs, not indistinguishable from a
            # legitimately member-less repo silently recorded with zero rows.
            if not members:
                if repo.slug in previous_members:
                    failures += 1
                    logger.warning(
                        "Repository access sync: %s returned no members but had prior rows; keeping previous rows",
                        repo.slug,
                    )
                else:
                    logger.warning("Repository access sync: %s returned no members on first sync", repo.slug)
                continue
            previous = previous_members.get(repo.slug, set())
            fetched = {(member.uid, member.username, member.access_level) for member in members}
            if len(members) == len(previous) and fetched == previous:
                unchanged.append(repo.slug)
                continue
            synced_at = timezone.now()
            rows = [
                RepositoryAccess(
                    provider=provider,
                    uid=member.uid,
                    username=member.username,
                    repo_id=repo.slug,
                    access_level=member.access_level,
                    synced_at=synced_at,
                )
                for member in members
            ]
            with transaction.atomic():
                RepositoryAccess.objects.filter(provider=provider, repo_id=repo.slug).delete()
                RepositoryAccess.objects.bulk_create(rows)
        except Exception:
            failures += 1
            logger.exception("Repository access sync: failed to sync %s (keeping previous rows)", repo.slug)
            continue

    for start in range(0, len(unchanged), UNCHANGED_REFRESH_CHUNK):
        chunk = unchanged[start : start + UNCHANGED_REFRESH_CHUNK]
        try:
            RepositoryAccess.objects.filter(provider=provider, repo_id__in=chunk).update(synced_at=unchanged_synced_at)
        except Exception:
            failures += 1
            logger.exception("Repository access sync: failed to refresh %d unchanged repositories", len(chunk))

    # Prune access rows for repos no longer in the universe, so a repo the bot lost access to
    # (or that was deleted/renamed) is revoked promptly rather than only after the hard TTL.
    # This trusts the listing to be complete: a *fully empty* listing is treated as a degraded
    # response and the prune is skipped (see below), but a *partially truncated* listing —
    # non-empty yet missing repos — will still prune the missing repos' rows. That is an
    # accepted, self-healing fail-CLOSED event (users of dropped repos are denied until the next
    # complete sync recreates the rows ~1 cycle later); we prefer it to the fail-OPEN
    # alternative of never pruning, which would let a lost repo keep granting access for a full
    # hard-TTL window.
    if universe:
        universe_slugs = [r.slug for r in universe]
        RepositoryAccess.objects.filter(provider=provider).exclude(repo_id__in=universe_slugs).delete()
        # Isolated like the catalog upsert above: a prune failure must not pre-empt the sync-state
        # write below, which would leave an otherwise-clean access sync recorded as neither OK nor
        # FAILED. Freshness bounds any rows this fails to prune until the next clean cycle.
        try:
            RepositoryCatalog.objects.filter(provider=provider).exclude(slug__in=universe_slugs).delete()
        except Exception:
            failures += 1
            logger.exception("Repository access sync: failed to prune repository catalog")
    elif previous_members:
        # Empty listing while rows exist is a degraded response, not a real "no repos" state:
        # skip the destructive prune and mark the run failed so it does not read as clean.
        failures += 1
        logger.warning("Repository access sync: repository universe is empty but rows exist; skipping prune")

    # Drop rows aged past the hard TTL. They already grant no access (the authorization filter
    # ignores them), so this is access-neutral; it bounds table growth and makes the empty-member
    # guard self-terminating — once a genuinely member-less repo's stale rows expire and are
    # cleared, it no longer has "prior rows" and stops being flagged as degraded.
    RepositoryAccess.objects.filter(provider=provider).stale().delete()

    if catalog_upserted:
        failures += _sync_catalog_languages(client, provider, universe)

    if failures:
        state.status = RepositoryAccessSyncState.Status.FAILED
    else:
        state.status = RepositoryAccessSyncState.Status.OK
        state.last_success_at = timezone.now()
    state.save(update_fields=["status", "last_success_at"])


def _sync_catalog_languages(client: RepoClient, provider: str, universe: list[Repository]) -> int:
    """Refresh the language breakdown of catalog rows whose repository has new activity; returns the failure count.

    A failed repository keeps its previous languages and is retried next cycle, because its recorded
    activity timestamp is left as it was. So is an empty breakdown for activity younger than
    ``LANGUAGES_SETTLE_WINDOW``, which may only mean the platform has not detected languages yet.
    """
    from django.utils import timezone

    from codebase.models import RepositoryCatalog

    try:
        rows = {
            row.slug: row
            for row in RepositoryCatalog.objects.filter(
                provider=provider, slug__in=[repo.slug for repo in universe]
            ).only("pk", "slug", "languages_synced_at", "languages_activity_at")
        }
    except Exception:
        logger.exception("Repository access sync: failed to load catalog rows for the language sync")
        return 1

    failures = 0
    for repo in universe:
        row = rows.get(repo.slug)
        if row is None or not row.needs_languages_refresh(repo.activity_at):
            continue
        try:
            languages = client.get_repository_languages(repo.slug)
            now = timezone.now()
            if not languages and repo.activity_at and now - repo.activity_at < LANGUAGES_SETTLE_WINDOW:
                continue
            RepositoryCatalog.objects.filter(pk=row.pk).update(
                languages=languages, languages_synced_at=now, languages_activity_at=repo.activity_at
            )
        except Exception:
            failures += 1
            logger.exception("Repository access sync: failed to sync languages of %s (keeping previous)", repo.slug)
    return failures


@cron("*/2 * * * *")
@task(priority=TASK_PRIORITY_MERGE_HISTORY)
def sync_merge_history_cron_task():
    """Run one turn of the merge history sync (``codebase.merge_history``).

    Turns pile up in the queue while a long run holds the worker, and a killed worker leaves its turn marked as
    running: so neither ``locked_task`` nor ``dedup`` fits. The first of a pile takes the key, the others end silently.
    """
    from codebase.merge_history import MergeHistoryTurn

    if cache.add(MERGE_HISTORY_TURN_KEY, 1, timeout=MERGE_HISTORY_TURN_KEY_SECONDS):
        MergeHistoryTurn().run()


@task(dedup=True)
async def record_merge_metrics_task(
    repo_id: str,
    merge_request_iid: int,
    title: str,
    source_branch: str,
    target_branch: str,
    merged_at: str,
    platform: str,
) -> dict[str, bool]:
    """
    Record merge metrics for a merged MR/PR with commit-based DAIV/human attribution.

    Fetches MR-level diff stats and the pre-squash commit list from the platform API.
    Each commit's author email is compared against the bot's commit email to determine
    attribution. Line stats of the listed commits, one API call each, are fetched only when a
    commit is DAIV's or the diff stats are unavailable; otherwise the diff stats are all human
    lines. If fetching fails, the metric is still recorded with zero counts.

    Args:
        repo_id: The repository ID.
        merge_request_iid: The merge request IID (GitLab) or number (GitHub).
        title: The merge request title.
        source_branch: The source branch.
        target_branch: The target branch.
        merged_at: The merge timestamp as an ISO datetime string, or empty string to use the current time.
        platform: The git platform ("gitlab" or "github").

    Returns:
        A dict with key "recorded" set to True on success.
    """
    from datetime import datetime

    from codebase.models import MergeMetric

    client = RepoClient.create_instance()

    # Fetch MR-level diff stats
    lines_added = 0
    lines_removed = 0
    files_changed = 0
    diff_stats_failed = False
    try:
        diff_stats = client.get_merge_request_diff_stats(repo_id, merge_request_iid)
        lines_added = diff_stats.lines_added
        lines_removed = diff_stats.lines_removed
        files_changed = diff_stats.files_changed
    except PLATFORM_ERRORS:
        diff_stats_failed = True
        logger.exception("Failed to fetch diff stats for %s!%d on %s", repo_id, merge_request_iid, platform)

    # Resolve bot email (separate from commit fetching so a failure here
    # doesn't discard successfully fetched commit data)
    bot_email: str | None = None
    try:
        bot_email = client.get_bot_commit_email()
    except PLATFORM_ERRORS:
        logger.exception("Failed to resolve bot email for %s on %s", repo_id, platform)

    # Fetch pre-squash commits for attribution
    daiv_lines_added = 0
    daiv_lines_removed = 0
    human_lines_added = 0
    human_lines_removed = 0
    total_commits = 0
    daiv_commits = 0

    try:
        commits = client.get_merge_request_commits(repo_id, merge_request_iid)
        total_commits = len(commits)
        bot = bot_email.lower() if bot_email is not None else None
        by_bot = [commit.author_email.lower() == bot for commit in commits]
        daiv_commits = sum(by_bot)
        if daiv_commits or diff_stats_failed:
            for commit, is_bot in zip(commits, by_bot, strict=True):
                added, removed = client.get_commit_line_stats(repo_id, commit.sha)
                if is_bot:
                    daiv_lines_added += added
                    daiv_lines_removed += removed
                else:
                    human_lines_added += added
                    human_lines_removed += removed
        else:
            human_lines_added, human_lines_removed = lines_added, lines_removed

        # If diff stats API failed but commits succeeded, use commit sums as totals
        if diff_stats_failed:
            lines_added = daiv_lines_added + human_lines_added
            lines_removed = daiv_lines_removed + human_lines_removed
    except PLATFORM_ERRORS:
        logger.exception("Failed to fetch commits for %s!%d on %s", repo_id, merge_request_iid, platform)

    # Parse merged_at timestamp
    if merged_at:
        try:
            merged_at_dt = datetime.fromisoformat(merged_at)
        except ValueError:
            logger.warning(
                "Invalid merged_at timestamp '%s' for %s!%d on %s, using current time",
                merged_at,
                repo_id,
                merge_request_iid,
                platform,
            )
            merged_at_dt = datetime.now(tz=UTC)
    else:
        logger.warning(
            "No merged_at timestamp for %s!%d on %s, using current time", repo_id, merge_request_iid, platform
        )
        merged_at_dt = datetime.now(tz=UTC)

    await MergeMetric.objects.aupdate_or_create(
        repo_id=repo_id,
        merge_request_iid=merge_request_iid,
        platform=platform,
        defaults={
            "title": title,
            "lines_added": lines_added,
            "lines_removed": lines_removed,
            "files_changed": files_changed,
            "daiv_lines_added": daiv_lines_added,
            "daiv_lines_removed": daiv_lines_removed,
            "human_lines_added": human_lines_added,
            "human_lines_removed": human_lines_removed,
            "total_commits": total_commits,
            "daiv_commits": daiv_commits,
            "merged_at": merged_at_dt,
            "target_branch": target_branch,
            "source_branch": source_branch,
        },
    )

    return {"recorded": True}
