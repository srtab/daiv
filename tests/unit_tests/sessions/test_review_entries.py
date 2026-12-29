import logging
import uuid
from datetime import timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from django.contrib.sites.models import Site
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from github import GithubException
from gitlab.exceptions import GitlabCreateError, GitlabGetError
from redis.exceptions import LockError
from sessions.inbox.merge_request_jobs import NOT_STARTED_MERGED
from sessions.models import ReviewEntry, ReviewEntryState, ReviewOutcome, Run, RunStatus, Session, SessionOrigin
from sessions.review_entries import ReviewEntries
from skills.models import DisabledBuiltinSkill, Skill, SkillScope

from codebase.base import MergeRequest, ReviewCheckState, User
from codebase.exceptions import ReviewCheckRefused
from tests.unit_tests.conftest import write_skill
from tests.unit_tests.translation_stub import catalog

REPO = "group/repo"


@pytest.fixture(autouse=True)
def fresh_state():
    cache.clear()
    ReviewEntries._refused.clear()
    yield
    ReviewEntries._refused.clear()


@pytest.fixture
def platform(mock_repo_client):
    """The git platform as the sync sees it: the merge request's head, and each review check sent."""
    sent = []
    ids = count(500)

    def set_review_check(repo_id, merge_request_id, check, *, platform_id):
        sent.append(SimpleNamespace(repo_id=repo_id, merge_request_id=merge_request_id, check=check, id=platform_id))
        return platform_id if platform_id is not None else next(ids)

    mock_repo_client.set_review_check.side_effect = set_review_check
    mock_repo_client.reacts_while_reviewing = True
    platform = SimpleNamespace(client=mock_repo_client, sent=sent)
    platform.set_head = lambda sha: setattr(mock_repo_client.get_merge_request, "return_value", _merge_request(sha))
    platform.set_config = lambda text: setattr(mock_repo_client.get_repository_file, "return_value", text)
    platform.set_head("head1")
    return platform


def _merge_request(sha: str) -> MergeRequest:
    return MergeRequest(
        repo_id=REPO,
        merge_request_id=7,
        source_branch="feature",
        target_branch="main",
        title="t",
        description="d",
        sha=sha,
        author=User(id=1, username="u", name="U"),
    )


def _run(status: str = RunStatus.RUNNING, **fields) -> Run:
    session = Session.objects.create(thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id=REPO)
    return Run.objects.create(
        session=session, trigger_type=SessionOrigin.API_JOB, repo_id=REPO, status=status, runs_alone=True, **fields
    )


def _entry(run: Run | None, *, started: bool = True, **fields) -> ReviewEntry:
    return ReviewEntry.objects.create(
        run=run, repo_id=REPO, merge_request_iid=7, started_at=timezone.now() if started else None, **fields
    )


def _ended(status: str, ago: timedelta = timedelta(0), **fields) -> Run:
    return _run(status, finished_at=timezone.now() - ago, **fields)


def _sync(run: Run) -> None:
    ReviewEntries().sync(run.pk)


def _shown(platform) -> list[tuple[str, str, str, int | None]]:
    return [(item.check.state, item.check.description, item.check.sha, item.id) for item in platform.sent]


@pytest.mark.django_db
def test_a_check_stays_english_whatever_the_instance_default(platform, portuguese_default):
    run = _run(RunStatus.RUNNING)
    _entry(run, sha="head1")

    with catalog({"Review in progress": "Revisão em curso"}, code="pt"):
        _sync(run)

    assert _shown(platform)[0][1] == "Review in progress"


