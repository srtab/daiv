from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.core.cache import cache

import pytest
from django_tasks_db.models import DBTaskResult
from github.GithubException import GithubException
from gitlab.exceptions import GitlabError

import codebase.tasks as codebase_tasks
from codebase.base import MergeRequestCommit, MergeRequestDiffStats
from codebase.merge_history import TURN_SECONDS

_TASK_DEFAULTS = {
    "repo_id": "owner/repo",
    "merge_request_iid": 42,
    "title": "feat: add feature",
    "source_branch": "feat/something",
    "target_branch": "main",
    "merged_at": "2026-04-01T10:00:00+00:00",
    "platform": "gitlab",
}

# Call the underlying coroutine directly, bypassing the task framework
_run_task = codebase_tasks.record_merge_metrics_task.func

_BOT_EMAIL = "daiv@users.noreply.gitlab.com"


@pytest.mark.django_db(transaction=True)
class TestRecordMergeMetricsTask:
    """Tests for record_merge_metrics_task."""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_repo_client):
        mock_repo_client.get_merge_request_diff_stats.return_value = MergeRequestDiffStats(
            lines_added=100, lines_removed=50, files_changed=5
        )
        mock_repo_client.get_merge_request_commits.return_value = []
        mock_repo_client.get_bot_commit_email.return_value = _BOT_EMAIL
        self.mock_client = mock_repo_client

    def _commits(self, *commits: tuple[str, str, int, int]):
        """List ``(sha, author_email, lines_added, lines_removed)`` commits; their stats calls serve the lines."""
        self.mock_client.get_merge_request_commits.return_value = [
            MergeRequestCommit(sha=sha, author_email=email) for sha, email, _, _ in commits
        ]
        stats = {sha: (added, removed) for sha, _, added, removed in commits}
        self.mock_client.get_commit_line_stats.side_effect = lambda repo_id, sha: stats[sha]

    async def test_records_metric_with_diff_stats(self):
        """Test that task records merge metric with diff stats from client."""
        result = await _run_task(**_TASK_DEFAULTS)

        assert result == {"recorded": True}
        self.mock_client.get_merge_request_diff_stats.assert_called_once_with("owner/repo", 42)

    async def test_stores_diff_stats_from_client(self):
        """Test that lines_added, lines_removed, files_changed come from client."""
        from codebase.models import MergeMetric

        await _run_task(**_TASK_DEFAULTS)

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.lines_added == 100
        assert metric.lines_removed == 50
        assert metric.files_changed == 5

    async def test_all_daiv_commits(self):
        """Test that all commits authored by bot email are attributed to DAIV."""
        from codebase.models import MergeMetric

        self._commits(("abc", _BOT_EMAIL, 60, 30), ("def", _BOT_EMAIL, 40, 20))

        await _run_task(**_TASK_DEFAULTS)

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.daiv_lines_added == 100
        assert metric.daiv_lines_removed == 50
        assert metric.human_lines_added == 0
        assert metric.human_lines_removed == 0
        assert metric.total_commits == 2
        assert metric.daiv_commits == 2

    async def test_all_human_commits(self):
        """Test that commits not authored by bot email are attributed to humans, from the diff stats."""
        from codebase.models import MergeMetric

        self._commits(("abc", "human@example.com", 80, 20))

        await _run_task(**_TASK_DEFAULTS)

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.daiv_lines_added == 0
        assert metric.daiv_lines_removed == 0
        assert metric.human_lines_added == 100
        assert metric.human_lines_removed == 50
        assert metric.total_commits == 1
        assert metric.daiv_commits == 0

    async def test_mixed_commits(self):
        """Test that mixed DAIV and human commits are split correctly."""
        from codebase.models import MergeMetric

        self._commits(("abc", _BOT_EMAIL, 70, 10), ("def", "human@example.com", 30, 40))

        await _run_task(**_TASK_DEFAULTS)

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.daiv_lines_added == 70
        assert metric.daiv_lines_removed == 10
        assert metric.human_lines_added == 30
        assert metric.human_lines_removed == 40
        assert metric.total_commits == 2
        assert metric.daiv_commits == 1

    async def test_bot_email_case_insensitive(self):
        """Test that bot email matching is case-insensitive."""
        from codebase.models import MergeMetric

        self._commits(("abc", _BOT_EMAIL.upper(), 50, 25))

        await _run_task(**_TASK_DEFAULTS)

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.daiv_commits == 1

    async def test_commit_fetch_failure_fallback(self):
        """Test that commit fetch failure records zero DAIV attribution."""
        from codebase.models import MergeMetric

        self.mock_client.get_merge_request_commits.side_effect = GitlabError("API error")

        result = await _run_task(**_TASK_DEFAULTS)

        assert result == {"recorded": True}
        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.lines_added == 100  # diff stats still work
        assert metric.daiv_lines_added == 0
        assert metric.total_commits == 0

    async def test_diff_stats_failure_uses_commit_sums(self):
        """Test that when diff stats fail but commits succeed, commit sums are used as totals."""
        from codebase.models import MergeMetric

        self.mock_client.get_merge_request_diff_stats.side_effect = GitlabError("API error")
        self._commits(("abc", "human@example.com", 80, 20))

        await _run_task(**_TASK_DEFAULTS)

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.lines_added == 80
        assert metric.lines_removed == 20
        assert (metric.human_lines_added, metric.human_lines_removed) == (80, 20)

    async def test_falls_back_to_zero_on_diff_stats_error(self):
        """Test that diff stats error records zero stats."""
        from codebase.models import MergeMetric

        self.mock_client.get_merge_request_diff_stats.side_effect = GithubException(500, "Server error", None)

        result = await _run_task(**{**_TASK_DEFAULTS, "platform": "github"})

        assert result == {"recorded": True}
        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42, platform="github")
        assert metric.lines_added == 0

    async def test_both_api_calls_fail(self):
        """Test that when both diff stats and commits fail, metric is recorded with all zeros."""
        from codebase.models import MergeMetric

        self.mock_client.get_merge_request_diff_stats.side_effect = GitlabError("API error")
        self.mock_client.get_merge_request_commits.side_effect = GitlabError("API error")

        result = await _run_task(**_TASK_DEFAULTS)

        assert result == {"recorded": True}
        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.lines_added == 0
        assert metric.lines_removed == 0
        assert metric.files_changed == 0
        assert metric.daiv_lines_added == 0
        assert metric.total_commits == 0
        assert metric.daiv_commits == 0

    async def test_bot_email_failure_still_records_commits(self):
        """Test that bot email failure still records commits, all human, with the diff stats as their lines."""
        from codebase.models import MergeMetric

        self.mock_client.get_bot_commit_email.side_effect = GitlabError("Auth error")
        self._commits(("abc", _BOT_EMAIL, 50, 25))

        await _run_task(**_TASK_DEFAULTS)

        self.mock_client.get_commit_line_stats.assert_not_called()
        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.total_commits == 1
        assert metric.daiv_commits == 0  # can't identify bot, so all human
        assert (metric.human_lines_added, metric.human_lines_removed) == (100, 50)

    async def test_zero_line_mr_not_overwritten_by_commit_sums(self):
        """Test that a legitimate zero-line MR keeps zeros when diff stats succeed."""
        from codebase.models import MergeMetric

        self.mock_client.get_merge_request_diff_stats.return_value = MergeRequestDiffStats(
            lines_added=0, lines_removed=0, files_changed=3
        )
        self._commits(("abc", "human@example.com", 5, 2))

        await _run_task(**_TASK_DEFAULTS)

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.lines_added == 0  # diff stats succeeded with 0, not overwritten
        assert metric.lines_removed == 0
        assert metric.files_changed == 3

    async def test_human_only_mr_takes_human_lines_from_diff_stats_without_commit_stats(self):
        from codebase.models import MergeMetric

        self._commits(("abc", "human@example.com", 7, 1), ("def", "other@example.com", 3, 2))

        await _run_task(**_TASK_DEFAULTS)

        self.mock_client.get_merge_request_commits.assert_called_once_with("owner/repo", 42)
        self.mock_client.get_commit_line_stats.assert_not_called()
        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert (metric.human_lines_added, metric.human_lines_removed) == (100, 50)
        assert (metric.daiv_lines_added, metric.daiv_lines_removed) == (0, 0)
        assert (metric.total_commits, metric.daiv_commits) == (2, 0)

    async def test_mr_with_a_bot_commit_fetches_the_listed_commits_stats(self):
        from codebase.models import MergeMetric

        self._commits(("abc", _BOT_EMAIL, 70, 10), ("def", "human@example.com", 30, 40))

        await _run_task(**_TASK_DEFAULTS)

        self.mock_client.get_merge_request_commits.assert_called_once_with("owner/repo", 42)
        assert [c.args for c in self.mock_client.get_commit_line_stats.call_args_list] == [
            ("owner/repo", "abc"),
            ("owner/repo", "def"),
        ]
        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert (metric.daiv_lines_added, metric.daiv_lines_removed) == (70, 10)
        assert (metric.human_lines_added, metric.human_lines_removed) == (30, 40)
        assert (metric.total_commits, metric.daiv_commits) == (2, 1)

    async def test_human_only_mr_falls_back_to_commit_stats_when_the_diff_stats_fail(self):
        from codebase.models import MergeMetric

        self.mock_client.get_merge_request_diff_stats.side_effect = GitlabError("API error")
        self._commits(("abc", "human@example.com", 80, 20))

        await _run_task(**_TASK_DEFAULTS)

        self.mock_client.get_commit_line_stats.assert_called_once_with("owner/repo", "abc")
        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert (metric.human_lines_added, metric.human_lines_removed) == (80, 20)

    async def test_parses_valid_merged_at_timestamp(self):
        """Test that a valid ISO timestamp is parsed correctly."""
        from codebase.models import MergeMetric

        await _run_task(**{**_TASK_DEFAULTS, "merged_at": "2026-03-15T14:30:00+00:00"})

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.merged_at.year == 2026
        assert metric.merged_at.month == 3
        assert metric.merged_at.day == 15

    async def test_falls_back_to_now_on_invalid_merged_at(self):
        """Test that an invalid merged_at string falls back to current time."""
        from codebase.models import MergeMetric

        before = datetime.now(tz=UTC)
        await _run_task(**{**_TASK_DEFAULTS, "merged_at": "not-a-date"})
        after = datetime.now(tz=UTC)

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert before - timedelta(seconds=1) <= metric.merged_at <= after + timedelta(seconds=1)

    async def test_falls_back_to_now_on_empty_merged_at(self):
        """Test that an empty merged_at string falls back to current time."""
        from codebase.models import MergeMetric

        before = datetime.now(tz=UTC)
        await _run_task(**{**_TASK_DEFAULTS, "merged_at": ""})
        after = datetime.now(tz=UTC)

        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert before - timedelta(seconds=1) <= metric.merged_at <= after + timedelta(seconds=1)

    async def test_upserts_existing_metric(self):
        """Test that a duplicate webhook updates the existing record instead of creating a second one."""
        from codebase.models import MergeMetric

        await _run_task(**_TASK_DEFAULTS)
        # Change the diff stats and re-run
        self.mock_client.get_merge_request_diff_stats.return_value = MergeRequestDiffStats(
            lines_added=200, lines_removed=100, files_changed=10
        )
        await _run_task(**_TASK_DEFAULTS)

        assert await MergeMetric.objects.acount() == 1
        metric = await MergeMetric.objects.aget(repo_id="owner/repo", merge_request_iid=42)
        assert metric.lines_added == 200


class TestSyncMergeHistoryTask:
    @pytest.fixture
    def turns(self):
        cache.delete(codebase_tasks.MERGE_HISTORY_TURN_KEY)
        with patch("codebase.merge_history.MergeHistoryTurn") as turn:
            yield turn.return_value.run
        cache.delete(codebase_tasks.MERGE_HISTORY_TURN_KEY)

    def test_piled_up_turns_run_once(self, turns):
        for _ in range(3):
            codebase_tasks.sync_merge_history_cron_task.func()

        turns.assert_called_once_with()

    def test_the_next_scheduled_turn_finds_the_key_gone(self):
        assert TURN_SECONDS + 30 < codebase_tasks.MERGE_HISTORY_TURN_KEY_SECONDS < 120

    @pytest.mark.django_db
    def test_a_waiting_run_is_claimed_before_a_waiting_turn(self):
        sync_task = codebase_tasks.sync_merge_history_cron_task
        for priority, path in ((sync_task.priority, "codebase.tasks.sync"), (0, "sessions.executor.tasks.run")):
            DBTaskResult.objects.create(
                args_kwargs={"args": [], "kwargs": {}},
                priority=priority,
                task_path=path,
                queue_name=sync_task.queue_name,
                backend_name="default",
            )

        claimed = DBTaskResult.objects.ready().filter(queue_name=sync_task.queue_name).first()

        assert claimed.task_path == "sessions.executor.tasks.run"