@pytest.mark.django_db
class TestWhatAnEntryShows:
    @pytest.mark.parametrize(
        ("status", "fields", "state", "description", "outcome"),
        [
            (RunStatus.RUNNING, {}, ReviewCheckState.IN_PROGRESS, "Review in progress", ""),
            (RunStatus.SUCCESSFUL, {}, ReviewCheckState.SUCCESS, "Review completed", ReviewOutcome.COMPLETED),
            (
                RunStatus.SUCCESSFUL,
                {"result_summary": "Already reviewed at abc1234 — no new commits since review run 3."},
                ReviewCheckState.SUCCESS,
                "Already reviewed: no new commits",
                ReviewOutcome.ALREADY_REVIEWED,
            ),
            (
                RunStatus.SUCCESSFUL,
                {"result_summary": "## Code review\n\n**Already reviewed at `abc1234`** — no new commits."},
                ReviewCheckState.SUCCESS,
                "Already reviewed: no new commits",
                ReviewOutcome.ALREADY_REVIEWED,
            ),
            (
                RunStatus.FAILED,
                {"cancel_requested_at": timezone.now()},
                ReviewCheckState.NEUTRAL,
                "Review stopped",
                ReviewOutcome.STOPPED,
            ),
            (RunStatus.FAILED, {}, ReviewCheckState.NEUTRAL, "Review failed", ReviewOutcome.FAILED),
            (
                RunStatus.WAITING_INPUT,
                {},
                ReviewCheckState.NEUTRAL,
                "Review waiting for an answer",
                ReviewOutcome.WAITING_INPUT,
            ),
        ],
        ids=[
            "running",
            "completed",
            "already-reviewed",
            "already-reviewed-formatted",
            "stopped",
            "failed",
            "waiting-input",
        ],
    )
    def test_a_started_review_shows_how_its_run_is_going(self, platform, status, fields, state, description, outcome):
        run = _run(status, **fields)
        entry = _entry(run, sha="head1")

        _sync(run)

        assert _shown(platform) == [(state, description, "head1", None)]
        entry.refresh_from_db()
        expected = ReviewEntryState.IN_PROGRESS if status == RunStatus.RUNNING else ReviewEntryState.FINISHED
        assert (entry.sent_state, entry.sent_outcome, entry.sha, entry.platform_id) == (expected, outcome, "head1", 500)

    def test_a_review_waiting_to_start_shows_queued(self, platform):
        run = _run(RunStatus.READY)
        _entry(run, started=False)

        _sync(run)

        assert _shown(platform) == [(ReviewCheckState.QUEUED, "Review queued", "head1", None)]

    def test_its_first_send_reads_the_merge_requests_head(self, platform):
        run = _run()
        _entry(run)

        _sync(run)

        platform.client.get_merge_request.assert_called_once_with(REPO, 7)

    def test_a_queued_review_goes_on_the_head_its_caller_read(self, platform):
        run = _run(RunStatus.READY)
        _entry(run, started=False, sha="callerhead")

        _sync(run)

        assert _shown(platform)[0][2] == "callerhead"
        platform.client.get_merge_request.assert_not_called()

    def test_nothing_is_sent_or_written_when_the_platform_already_shows_it(self, platform):
        run = _run()
        entry = _entry(run, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)

        _sync(run)

        assert platform.sent == []
        assert ReviewEntry.objects.get(pk=entry.pk).updated_at == entry.updated_at

    def test_a_change_updates_the_entry_it_sent_before(self, platform):
        run = _run(RunStatus.SUCCESSFUL)
        _entry(run, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)

        _sync(run)

        assert _shown(platform) == [(ReviewCheckState.SUCCESS, "Review completed", "head1", 42)]

    def test_the_entry_links_to_the_run_on_its_session_page(self, platform):
        run = _run()
        _entry(run)

        _sync(run)

        page = reverse("session_detail", kwargs={"thread_id": run.session_id})
        assert platform.sent[0].check.details_url == f"https://{Site.objects.get_current().domain}{page}#run-{run.pk}"

    def test_the_entry_has_no_link_when_the_repository_turned_session_links_off(self, platform):
        platform.set_config("session_link: false\n")
        run = _run()
        _entry(run)

        _sync(run)

        assert platform.sent[0].check.details_url is None

    def test_a_review_that_ended_before_it_was_shown_is_not_put_on_a_newer_head(self, platform):
        run = _ended(RunStatus.SUCCESSFUL)
        entry = _entry(run, sha="reviewed")

        _sync(run)

        assert platform.sent == []
        entry.refresh_from_db()
        assert entry.sent_state == ReviewEntryState.ABSENT

    def test_a_review_that_ended_before_it_was_shown_on_no_known_commit_gets_no_entry(self, platform):
        run = _ended(RunStatus.SUCCESSFUL)
        entry = _entry(run)

        _sync(run)

        assert platform.sent == []
        entry.refresh_from_db()
        assert entry.sent_state == ReviewEntryState.ABSENT

    def test_a_description_is_cut_to_what_the_platform_takes(self, platform):
        run = _run(RunStatus.FAILED, error_message=NOT_STARTED_MERGED + " " + "x" * 300)
        _entry(run, started=False, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        with patch("sessions.inbox.merge_request_jobs.MergeRequestJobs.caller_failure_message", return_value="y" * 400):
            _sync(run)

        assert len(platform.sent[0].check.description) == 255


@pytest.mark.django_db
class TestWhenThePlatformCannotTakeIt:
    def test_a_merge_request_without_a_pipeline_for_the_commit_gets_no_entry(self, platform):
        platform.client.set_review_check.side_effect = None
        platform.client.set_review_check.return_value = None
        run = _run()
        entry = _entry(run)

        _sync(run)

        entry.refresh_from_db()
        assert (entry.sent_state, entry.platform_id) == (ReviewEntryState.ABSENT, None)

    def test_a_refusal_leaves_the_review_without_an_entry_and_is_logged_once_per_repository(self, platform, caplog):
        platform.client.set_review_check.side_effect = ReviewCheckRefused("no Checks permission")
        first, second = _run(), _run()
        _entry(first)
        _entry(second)

        with caplog.at_level(logging.INFO, logger="daiv.sessions"):
            _sync(first)
            _sync(second)

        assert set(ReviewEntry.objects.values_list("sent_state", flat=True)) == {ReviewEntryState.ABSENT}
        errors = [record for record in caplog.records if record.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "no Checks permission" in errors[0].getMessage()

    def test_another_platform_error_leaves_the_entry_for_a_later_sync(self, platform, caplog):
        platform.client.set_review_check.side_effect = GitlabCreateError(error_message="boom", response_code=500)
        run = _run()
        entry = _entry(run, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        with caplog.at_level(logging.WARNING, logger="daiv.sessions"):
            _sync(run)

        entry.refresh_from_db()
        assert entry.sent_state == ReviewEntryState.QUEUED
        assert [record.levelno for record in caplog.records] == [logging.WARNING]

    @pytest.mark.parametrize(
        "error",
        [GitlabCreateError(error_message="bad", response_code=400), GithubException(422, {"message": "No commit"})],
        ids=["gitlab-400", "github-422"],
    )
    def test_a_check_the_platform_rejects_for_good_is_not_retried(self, platform, error):
        platform.client.set_review_check.side_effect = error
        run = _run()
        entry = _entry(run, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        _sync(run)

        entry.refresh_from_db()
        assert entry.sent_state == ReviewEntryState.ABSENT

    def test_a_shown_review_whose_merge_request_is_gone_is_still_finished(self, platform):
        platform.client.get_merge_request.side_effect = GitlabGetError(response_code=404)
        run = _run()
        entry = _entry(run, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        _sync(run)

        assert _shown(platform) == [(ReviewCheckState.IN_PROGRESS, "Review in progress", "head1", 42)]
        entry.refresh_from_db()
        assert entry.sent_state == ReviewEntryState.IN_PROGRESS


@pytest.mark.django_db
class TestReviewsOfOneCommit:
    def test_a_second_review_joins_the_entry_the_first_one_shows(self, platform):
        first, second = _run(), _run()
        _entry(first, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)
        joining = _entry(second)

        _sync(second)

        assert platform.sent == []
        joining.refresh_from_db()
        assert (joining.sent_state, joining.platform_id) == (ReviewEntryState.IN_PROGRESS, 42)

    def test_the_entry_stays_in_progress_while_the_other_review_runs(self, platform):
        first, second = _ended(RunStatus.FAILED), _run()
        _entry(first, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)
        _entry(second, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)

        _sync(first)

        assert platform.sent == []
        assert set(ReviewEntry.objects.values_list("sent_state", flat=True)) == {ReviewEntryState.IN_PROGRESS}

    def test_it_finishes_with_the_outcome_of_the_review_that_ended_last(self, platform):
        first = _ended(RunStatus.FAILED, ago=timedelta(minutes=2))
        second = _ended(RunStatus.SUCCESSFUL)
        _entry(first, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)
        _entry(second, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)

        _sync(second)

        assert _shown(platform) == [(ReviewCheckState.SUCCESS, "Review completed", "head1", 42)]
        assert set(ReviewEntry.objects.values_list("sent_state", "sent_outcome")) == {
            (ReviewEntryState.FINISHED, ReviewOutcome.COMPLETED)
        }

    def test_a_review_queued_on_a_commit_in_review_leaves_it_in_progress(self, platform):
        first = _ended(RunStatus.SUCCESSFUL)
        waiting = _run(RunStatus.READY)
        _entry(first, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)
        _entry(waiting, started=False, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)

        _sync(first)

        assert platform.sent == []

    def test_a_review_of_another_merge_request_on_the_commit_gets_an_entry_of_its_own(self, platform):
        first, second = _run(), _run()
        _entry(first, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)
        ReviewEntry.objects.create(run=second, repo_id=REPO, merge_request_iid=8, started_at=timezone.now())

        _sync(second)

        assert [(item.merge_request_id, item.id) for item in platform.sent] == [(8, None)]

    def test_a_review_of_a_commit_whose_entry_finished_starts_a_new_one(self, platform):
        _entry(_ended(RunStatus.SUCCESSFUL), sha="head1", sent_state=ReviewEntryState.FINISHED, platform_id=42)
        run = _run()
        _entry(run)

        _sync(run)

        assert _shown(platform) == [(ReviewCheckState.IN_PROGRESS, "Review in progress", "head1", None)]


@pytest.mark.django_db
class TestAQueuedReview:
    def test_it_shows_queued_once_its_acceptance_commits(self, platform, django_capture_on_commit_callbacks):
        run = _run(RunStatus.QUEUED)

        with django_capture_on_commit_callbacks(execute=True):
            ReviewEntries.accept(run, REPO, 7, sha="callerhead", queue=True)

        assert _shown(platform) == [(ReviewCheckState.QUEUED, "Review queued", "callerhead", None)]

    def test_a_review_accepted_at_its_start_is_not_synced_then(self, platform, django_capture_on_commit_callbacks):
        run = _run()

        with django_capture_on_commit_callbacks() as callbacks:
            ReviewEntries.accept(run, REPO, 7)

        assert callbacks == []

    def test_its_acceptance_reads_no_configuration_and_calls_no_platform(self, platform):
        ReviewEntries.accept(_run(RunStatus.QUEUED), REPO, 7, queue=True)

        assert platform.client.method_calls == []

    @pytest.mark.parametrize("queue", [True, False])
    def test_none_is_accepted_while_code_review_is_disabled(
        self, platform, member_user, skill_roots, django_capture_on_commit_callbacks, queue
    ):
        write_skill(skill_roots[0], "code-review", "x")
        Skill.objects.create(name="code-review", scope=SkillScope.USER, user=member_user, size_bytes=1, file_count=1)
        DisabledBuiltinSkill.objects.create(name="code-review")

        with django_capture_on_commit_callbacks(execute=True):
            ReviewEntries.accept(_run(RunStatus.QUEUED, user=member_user), REPO, 7, queue=queue)

        assert not ReviewEntry.objects.exists()
        assert platform.sent == []

    def test_one_queued_before_code_review_was_disabled_did_not_start(self, platform):
        run = _ended(RunStatus.SUCCESSFUL, result_summary="`/code-review` is disabled, so I didn’t run it.")
        _entry(run, started=False, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        _sync(run)

        [(state, description, *_)] = _shown(platform)
        assert state == ReviewCheckState.NEUTRAL
        assert description == "Review did not start: `/code-review` is disabled, so I didn’t run it."

    def test_one_whose_run_did_other_work_gives_no_reason(self, platform):
        run = _ended(RunStatus.SUCCESSFUL, result_summary="I fixed the tests.", total_tokens=10)
        _entry(run, started=False, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        _sync(run)

        assert _shown(platform)[0][1] == "Review did not start"

    def test_it_is_superseded_when_its_run_starts_on_a_newer_commit(self, platform):
        run = _run()
        queued = _entry(run, sha="old", sent_state=ReviewEntryState.QUEUED, platform_id=42)
        platform.set_head("new")

        _sync(run)

        assert _shown(platform) == [
            (ReviewCheckState.NEUTRAL, "Superseded by a review of a newer commit", "old", 42),
            (ReviewCheckState.IN_PROGRESS, "Review in progress", "new", None),
        ]
        queued.refresh_from_db()
        assert (queued.superseded, queued.sent_state, queued.sent_outcome) == (
            True, ReviewEntryState.FINISHED, ReviewOutcome.SUPERSEDED,
        )  # fmt: skip
        successor = ReviewEntry.objects.get(run=run, sha="new")
        assert (successor.sent_state, successor.started_at) == (ReviewEntryState.IN_PROGRESS, queued.started_at)

    def test_it_stays_on_its_commit_when_the_head_has_not_moved(self, platform):
        run = _run()
        _entry(run, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        _sync(run)

        assert _shown(platform) == [(ReviewCheckState.IN_PROGRESS, "Review in progress", "head1", 42)]
        assert ReviewEntry.objects.count() == 1

    def test_a_run_its_guard_stopped_finishes_with_the_guards_note(self, platform):
        run = _ended(RunStatus.FAILED, error_message=NOT_STARTED_MERGED)
        _entry(run, started=False, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        _sync(run)

        assert _shown(platform) == [
            (ReviewCheckState.NEUTRAL, f"Review did not start: {NOT_STARTED_MERGED}", "head1", 42)
        ]

    def test_a_run_stopped_before_it_started_finishes_stopped(self, platform):
        run = _ended(RunStatus.FAILED, cancel_requested_at=timezone.now())
        _entry(run, started=False, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        _sync(run)

        assert _shown(platform)[0][:2] == (ReviewCheckState.NEUTRAL, "Review stopped")

    def test_a_review_never_shown_whose_run_ended_before_it_started_gets_no_entry(self, platform):
        run = _ended(RunStatus.FAILED, error_message=NOT_STARTED_MERGED)
        entry = _entry(run, started=False)

        _sync(run)

        assert platform.sent == []
        entry.refresh_from_db()
        assert entry.sent_state == ReviewEntryState.ABSENT


@pytest.mark.django_db
class TestTheRepositorySetting:
    def test_with_it_off_a_review_gets_no_entry(self, platform):
        platform.set_config("pull_request_assistant:\n  review_status: false\n")
        run = _run()
        entry = _entry(run)

        _sync(run)

        assert platform.sent == []
        entry.refresh_from_db()
        assert entry.sent_state == ReviewEntryState.ABSENT

    def test_an_entry_shown_before_it_was_turned_off_is_still_finished(self, platform):
        platform.set_config("pull_request_assistant:\n  review_status: false\n")
        run = _ended(RunStatus.SUCCESSFUL)
        _entry(run, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)

        _sync(run)

        assert _shown(platform) == [(ReviewCheckState.SUCCESS, "Review completed", "head1", 42)]


@pytest.mark.django_db
class TestTheMergeRequestReaction:
    def test_a_review_shown_queued_puts_it_on_its_merge_request(self, platform):
        run = _run(RunStatus.READY)
        _entry(run, started=False)

        _sync(run)

        platform.client.set_review_reaction.assert_called_once_with(REPO, 7, reviewing=True)

    def test_a_review_that_ends_takes_it_off(self, platform):
        run = _ended(RunStatus.SUCCESSFUL)
        _entry(run, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)

        _sync(run)

        platform.client.set_review_reaction.assert_called_once_with(REPO, 7, reviewing=False)

    def test_it_stays_while_a_review_of_another_commit_is_shown(self, platform):
        first = _ended(RunStatus.SUCCESSFUL)
        _entry(first, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)
        _entry(_run(), sha="head2", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=43)

        _sync(first)

        platform.client.set_review_reaction.assert_called_once_with(REPO, 7, reviewing=True)

    def test_a_queued_review_that_starts_leaves_it_alone(self, platform):
        run = _run()
        _entry(run, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        _sync(run)

        assert _shown(platform) == [(ReviewCheckState.IN_PROGRESS, "Review in progress", "head1", 42)]
        platform.client.set_review_reaction.assert_not_called()

    def test_a_review_that_gets_no_entry_gets_none(self, platform):
        platform.client.set_review_check.side_effect = None
        platform.client.set_review_check.return_value = None
        run = _run()
        _entry(run)

        _sync(run)

        platform.client.set_review_reaction.assert_not_called()

    def test_with_the_repository_setting_off_a_review_gets_none(self, platform):
        platform.set_config("pull_request_assistant:\n  review_status: false\n")
        run = _run()
        _entry(run)

        _sync(run)

        platform.client.set_review_reaction.assert_not_called()

    def test_a_shown_review_the_platform_then_rejects_takes_it_off(self, platform):
        platform.client.set_review_check.side_effect = GitlabCreateError(error_message="bad", response_code=400)
        run = _run()
        _entry(run, sha="head1", sent_state=ReviewEntryState.QUEUED, platform_id=42)

        _sync(run)

        platform.client.set_review_reaction.assert_called_once_with(REPO, 7, reviewing=False)

    def test_a_platform_error_is_logged_and_keeps_what_the_entry_sent(self, platform, caplog):
        platform.client.set_review_reaction.side_effect = GitlabCreateError(error_message="boom", response_code=500)
        run = _run(RunStatus.READY)
        entry = _entry(run, started=False)

        with caplog.at_level(logging.WARNING, logger="daiv.sessions"):
            _sync(run)

        entry.refresh_from_db()
        assert (entry.sent_state, entry.reaction_owed) == (ReviewEntryState.QUEUED, True)
        assert [record.levelno for record in caplog.records] == [logging.WARNING]

    def test_the_sweep_sets_a_reaction_still_owed(self, platform):
        platform.client.set_review_reaction.side_effect = [GitlabCreateError(response_code=502), None]
        run = _ended(RunStatus.SUCCESSFUL)
        entry = _entry(run, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)
        _sync(run)

        ReviewEntries().sweep()

        assert platform.client.set_review_reaction.call_args_list == [call(REPO, 7, reviewing=False)] * 2
        entry.refresh_from_db()
        assert entry.reaction_owed is False

    def test_a_reaction_set_owes_nothing(self, platform):
        run = _run(RunStatus.READY)
        entry = _entry(run, started=False)

        _sync(run)
        ReviewEntries().sweep()

        platform.client.set_review_reaction.assert_called_once()
        entry.refresh_from_db()
        assert entry.reaction_owed is False

    def test_a_lock_it_cannot_hold_leaves_it_owed(self, platform, caplog):
        def lock(key, **kwargs):
            if key.startswith("review-reaction:"):
                raise LockError("held")
            return cache.lock(key, **kwargs)

        run = _run(RunStatus.READY)
        entry = _entry(run, started=False)

        with (
            patch("sessions.review_entries.cache", SimpleNamespace(lock=lock)),
            caplog.at_level(logging.WARNING, logger="daiv.sessions"),
        ):
            _sync(run)

        platform.client.set_review_reaction.assert_not_called()
        entry.refresh_from_db()
        assert (entry.sent_state, entry.reaction_owed) == (ReviewEntryState.QUEUED, True)
        assert [record.levelno for record in caplog.records] == [logging.WARNING]

    def test_a_superseded_review_keeps_it_on_while_its_successor_runs(self, platform):
        run = _run()
        _entry(run, sha="old", sent_state=ReviewEntryState.QUEUED, platform_id=42)
        platform.set_head("new")

        _sync(run)

        assert platform.client.set_review_reaction.call_args_list == [call(REPO, 7, reviewing=True)]
        assert not ReviewEntry.objects.filter(reaction_owed=True).exists()

    def test_a_refusal_is_logged_once_per_repository_and_owes_nothing(self, platform, caplog):
        platform.client.set_review_reaction.side_effect = ReviewCheckRefused("no permission to react")
        first, second = _run(RunStatus.READY), _run(RunStatus.READY)
        _entry(first, started=False)
        ReviewEntry.objects.create(run=second, repo_id=REPO, merge_request_iid=8)

        with caplog.at_level(logging.INFO, logger="daiv.sessions"):
            _sync(first)
            _sync(second)

        errors = [record for record in caplog.records if record.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "no permission to react" in errors[0].getMessage()
        assert not ReviewEntry.objects.filter(reaction_owed=True).exists()

    def test_a_merge_request_that_is_gone_owes_nothing(self, platform):
        platform.client.set_review_reaction.side_effect = GitlabCreateError(response_code=404)
        run = _ended(RunStatus.SUCCESSFUL)
        entry = _entry(run, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)

        _sync(run)

        entry.refresh_from_db()
        assert entry.reaction_owed is False

    def test_a_platform_that_lists_the_check_on_the_merge_request_gets_none(self, platform):
        platform.client.reacts_while_reviewing = False
        run = _run(RunStatus.READY)
        entry = _entry(run, started=False)

        _sync(run)

        platform.client.set_review_reaction.assert_not_called()
        entry.refresh_from_db()
        assert (entry.sent_state, entry.reaction_owed) == (ReviewEntryState.QUEUED, False)


@pytest.mark.django_db(transaction=True)
class TestStart:
    async def test_it_marks_the_runs_entries_started_and_enqueues_their_sync(self, mock_repo_client):
        run = await sync_to_async(_run)(RunStatus.RUNNING)
        entry = await sync_to_async(_entry)(run, started=False)

        with patch("sessions.tasks.sync_review_entries_task") as task:
            task.aenqueue = AsyncMock()
            await ReviewEntries.astart(run.pk)

        await entry.arefresh_from_db()
        assert entry.started_at is not None
        task.aenqueue.assert_awaited_once_with(str(run.pk))
        assert mock_repo_client.method_calls == []

    async def test_a_run_that_is_no_review_enqueues_nothing(self):
        run = await sync_to_async(_run)(RunStatus.RUNNING)

        with patch("sessions.tasks.sync_review_entries_task") as task:
            await ReviewEntries.astart(run.pk)

        task.aenqueue.assert_not_called()

    async def test_a_failure_never_fails_the_run(self, caplog):
        run = await sync_to_async(_run)(RunStatus.RUNNING)
        await sync_to_async(_entry)(run, started=False)

        with patch("sessions.tasks.sync_review_entries_task") as task:
            task.aenqueue = AsyncMock(side_effect=RuntimeError("queue down"))
            await ReviewEntries.astart(run.pk)

        assert "Could not mark the review entries" in caplog.text


@pytest.mark.django_db
class TestSweep:
    def test_it_finishes_the_entries_of_runs_that_ended(self, platform):
        ended, running = _ended(RunStatus.SUCCESSFUL), _run()
        _entry(ended, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)
        _entry(running, sha="other", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=43)

        ReviewEntries().sweep()

        assert _shown(platform) == [(ReviewCheckState.SUCCESS, "Review completed", "head1", 42)]

    def test_an_entry_shown_for_a_deleted_run_finishes_not_started(self, platform):
        entry = _entry(_run(RunStatus.QUEUED), started=False, sha="head1", sent_state=ReviewEntryState.QUEUED)
        ReviewEntry.objects.filter(pk=entry.pk).update(platform_id=42)
        Run.objects.all().delete()

        ReviewEntries().sweep()

        assert _shown(platform) == [(ReviewCheckState.NEUTRAL, "Review did not start", "head1", 42)]
        assert platform.sent[0].check.details_url is None

    def test_an_entry_never_shown_for_a_deleted_run_gets_none(self, platform):
        entry = _entry(_run(RunStatus.QUEUED), started=False)
        Run.objects.all().delete()

        ReviewEntries().sweep()

        assert platform.sent == []
        entry.refresh_from_db()
        assert entry.sent_state == ReviewEntryState.ABSENT

    def test_an_entry_still_unfinished_ten_minutes_after_its_run_ended_is_an_error(self, platform, caplog):
        platform.client.set_review_check.side_effect = GitlabCreateError(error_message="boom", response_code=502)
        late = _entry(_ended(RunStatus.FAILED, ago=timedelta(minutes=11)), sha="a", sent_state=ReviewEntryState.QUEUED)
        _entry(_ended(RunStatus.FAILED, ago=timedelta(minutes=2)), sha="b", sent_state=ReviewEntryState.QUEUED)
        gone = _entry(_run(RunStatus.QUEUED), started=False, sha="c", sent_state=ReviewEntryState.QUEUED)
        Run.objects.filter(pk=gone.run_id).delete()
        ReviewEntry.objects.filter(pk=gone.pk).update(updated_at=timezone.now() - timedelta(minutes=11))

        with caplog.at_level(logging.WARNING, logger="daiv.sessions"):
            ReviewEntries().sweep()

        errors = [record for record in caplog.records if record.levelno == logging.ERROR]
        assert len(errors) == 1
        assert f"[{late.pk}, {gone.pk}]" in errors[0].getMessage()

    def test_an_entry_another_running_review_holds_open_is_no_error(self, platform, caplog):
        _entry(
            _ended(RunStatus.FAILED, ago=timedelta(minutes=11)), sha="head1", sent_state=ReviewEntryState.IN_PROGRESS
        )
        _entry(_run(), sha="head1", sent_state=ReviewEntryState.IN_PROGRESS)

        with caplog.at_level(logging.WARNING, logger="daiv.sessions"):
            ReviewEntries().sweep()

        assert platform.sent == []
        assert not [record for record in caplog.records if record.levelno == logging.ERROR]


@pytest.mark.django_db
class TestCarryingAReviewOn:
    def _next_run(self, run: Run) -> Run:
        return Run.objects.create(
            session=run.session, trigger_type=SessionOrigin.API_JOB, repo_id=REPO, status=RunStatus.READY
        )

    def test_the_run_answering_a_reviews_question_reviews_again(self):
        asked = _ended(RunStatus.WAITING_INPUT)
        _entry(asked, sha="head1", sent_state=ReviewEntryState.FINISHED)
        answer = self._next_run(asked)

        ReviewEntries.resume(answer)

        entry = ReviewEntry.objects.get(run=answer)
        assert (entry.repo_id, entry.merge_request_iid, entry.sha, entry.sent_state) == (
            REPO, 7, "", ReviewEntryState.UNSENT,
        )  # fmt: skip

    def test_a_run_after_a_review_that_asked_nothing_is_no_review(self):
        done = _ended(RunStatus.SUCCESSFUL)
        _entry(done, sha="head1", sent_state=ReviewEntryState.FINISHED)
        follow_up = self._next_run(done)

        ReviewEntries.resume(follow_up)

        assert not ReviewEntry.objects.filter(run=follow_up).exists()

    def test_a_requeued_run_takes_over_the_stopped_runs_open_entry(self):
        stopped = _run()
        entry = _entry(stopped, sha="head1", sent_state=ReviewEntryState.IN_PROGRESS, platform_id=42)
        requeued = self._next_run(stopped)

        ReviewEntries.carry_over(Run.objects.filter(pk=stopped.pk), requeued)

        entry.refresh_from_db()
        assert (entry.run_id, entry.started_at, entry.sent_state) == (
            requeued.pk, None, ReviewEntryState.IN_PROGRESS,
        )  # fmt: skip
