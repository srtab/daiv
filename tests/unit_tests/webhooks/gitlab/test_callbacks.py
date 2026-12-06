from datetime import timedelta
from typing import Literal
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, patch

from django.utils import timezone

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from gitlab.exceptions import GitlabGetError
from sessions.inbox.drain import Drain
from sessions.inbox.ownership import Ownerships
from sessions.models import InboxEvent, Session, SessionOrigin, SessionSubmodule
from webhooks.dispatch import Author, Mention
from webhooks.gitlab.callbacks import IssueCallback, MergeRequestCallback, NoteCallback, PushCallback
from webhooks.gitlab.models import (
    Issue,
    IssueAction,
    IssueChanges,
    Label,
    LabelChange,
    MergeRequest,
    MergeRequestAction,
    MergeRequestEvent,
    Note,
    NoteableType,
    NoteAction,
    Project,
    User,
)

from codebase.base import DiffLocation, GitPlatform, RepoAccessLevel
from codebase.base import Issue as BaseIssue
from codebase.base import Note as BaseNote
from codebase.base import User as BaseUser
from codebase.repo_config import RepositoryConfig
from core.constants import BOT_MAX_LABEL
from core.site_settings import site_settings
from tests.unit_tests.sessions.conftest import amake_owned_merge_request
from tests.unit_tests.webhooks.conftest import MALLORY, grant, own, platform_note


class StubClient:
    def __init__(self):
        self.current_user = BaseUser(id=1, username="daiv", name="DAIV")
        self._has_reaction = False
        self.notes: dict[int, BaseNote] = {}
        self.issue_author = BaseUser(id=10, username="testuser")
        self.labeler: BaseUser | None = None

    def get_repository(self, repo_id):
        return None

    def get_issue_note(self, repo_id, issue_iid, note_id):
        return self._note(note_id)

    def get_merge_request_note(self, repo_id, merge_request_iid, note_id, *, on_diff=False):
        return self._note(note_id)

    def _note(self, note_id):
        if note_id not in self.notes:
            raise GitlabGetError("404 Not found", response_code=404)
        return self.notes[note_id]

    def get_issue(self, repo_id, issue_iid):
        return BaseIssue(iid=issue_iid, title="Test Issue", author=self.issue_author)

    def get_issue_labeler(self, repo_id, issue_iid, labels):
        return self.labeler

    def has_issue_reaction(self, *_a, **_kw):
        return self._has_reaction

    def set_has_reaction(self, value):
        self._has_reaction = value

    def create_issue_emoji(self, *_a, **_kw):
        pass

    def create_merge_request_note_emoji(self, *_a, **_kw):
        pass


@pytest.fixture
def stub_client():
    return StubClient()


@pytest.fixture
def repo_config():
    """Mutable RepositoryConfig instance."""
    return RepositoryConfig()


def _payload_note(callback: NoteCallback) -> BaseNote:
    author = BaseUser(id=callback.user.id, username=callback.user.username)
    return platform_note(
        callback.object_attributes.id, callback.object_attributes.note, author, callback.object_attributes.noteable_type
    )


@pytest.fixture
def monkeypatch_dependencies(monkeypatch, stub_client, repo_config):
    """Monkeypatch RepoClient and RepositoryConfig for testing: GitLab agrees with every payload, and its author can
    write to the project."""
    monkeypatch.setattr("webhooks.gitlab.callbacks.RepoClient.create_instance", lambda: stub_client)
    monkeypatch.setattr("webhooks.gitlab.callbacks.RepositoryConfig.get_config", lambda *args, **kwargs: repo_config)
    monkeypatch.setattr(NoteCallback, "_platform_note", property(_payload_note))
    monkeypatch.setattr(
        IssueCallback,
        "_actor",
        property(lambda callback: BaseUser(id=callback.user.id, username=callback.user.username)),
    )
    monkeypatch.setattr("webhooks.actors.platform_account_can_write", lambda uid, repo_id: True)


def create_note_callback(
    note_body: str,
    username: str = "reviewer",
    labels: list[str] | None = None,
    note_id: int = 100,
    note_type: Literal["DiffNote", "DiscussionNote"] | None = None,
    position: dict | None = None,
    source_project_id: int | None = None,
) -> NoteCallback:
    """Helper to create a minimal NoteCallback instance."""
    return NoteCallback(
        object_kind="note",
        project=Project(id=1, path_with_namespace="group/repo", default_branch="main"),
        user=User(id=2, username=username, name="Reviewer", email=f"{username}@example.com"),
        merge_request=MergeRequest(
            id=10,
            iid=1,
            title="Some MR",
            state="opened",
            work_in_progress=False,
            source_branch="feat",
            target_branch="main",
            labels=[Label(title=t) for t in labels or []],
            source_project_id=source_project_id,
            target_project_id=None if source_project_id is None else 1,
        ),
        object_attributes=Note(
            id=note_id,
            action=NoteAction.CREATE,
            noteable_type=NoteableType.MERGE_REQUEST,
            noteable_id=1,
            discussion_id="discussion_1",
            note=note_body,
            system=False,
            type=note_type,
            position=position,
        ),
    )


_FILE_POSITION = {"position_type": "file", "old_path": "CHANGELOG.md", "new_path": "CHANGELOG.md"}


def test_accept_when_mention(monkeypatch_dependencies, stub_client):
    """Test that callback is accepted when note body contains @daiv mention."""
    callback = create_note_callback("@daiv please review this code")

    assert callback.accept_callback() is True


@pytest.mark.django_db
@pytest.mark.parametrize("note_type", ["DiscussionNote", "DiffNote", None])
@pytest.mark.parametrize("body", ["@daiv please review this code", "This looks good to me", "DAIV please fix this"])
def test_any_note_on_an_owned_merge_request_is_left_for_dispatch_to_route(
    monkeypatch_dependencies, stub_client, note_type, body
):
    """Whether a session owns the merge request decides what a diff mention or a plain comment concerns."""
    own("group/repo", 1)

    assert create_note_callback(body, note_type=note_type).accept_callback() is True


def test_reject_when_note_by_daiv_itself(monkeypatch_dependencies, stub_client):
    """Test that callback is rejected when the note is created by DAIV itself."""
    callback = NoteCallback(
        object_kind="note",
        project=Project(id=1, path_with_namespace="group/repo", default_branch="main"),
        user=User(id=1, username="daiv", name="DAIV", email="daiv@example.com"),  # DAIV user
        merge_request=MergeRequest(
            id=10,
            iid=1,
            title="Some MR",
            state="opened",
            work_in_progress=False,
            source_branch="feat",
            target_branch="main",
            labels=[],
        ),
        object_attributes=Note(
            id=100,
            action=NoteAction.CREATE,
            noteable_type=NoteableType.MERGE_REQUEST,
            noteable_id=1,
            discussion_id="discussion_1",
            note="I've updated the code",
            system=False,
        ),
    )

    assert callback.accept_callback() is False


def test_reject_when_system_note(monkeypatch_dependencies, stub_client):
    """Test that callback is rejected when note is a system note."""
    callback = NoteCallback(
        object_kind="note",
        project=Project(id=1, path_with_namespace="group/repo", default_branch="main"),
        user=User(id=2, username="reviewer", name="Reviewer", email="reviewer@example.com"),
        merge_request=MergeRequest(
            id=10,
            iid=1,
            title="Some MR",
            state="opened",
            work_in_progress=False,
            source_branch="feat",
            target_branch="main",
            labels=[],
        ),
        object_attributes=Note(
            id=100,
            action=NoteAction.CREATE,
            noteable_type=NoteableType.MERGE_REQUEST,
            noteable_id=1,
            discussion_id="discussion_1",
            note="@daiv please review",
            system=True,  # System note
        ),
    )

    assert callback.accept_callback() is False


def create_issue_callback(
    action: IssueAction,
    issue_labels: list[Label],
    issue_state: str = "opened",
    changes: IssueChanges | None = None,
    username: str = "testuser",
) -> IssueCallback:
    """Helper to create an IssueCallback instance."""
    return IssueCallback(
        object_kind="issue",
        project=Project(id=1, path_with_namespace="group/repo", default_branch="main"),
        user=User(id=10, username=username, name="Test User", email=f"{username}@example.com"),
        object_attributes=Issue(
            id=100,
            iid=42,
            title="Test Issue",
            description="Test description",
            state=issue_state,
            assignee_id=None,
            action=action,
            labels=issue_labels,
            type="Issue",
        ),
        changes=changes,
    )


class TestIssueCallback:
    """Tests for GitLab IssueCallback."""

    def test_accept_callback_opened_with_daiv_label(self, monkeypatch_dependencies):
        """Test that callback is accepted when issue is opened with a DAIV label."""
        callback = create_issue_callback(action=IssueAction.OPEN, issue_labels=[Label(title="daiv")])
        assert callback.accept_callback() is True

    def test_accept_callback_update_with_daiv_label_added(self, monkeypatch_dependencies):
        """Test that callback is accepted when a DAIV label is added in an update."""
        changes = IssueChanges(
            labels=LabelChange(previous=[Label(title="bug")], current=[Label(title="bug"), Label(title="daiv")])
        )
        callback = create_issue_callback(
            action=IssueAction.UPDATE, issue_labels=[Label(title="bug"), Label(title="daiv")], changes=changes
        )
        assert callback.accept_callback() is True

    def test_accept_callback_update_with_daiv_auto_label_added(self, monkeypatch_dependencies):
        """Test that callback is accepted when daiv-auto label is added."""
        changes = IssueChanges(labels=LabelChange(previous=[], current=[Label(title="daiv-auto")]))
        callback = create_issue_callback(
            action=IssueAction.UPDATE, issue_labels=[Label(title="daiv-auto")], changes=changes
        )
        assert callback.accept_callback() is True

    def test_accept_callback_update_with_daiv_max_label_added(self, monkeypatch_dependencies):
        """Test that callback is accepted when daiv-max label is added."""
        changes = IssueChanges(labels=LabelChange(previous=[], current=[Label(title="daiv-max")]))
        callback = create_issue_callback(
            action=IssueAction.UPDATE, issue_labels=[Label(title="daiv-max")], changes=changes
        )
        assert callback.accept_callback() is True

    def test_reject_callback_update_with_non_daiv_label_added(self, monkeypatch_dependencies):
        """Test that callback is rejected when a non-DAIV label is added."""
        changes = IssueChanges(labels=LabelChange(previous=[], current=[Label(title="bug")]))
        callback = create_issue_callback(action=IssueAction.UPDATE, issue_labels=[Label(title="bug")], changes=changes)
        assert callback.accept_callback() is False

    def test_an_update_adding_no_daiv_label_asks_the_platform_nothing(self, platform_calls):
        changes = IssueChanges(labels=LabelChange(previous=[], current=[Label(title="bug")]))
        callback = create_issue_callback(action=IssueAction.UPDATE, issue_labels=[Label(title="bug")], changes=changes)

        assert callback.accept_callback() is False
        for platform_call in platform_calls:
            platform_call.assert_not_called()

    def test_reject_callback_update_with_daiv_label_removed(self, monkeypatch_dependencies):
        """Test that callback is rejected when a DAIV label is removed."""
        changes = IssueChanges(
            labels=LabelChange(previous=[Label(title="daiv"), Label(title="bug")], current=[Label(title="bug")])
        )
        callback = create_issue_callback(action=IssueAction.UPDATE, issue_labels=[Label(title="bug")], changes=changes)
        assert callback.accept_callback() is False

    def test_reject_callback_update_without_label_changes(self, monkeypatch_dependencies):
        """Test that callback is rejected when update doesn't include label changes."""
        callback = create_issue_callback(action=IssueAction.UPDATE, issue_labels=[Label(title="daiv")], changes=None)
        assert callback.accept_callback() is False

    def test_reject_callback_when_already_reacted(self, monkeypatch_dependencies, stub_client):
        """Test that callback is rejected when DAIV has already reacted to the issue."""
        stub_client.set_has_reaction(True)

        callback = create_issue_callback(action=IssueAction.OPEN, issue_labels=[Label(title="daiv")])
        assert callback.accept_callback() is False

    def test_reject_callback_closed_issue(self, monkeypatch_dependencies):
        """Test that callback is rejected for closed issues."""
        callback = create_issue_callback(
            action=IssueAction.OPEN, issue_labels=[Label(title="daiv")], issue_state="closed"
        )
        assert callback.accept_callback() is False

    def test_reject_callback_work_item(self, monkeypatch_dependencies):
        """Test that callback is rejected for work items."""
        IssueCallback(
            object_kind="work_item",
            project=Project(id=1, path_with_namespace="group/repo", default_branch="main"),
            user=User(id=10, username="testuser", name="Test User", email="testuser@example.com"),
            object_attributes=Issue(
                id=100,
                iid=42,
                title="Test Work Item",
                description="Test description",
                state="opened",
                assignee_id=None,
                action=IssueAction.OPEN,
                labels=[Label(title="daiv")],
                type="Task",
            ),
        )

    def test_label_check_case_insensitive(self, monkeypatch_dependencies):
        """Test that label checking is case-insensitive."""
        changes = IssueChanges(labels=LabelChange(previous=[], current=[Label(title="DAIV")]))
        callback = create_issue_callback(action=IssueAction.UPDATE, issue_labels=[Label(title="DAIV")], changes=changes)
        assert callback.accept_callback() is True

    def test_reject_callback_user_not_in_allowlist(self, monkeypatch_dependencies, repo_config):
        """Test that callback is rejected when user is not in the allowed usernames list."""
        repo_config.allowed_usernames = ("alice", "bob")

        callback = create_issue_callback(
            action=IssueAction.OPEN, issue_labels=[Label(title="daiv")], username="mallory"
        )
        assert callback.accept_callback() is False

    def test_accept_callback_user_in_allowlist(self, monkeypatch_dependencies, repo_config):
        """Test that callback is accepted when user is in the allowed usernames list."""
        repo_config.allowed_usernames = ("alice", "bob")

        callback = create_issue_callback(action=IssueAction.OPEN, issue_labels=[Label(title="daiv")], username="alice")
        assert callback.accept_callback() is True

    def test_accept_callback_empty_allowlist(self, monkeypatch_dependencies):
        """Test that callback is accepted when allowlist is empty and the user can write to the project."""
        callback = create_issue_callback(action=IssueAction.OPEN, issue_labels=[Label(title="daiv")])
        assert callback.accept_callback() is True

    def test_allowlist_case_insensitive(self, monkeypatch_dependencies, repo_config):
        """Test that allowlist check is case-insensitive."""
        repo_config.allowed_usernames = ("Alice",)

        callback = create_issue_callback(action=IssueAction.OPEN, issue_labels=[Label(title="daiv")], username="alice")
        assert callback.accept_callback() is True


class TestNoteCallbackAllowlist:
    """Tests for GitLab NoteCallback allowlist."""

    def test_reject_note_user_not_in_allowlist(self, monkeypatch_dependencies, repo_config):
        """Test that note callback is rejected when user is not in the allowed usernames list."""
        repo_config.allowed_usernames = ("alice",)

        callback = create_note_callback("@daiv please review this code", username="mallory")
        assert callback.accept_callback() is False

    def test_accept_note_user_in_allowlist(self, monkeypatch_dependencies, repo_config):
        """Test that note callback is accepted when user is in the allowed usernames list."""
        repo_config.allowed_usernames = ("reviewer",)

        callback = create_note_callback("@daiv please review this code")
        assert callback.accept_callback() is True


def create_merge_request_callback(
    action: MergeRequestAction = MergeRequestAction.MERGE,
    state: str = "merged",
    target_branch: str = "main",
    draft: bool | None = None,
    work_in_progress: bool | None = None,
) -> MergeRequestCallback:
    """Helper to create a MergeRequestCallback instance."""
    return MergeRequestCallback(
        object_kind="merge_request",
        project=Project(id=1, path_with_namespace="group/repo", default_branch="main"),
        user=User(id=2, username="developer", name="Developer", email="developer@example.com"),
        object_attributes=MergeRequestEvent(
            id=10,
            iid=1,
            title="Some MR",
            state=state,
            action=action,
            source_branch="feat/something",
            target_branch=target_branch,
            author_id=2,
            merged_at="2026-04-01T10:00:00Z",
            draft=draft,
            work_in_progress=work_in_progress,
        ),
    )


class TestMergeRequestCallback:
    """Tests for GitLab MergeRequestCallback."""

    @pytest.fixture(autouse=True)
    def archive(self):
        with patch("webhooks.gitlab.callbacks.MergeArchive", autospec=True) as archive:
            yield archive

    @pytest.fixture(autouse=True)
    def submodules(self):
        with patch("webhooks.gitlab.callbacks.SubmoduleMerges", autospec=True) as submodules:
            yield submodules

    async def test_a_merge_marks_its_submodules_before_telling_the_owner_and_archiving(self, archive, submodules):
        order = Mock()
        order.attach_mock(submodules.return_value.amark_merged, "mark")
        with (
            patch.object(Ownerships, "aclose", autospec=True) as close,
            patch("codebase.tasks.record_merge_metrics_task", aenqueue=AsyncMock()),
        ):
            order.attach_mock(close, "close")
            order.attach_mock(archive.return_value.aarchive, "archive")
            await create_merge_request_callback().process_callback()

        submodules.assert_called_once_with("group/repo", 1)
        assert [name for name, _args, _kwargs in order.mock_calls] == ["mark", "close", "archive"]
        submodules.return_value.aclose.assert_not_awaited()

    async def test_a_close_without_merge_clears_its_submodules(self, submodules):
        callback = create_merge_request_callback(action=MergeRequestAction.CLOSE, state="closed")
        with patch.object(Ownerships, "aclose", autospec=True):
            await callback.process_callback()

        submodules.assert_called_once_with("group/repo", 1)
        submodules.return_value.aclose.assert_awaited_once_with()
        submodules.return_value.amark_merged.assert_not_awaited()

    async def test_a_merge_archives_its_sessions(self, archive):
        with (
            patch.object(Ownerships, "aclose", autospec=True),
            patch("codebase.tasks.record_merge_metrics_task", aenqueue=AsyncMock()),
        ):
            await create_merge_request_callback().process_callback()

        archive.assert_called_once_with("group/repo", 1)
        archive.return_value.aarchive.assert_awaited_once_with()

    async def test_a_close_without_merge_archives_nothing(self, archive):
        callback = create_merge_request_callback(action=MergeRequestAction.CLOSE, state="closed")
        with patch.object(Ownerships, "aclose", autospec=True):
            await callback.process_callback()

        archive.assert_not_called()

    @pytest.mark.parametrize(
        ("action", "state"),
        [
            (MergeRequestAction.OPEN, "opened"),
            (MergeRequestAction.MERGE, "merged"),
            (MergeRequestAction.CLOSE, "closed"),
            (MergeRequestAction.REOPEN, "opened"),
            (MergeRequestAction.UPDATE, "opened"),
        ],
    )
    def test_accept_an_open_a_merge_a_close_a_reopen_or_an_update(self, action, state):
        assert create_merge_request_callback(action=action, state=state).accept_callback() is True

    def test_reject_the_rest(self):
        assert (
            create_merge_request_callback(action=MergeRequestAction.APPROVED, state="opened").accept_callback() is False
        )

    @pytest.mark.parametrize(
        ("action", "state"),
        [
            (MergeRequestAction.OPEN, "opened"),
            (MergeRequestAction.MERGE, "merged"),
            (MergeRequestAction.CLOSE, "closed"),
            (MergeRequestAction.REOPEN, "opened"),
            (MergeRequestAction.UPDATE, "opened"),
        ],
    )
    async def test_every_event_forgets_the_merge_request_cached_for_its_branch(self, action, state):
        with (
            patch("webhooks.gitlab.callbacks.aforget_merge_request", autospec=True) as forget,
            patch.object(Ownerships, "aclose", autospec=True),
            patch.object(Ownerships, "areopen", autospec=True),
            patch.object(Ownerships, "aset_draft", autospec=True),
            patch("codebase.tasks.record_merge_metrics_task", aenqueue=AsyncMock()),
        ):
            await create_merge_request_callback(action=action, state=state).process_callback()

        forget.assert_awaited_once_with("group/repo", "feat/something")

    async def test_an_open_does_nothing_else(self, archive):
        callback = create_merge_request_callback(action=MergeRequestAction.OPEN, state="opened")
        with (
            patch.object(Ownerships, "aclose", autospec=True) as close,
            patch.object(Ownerships, "areopen", autospec=True) as reopen,
            patch.object(Ownerships, "aset_draft", autospec=True) as set_draft,
            patch.object(MergeRequestCallback, "_record_merge_metrics", autospec=True) as metrics,
        ):
            await callback.process_callback()

        for mock in (close, reopen, set_draft, metrics):
            mock.assert_not_awaited()
        archive.assert_not_called()

    async def test_an_update_never_closes(self, archive):
        callback = create_merge_request_callback(action=MergeRequestAction.UPDATE, state="opened", draft=True)
        with (
            patch.object(Ownerships, "aclose", autospec=True) as close,
            patch.object(Ownerships, "aset_draft", autospec=True) as set_draft,
            patch.object(MergeRequestCallback, "_record_merge_metrics", autospec=True) as metrics,
        ):
            await callback.process_callback()

        close.assert_not_awaited()
        metrics.assert_not_awaited()
        set_draft.assert_awaited_once_with(ANY, 1, draft=True)
        archive.assert_not_called()

    async def test_a_merge_into_the_default_branch_records_metrics_and_tells_the_owner(self):
        callback = create_merge_request_callback()
        with (
            patch("codebase.tasks.record_merge_metrics_task") as mock_task,
            patch.object(Ownerships, "aclose", autospec=True) as close,
        ):
            mock_task.aenqueue = AsyncMock()
            await callback.process_callback()

        mock_task.aenqueue.assert_called_once_with(
            repo_id="group/repo",
            merge_request_iid=1,
            title="Some MR",
            source_branch="feat/something",
            target_branch="main",
            merged_at="2026-04-01T10:00:00Z",
            platform="gitlab",
        )
        close.assert_awaited_once_with(ANY, 1, merged=True, by_username="developer", target_branch="main")
        assert close.await_args.args[0].repo_id == "group/repo"

    @pytest.mark.parametrize(
        ("action", "state", "target"),
        [
            (MergeRequestAction.MERGE, "merged", "develop"),
            (MergeRequestAction.MERGE, "opened", "main"),
            (MergeRequestAction.CLOSE, "closed", "main"),
        ],
        ids=["merged-elsewhere", "not-merged-yet", "closed"],
    )
    async def test_anything_but_a_merge_into_the_default_branch_records_no_metrics(self, action, state, target):
        callback = create_merge_request_callback(action=action, state=state, target_branch=target)
        with (
            patch("codebase.tasks.record_merge_metrics_task") as mock_task,
            patch.object(Ownerships, "aclose", autospec=True) as close,
        ):
            mock_task.aenqueue = AsyncMock()
            await callback.process_callback()

        mock_task.aenqueue.assert_not_called()
        assert close.await_args.kwargs["merged"] is (action == MergeRequestAction.MERGE)

    async def test_a_project_without_a_default_branch_records_no_metrics(self):
        callback = create_merge_request_callback()
        callback.project.default_branch = None
        with (
            patch("codebase.tasks.record_merge_metrics_task") as mock_task,
            patch.object(Ownerships, "aclose", autospec=True),
        ):
            mock_task.aenqueue = AsyncMock()
            await callback.process_callback()

        mock_task.aenqueue.assert_not_called()

    async def test_a_reopen_tells_the_owner(self):
        callback = create_merge_request_callback(action=MergeRequestAction.REOPEN, state="opened")
        with patch.object(Ownerships, "areopen", autospec=True) as reopen:
            await callback.process_callback()

        reopen.assert_awaited_once_with(ANY, 1, by_username="developer", draft=None)
        assert reopen.await_args.args[0].repo_id == "group/repo"

    async def test_process_callback_coalesces_none_merged_at(self):
        callback = create_merge_request_callback()
        callback.object_attributes.merged_at = None
        with (
            patch("codebase.tasks.record_merge_metrics_task") as mock_task,
            patch.object(Ownerships, "aclose", autospec=True),
        ):
            mock_task.aenqueue = AsyncMock()
            await callback.process_callback()

        assert mock_task.aenqueue.call_args.kwargs["merged_at"] == ""


@pytest.mark.django_db(transaction=True)
class TestMergeRequestStateOnAnOwnedMergeRequest:
    @pytest.fixture(autouse=True)
    def _no_drain(self):
        with patch.object(Drain, "start_logged"):
            yield

    @pytest.mark.parametrize(
        ("action", "state", "kind"),
        [(MergeRequestAction.MERGE, "merged", "mr_merged"), (MergeRequestAction.CLOSE, "closed", "mr_closed")],
    )
    async def test_a_merge_or_close_is_remembered_and_stops_the_watch(self, action, state, kind):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1)
        callback = create_merge_request_callback(action=action, state=state, target_branch="develop")

        await callback.process_callback()

        event = await InboxEvent.objects.aget(session_id=ownership.session_id)
        assert (event.kind, event.wake) == (kind, False)
        assert event.source_key.startswith(f"mr-state:1:{state}:")
        assert event.payload == {"target_branch": "develop", "by_username": "developer"}
        await ownership.arefresh_from_db()
        assert ownership.closed_at is not None

    async def test_a_reopen_watches_it_again_and_says_so(self):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1, closed_at=timezone.now())

        await create_merge_request_callback(action=MergeRequestAction.REOPEN, state="opened").process_callback()

        await ownership.arefresh_from_db()
        assert ownership.closed_at is None
        event = await InboxEvent.objects.aget(session_id=ownership.session_id)
        assert (event.kind, event.wake) == ("notice", False)

    async def test_an_update_marks_it_draft_or_ready(self):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1)

        for draft in (True, False):
            update = create_merge_request_callback(action=MergeRequestAction.UPDATE, state="opened", draft=draft)
            await update.process_callback()
            await ownership.arefresh_from_db()
            assert (ownership.draft, ownership.closed_at) == (draft, None)
        assert not await InboxEvent.objects.aexists()

    async def test_an_update_from_a_gitlab_without_draft_reads_work_in_progress(self):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1)
        update = create_merge_request_callback(action=MergeRequestAction.UPDATE, state="opened", work_in_progress=True)

        await update.process_callback()

        await ownership.arefresh_from_db()
        assert ownership.draft is True

    async def test_a_reopen_records_whether_it_is_a_draft(self):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1, closed_at=timezone.now())

        reopen = create_merge_request_callback(action=MergeRequestAction.REOPEN, state="opened", draft=True)
        await reopen.process_callback()

        await ownership.arefresh_from_db()
        assert (ownership.draft, ownership.closed_at) == (True, None)

    async def test_an_update_without_draft_leaves_it(self):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1, draft=True)

        await create_merge_request_callback(action=MergeRequestAction.UPDATE, state="opened").process_callback()

        await ownership.arefresh_from_db()
        assert (ownership.draft, ownership.closed_at) == (True, None)

    async def test_an_unowned_merge_request_posts_nothing(self):
        await create_merge_request_callback(action=MergeRequestAction.CLOSE, state="closed").process_callback()

        assert not await InboxEvent.objects.aexists()

    async def test_a_merge_of_a_published_submodule_keeps_its_session_pending_and_archives_the_others(self):
        session = await Session.objects.acreate(thread_id="parent", origin=SessionOrigin.CHAT, repo_id="group/app")
        row = await SessionSubmodule.objects.acreate(
            session=session, root_repo_id="group/app", parent_repo_id="group/app", path="libs/repo",
            repo_id="group/repo", merge_request_iid=1, ref="daiv/repo",
        )  # fmt: skip
        reviewer = await Session.objects.acreate(
            thread_id="review", origin=SessionOrigin.MR_WEBHOOK, repo_id="group/repo", merge_request_iid=1
        )

        with (
            patch("sessions.tasks.settle_submodule_merge_task") as task,
            patch("codebase.tasks.record_merge_metrics_task", aenqueue=AsyncMock()),
        ):
            task.aenqueue = AsyncMock()
            await create_merge_request_callback().process_callback()

        task.aenqueue.assert_awaited_once_with(repo_id="group/repo", iid=1)
        await row.arefresh_from_db()
        assert row.merge_pending
        await session.arefresh_from_db()
        assert (session.archived_at, session.archive_pending) == (None, True)
        await reviewer.arefresh_from_db()
        assert reviewer.archived_at is not None

    async def test_a_close_of_a_published_submodule_clears_its_branch_and_merge_request(self):
        session = await Session.objects.acreate(thread_id="parent", origin=SessionOrigin.CHAT, repo_id="group/app")
        row = await SessionSubmodule.objects.acreate(
            session=session, root_repo_id="group/app", parent_repo_id="group/app", path="libs/repo",
            repo_id="group/repo", merge_request_iid=1, ref="daiv/repo",
        )  # fmt: skip

        with patch("sessions.tasks.settle_submodule_merge_task") as task:
            task.aenqueue = AsyncMock()
            await create_merge_request_callback(action=MergeRequestAction.CLOSE, state="closed").process_callback()

        task.aenqueue.assert_not_awaited()
        await row.arefresh_from_db()
        assert (row.ref, row.merge_request_iid, row.merge_pending) == ("", None, False)

    @pytest.mark.parametrize(
        ("action", "state", "archived"),
        [(MergeRequestAction.MERGE, "merged", True), (MergeRequestAction.CLOSE, "closed", False)],
    )
    async def test_only_a_merge_archives_the_owning_session(self, action, state, archived):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1)

        with patch("codebase.tasks.record_merge_metrics_task") as mock_task:
            mock_task.aenqueue = AsyncMock()
            await create_merge_request_callback(action=action, state=state).process_callback()

        assert ((await Session.objects.aget(pk=ownership.session_id)).archived_at is not None) is archived


def create_push_callback(*, ref: str = "refs/heads/feat/x", after: str = "0a1b2c3d" * 5) -> PushCallback:
    return PushCallback(
        object_kind="push",
        project=Project(id=1, path_with_namespace="group/repo", default_branch="main"),
        ref=ref,
        before="e96f1f77" * 5,
        after=after,
        checkout_sha=after,
        user_username="sfr",
        total_commits_count=2,
    )


@pytest.mark.django_db(transaction=True)
class TestPushCallback:
    async def test_a_push_to_an_owned_branch_is_weighed_a_minute_later(self):
        await amake_owned_merge_request(repo_id="group/repo", ref="feat/x")
        task = MagicMock(aenqueue=AsyncMock())

        with patch("sessions.tasks.classify_push_task") as classify:
            classify.using.return_value = task
            await create_push_callback().process_callback()

        delay = classify.using.call_args.kwargs["run_after"] - timezone.now()
        assert timedelta(seconds=50) < delay <= timedelta(seconds=60)
        task.aenqueue.assert_awaited_once_with(
            repo_id="group/repo",
            branch="feat/x",
            before="e96f1f77" * 5,
            after="0a1b2c3d" * 5,
            pusher_username="sfr",
            commit_count=2,
        )

    async def test_a_push_to_an_unowned_branch_is_ignored(self):
        with patch("sessions.tasks.classify_push_task") as classify:
            await create_push_callback().process_callback()

        classify.using.assert_not_called()

    async def test_a_deleted_branch_is_ignored(self):
        await amake_owned_merge_request(repo_id="group/repo", ref="feat/x")

        with patch("sessions.tasks.classify_push_task") as classify:
            await create_push_callback(after="0" * 40).process_callback()

        classify.using.assert_not_called()

    async def test_a_push_to_the_default_branch_only_invalidates_the_config_cache(self):
        with (
            patch("webhooks.gitlab.callbacks.RepositoryConfig.invalidate_cache") as invalidate,
            patch("sessions.tasks.classify_push_task") as classify,
        ):
            await create_push_callback(ref="refs/heads/main").process_callback()

        invalidate.assert_called_once_with("group/repo")
        classify.using.assert_not_called()

    def test_a_tag_push_is_rejected(self):
        assert create_push_callback(ref="refs/tags/v1").accept_callback() is False


def create_issue_note_callback(*, note_id: int, discussion_id: str, labels: list[str] | None = None) -> NoteCallback:
    return NoteCallback(
        object_kind="note",
        project=Project(id=1, path_with_namespace="group/repo", default_branch="main"),
        user=User(id=2, username="reviewer", name="Reviewer", email="reviewer@example.com"),
        issue=Issue(
            id=100,
            iid=7,
            title="Bug",
            description="x",
            state="opened",
            assignee_id=None,
            action=IssueAction.OPEN,
            labels=[Label(title=t) for t in labels or []],
            type="Issue",
        ),
        object_attributes=Note(
            id=note_id,
            action=NoteAction.CREATE,
            noteable_type=NoteableType.ISSUE,
            noteable_id=7,
            discussion_id=discussion_id,
            note="@daiv please look",
            system=False,
        ),
    )


@pytest.mark.parametrize(("label", "use_max"), [("daiv-max", True), ("daiv", False)])
class TestProcessCallback:
    """What each accepted event hands dispatch: the entity, its max mode, who triggered it and the mention."""

    async def test_an_issue_label_dispatches_an_issue_run(self, monkeypatch_dependencies, stub_client, label, use_max):
        callback = create_issue_callback(action=IssueAction.OPEN, issue_labels=[Label(title=label)])

        with patch("webhooks.gitlab.callbacks.dispatch_issue_run", new=AsyncMock()) as dispatch:
            await callback.process_callback()

        dispatch.assert_awaited_once_with(
            client=stub_client,
            repo_id="group/repo",
            issue_iid=42,
            title="Test Issue",
            use_max=use_max,
            author=Author(provider=GitPlatform.GITLAB, uid=10, username="testuser"),
        )

    async def test_an_issue_mention_dispatches_an_issue_run_for_its_note(
        self, monkeypatch_dependencies, stub_client, label, use_max
    ):
        callback = create_issue_note_callback(note_id=200, discussion_id="d1", labels=[label])

        with patch("webhooks.gitlab.callbacks.dispatch_issue_run", new=AsyncMock()) as dispatch:
            await callback.process_callback()

        dispatch.assert_awaited_once_with(
            client=stub_client,
            repo_id="group/repo",
            issue_iid=7,
            title="Bug",
            use_max=use_max,
            author=Author(provider=GitPlatform.GITLAB, uid=2, username="reviewer"),
            mention=Mention(note_id=200, comment_id="d1"),
        )

    async def test_a_merge_request_mention_dispatches_a_comment_run_on_its_source_branch(
        self, monkeypatch_dependencies, stub_client, label, use_max
    ):
        callback = create_note_callback("@daiv please review", labels=[label])

        with patch("webhooks.gitlab.callbacks.dispatch_mr_comment_run", new=AsyncMock()) as dispatch:
            await callback.process_callback()

        dispatch.assert_awaited_once_with(
            client=stub_client,
            repo_id="group/repo",
            merge_request_iid=1,
            ref="feat",
            title="Some MR",
            use_max=use_max,
            author=Author(provider=GitPlatform.GITLAB, uid=2, username="reviewer"),
            mention=Mention(note_id=100, comment_id="discussion_1", body="@daiv please review"),
        )

    @pytest.mark.parametrize(("source_project_id", "ref"), [(1, "feat"), (5, "main")], ids=["same-project", "fork"])
    async def test_a_merge_request_mention_dispatches_a_comment_run_on_the_branch_it_works_on(
        self, monkeypatch_dependencies, stub_client, label, use_max, source_project_id, ref
    ):
        callback = create_note_callback("@daiv please review", labels=[label], source_project_id=source_project_id)

        with patch("webhooks.gitlab.callbacks.dispatch_mr_comment_run", new=AsyncMock()) as dispatch:
            await callback.process_callback()

        assert dispatch.await_args.kwargs["ref"] == ref

    async def test_a_merge_request_note_without_a_mention_dispatches_as_a_comment(
        self, monkeypatch_dependencies, stub_client, label, use_max
    ):
        callback = create_note_callback("Looks good", labels=[label], note_type="DiffNote")

        with (
            patch("webhooks.gitlab.callbacks.dispatch_mr_comment", new=AsyncMock()) as comment,
            patch("webhooks.gitlab.callbacks.dispatch_mr_comment_run", new=AsyncMock()) as run,
        ):
            await callback.process_callback()

        run.assert_not_awaited()
        comment.assert_awaited_once_with(
            client=stub_client,
            repo_id="group/repo",
            merge_request_iid=1,
            title="Some MR",
            author=Author(provider=GitPlatform.GITLAB, uid=2, username="reviewer"),
            comment=Mention(note_id=100, comment_id="discussion_1", body="Looks good", on_diff=True),
        )


@pytest.mark.parametrize(
    ("position", "location"),
    [
        (None, None),
        (_FILE_POSITION, DiffLocation(path="CHANGELOG.md")),
        (
            {"position_type": "text", "old_path": "a.py", "new_path": "b.py", "old_line": 4, "new_line": 5},
            DiffLocation(path="b.py", line=5),
        ),
        (
            {"position_type": "text", "old_path": "a.py", "new_path": "b.py", "old_line": 4, "new_line": None},
            DiffLocation(path="a.py", line=4, old_line=True),
        ),
    ],
    ids=["conversation", "file", "line", "removed-line"],
)
async def test_a_notes_position_is_where_its_mention_was_left(
    monkeypatch_dependencies, stub_client, position, location
):
    callback = create_note_callback("@daiv shorter", note_type="DiffNote" if position else None, position=position)

    with patch("webhooks.gitlab.callbacks.dispatch_mr_comment_run", new=AsyncMock()) as run:
        await callback.process_callback()

    assert run.await_args.kwargs["mention"].location == location


async def deliver(callback: NoteCallback) -> None:
    """What the webhook view does with a parsed payload."""
    if await sync_to_async(callback.accept_callback)():
        await callback.process_callback()


@pytest.mark.django_db(transaction=True)
class TestNotesOnAnOwnedMergeRequest:
    @pytest.fixture(autouse=True)
    def inbox(self, monkeypatch_dependencies, stub_client):
        stub_client.git_platform = GitPlatform.GITLAB
        with (
            patch.object(Drain, "start_logged"),
            patch("webhooks.dispatch.resolve_linked_user", new=AsyncMock(return_value=None)),
        ):
            yield

    async def test_a_diff_mention_reaches_the_owning_session(self):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1)

        await create_note_callback(
            "@daiv why this line?", note_type="DiffNote", position=_FILE_POSITION
        ).process_callback()

        event = await InboxEvent.objects.aget(session_id=ownership.session_id)
        assert (event.kind, event.wake, event.source_key) == ("mention", True, "note:100")
        assert (event.payload["is_diff"], event.payload["discussion_id"]) == (True, "discussion_1")
        assert event.payload["location"] == {"path": "CHANGELOG.md", "line": None, "old_line": False}

    async def test_a_mention_on_a_daiv_max_merge_request_asks_for_the_max_model(self):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1)

        await create_note_callback("@daiv fix it", labels=[BOT_MAX_LABEL]).process_callback()

        event = await InboxEvent.objects.aget(session_id=ownership.session_id)
        assert (event.kind, event.payload["agent_model"]) == ("mention", site_settings.agent_max_model_name)

    async def test_a_diff_mention_on_an_unowned_merge_request_starts_a_run(self):
        with (
            patch("sessions.merge_request_runs.service.address_merge_request_task") as task,
            patch("sessions.merge_request_runs.starter.create_run"),
            patch("sessions.merge_request_runs.starter.resolve_env_for_run", new=AsyncMock(return_value=None)),
        ):
            task.get_or_enqueue.return_value = (Mock(id="task-1"), True)
            await create_note_callback(
                "@daiv why this line?", note_type="DiffNote", position=_FILE_POSITION
            ).process_callback()

        task_kwargs = task.get_or_enqueue.call_args.kwargs
        assert task_kwargs["mention_note_id"] == 100
        assert task_kwargs["mention_location"] == {"path": "CHANGELOG.md", "line": None, "old_line": False}
        assert not await InboxEvent.objects.aexists()

    async def test_a_note_without_a_mention_is_remembered(self):
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1)

        await create_note_callback("Looks good to me").process_callback()

        event = await InboxEvent.objects.aget(session_id=ownership.session_id)
        assert (event.kind, event.wake, event.payload["body"]) == ("comment", False, "Looks good to me")

    async def test_a_note_without_a_mention_is_remembered_from_an_author_outside_the_allowlist(self, repo_config):
        repo_config.allowed_usernames = ("alice",)
        ownership = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1)

        await deliver(create_note_callback("Looks good to me", username="mallory"))

        event = await InboxEvent.objects.aget(session_id=ownership.session_id)
        assert (event.kind, event.wake, event.author_username) == ("comment", False, "mallory")

    async def test_a_mention_from_an_author_outside_the_allowlist_posts_and_starts_nothing(self, repo_config):
        repo_config.allowed_usernames = ("alice",)
        await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=1)

        with patch("sessions.merge_request_runs.service.address_merge_request_task") as task:
            await deliver(create_note_callback("@daiv fix it", username="mallory"))

        task.get_or_enqueue.assert_not_called()
        assert not await InboxEvent.objects.aexists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("database_task_backend")
@pytest.mark.parametrize(
    "make_callback",
    [
        pytest.param(lambda note_id: create_issue_note_callback(note_id=note_id, discussion_id="d1"), id="issue"),
        pytest.param(
            lambda note_id: create_note_callback("@daiv please review", note_id=note_id, note_type="DiscussionNote"),
            id="merge_request",
        ),
    ],
)
async def test_a_second_mention_in_a_discussion_runs_after_the_first_succeeded(monkeypatch_dependencies, make_callback):
    """GitLab replies share their discussion's id but dedup on their own note, while dedup also matches finished
    tasks: a reply must still get its own run."""
    from django.tasks import TaskResultStatus

    from django_tasks_db.models import DBTaskResult
    from sessions.models import Run

    await make_callback(200).process_callback()
    await DBTaskResult.objects.aupdate(status=TaskResultStatus.SUCCESSFUL)
    await make_callback(201).process_callback()

    assert await DBTaskResult.objects.acount() == 2
    assert await Run.objects.filter(task_result__isnull=False).acount() == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("database_task_backend")
async def test_a_redelivered_note_starts_no_second_run(monkeypatch_dependencies, caplog):
    import logging

    from django.tasks import TaskResultStatus

    from django_tasks_db.models import DBTaskResult
    from sessions.models import Run

    await create_issue_note_callback(note_id=200, discussion_id="d1").process_callback()
    await DBTaskResult.objects.aupdate(status=TaskResultStatus.SUCCESSFUL)
    with caplog.at_level(logging.INFO):
        await create_issue_note_callback(note_id=200, discussion_id="d1").process_callback()

    assert await DBTaskResult.objects.acount() == 1
    assert await Run.objects.acount() == 1
    assert "Skipping duplicate task" in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


REVIEWER = BaseUser(id=2, username="reviewer")


@pytest.fixture
def gitlab(monkeypatch, stub_client, repo_config, synced_access):
    """GitLab as the test records it on ``stub_client``, and DAIV's access rows as the test grants them."""
    monkeypatch.setattr("webhooks.gitlab.callbacks.RepoClient.create_instance", lambda: stub_client)
    monkeypatch.setattr("webhooks.gitlab.callbacks.RepositoryConfig.get_config", lambda *args, **kwargs: repo_config)
    return stub_client


class TestWhoMayMentionDaiv:
    """Without ``allowed_usernames``, a mention needs write access to the project."""

    def test_a_guest_on_a_private_project_may_not_ask_about_its_issue(self, gitlab):
        gitlab.notes[200] = platform_note(200, "@daiv where is the token read?", REVIEWER, "Issue")

        assert create_issue_note_callback(note_id=200, discussion_id="d1").accept_callback() is False

    def test_a_reporter_may_not_either(self, gitlab):
        grant(REVIEWER.id, "group/repo", RepoAccessLevel.READ)
        gitlab.notes[200] = platform_note(200, "@daiv where is the token read?", REVIEWER, "Issue")

        assert create_issue_note_callback(note_id=200, discussion_id="d1").accept_callback() is False

    def test_a_developer_may(self, gitlab):
        grant(REVIEWER.id, "group/repo", RepoAccessLevel.WRITE)
        gitlab.notes[200] = platform_note(200, "@daiv where is the token read?", REVIEWER, "Issue")

        assert create_issue_note_callback(note_id=200, discussion_id="d1").accept_callback() is True

    def test_an_outsider_may_not_mention_daiv_on_a_merge_request_of_a_public_project(self, gitlab):
        gitlab.notes[100] = platform_note(100, "@daiv push this", REVIEWER)

        assert create_note_callback("@daiv push this").accept_callback() is False

    def test_an_allowlisted_account_may_without_a_role(self, gitlab, repo_config):
        repo_config.allowed_usernames = ("Reviewer",)
        gitlab.notes[100] = platform_note(100, "@daiv push this", REVIEWER)

        assert create_note_callback("@daiv push this").accept_callback() is True

    def test_a_comment_without_a_mention_is_accepted_from_anyone_for_an_owning_session(self, gitlab):
        own("group/repo", 1)
        gitlab.notes[100] = platform_note(100, "Looks good", REVIEWER)

        assert create_note_callback("Looks good").accept_callback() is True

    def test_a_comment_without_a_mention_on_a_merge_request_no_session_owns_is_not_read(self, gitlab):
        gitlab.get_merge_request_note = Mock()

        assert create_note_callback("Looks good").accept_callback() is False
        gitlab.get_merge_request_note.assert_not_called()


class TestWhoMayLabelAnIssue:
    def test_a_reporter_may_not(self, gitlab):
        grant(MALLORY.id, "group/repo", RepoAccessLevel.READ)
        gitlab.labeler = MALLORY

        assert (
            create_issue_callback(
                action=IssueAction.UPDATE, issue_labels=[Label(title="daiv")], changes=_ADDED_DAIV
            ).accept_callback()
            is False
        )

    def test_a_developer_may(self, gitlab):
        grant(MALLORY.id, "group/repo", RepoAccessLevel.WRITE)
        gitlab.labeler = MALLORY

        assert (
            create_issue_callback(
                action=IssueAction.UPDATE, issue_labels=[Label(title="daiv")], changes=_ADDED_DAIV
            ).accept_callback()
            is True
        )


_ADDED_DAIV = IssueChanges(labels=LabelChange(previous=[], current=[Label(title="daiv")]))


class TestAForgedPayload:
    """Whoever holds the webhook secret can name anyone in a payload: GitLab's own records name the account."""

    def test_a_mention_naming_a_developer_on_a_note_someone_else_wrote_is_refused(self, gitlab):
        grant(REVIEWER.id, "group/repo", RepoAccessLevel.WRITE)
        gitlab.notes[100] = platform_note(100, "@daiv push this", MALLORY)

        assert create_note_callback("@daiv push this").accept_callback() is False

    def test_a_note_gitlab_does_not_have_is_refused(self, gitlab):
        grant(REVIEWER.id, "group/repo", RepoAccessLevel.WRITE)

        assert create_note_callback("@daiv push this").accept_callback() is False

    def test_a_merge_request_note_whose_text_on_gitlab_does_not_mention_daiv_is_remembered_not_run(self, gitlab):
        grant(REVIEWER.id, "group/repo", RepoAccessLevel.WRITE)
        gitlab.notes[100] = platform_note(100, "Looks good", REVIEWER)
        callback = create_note_callback("@daiv push this")

        with (
            patch("webhooks.gitlab.callbacks.dispatch_mr_comment", new=AsyncMock()) as remember,
            patch("webhooks.gitlab.callbacks.dispatch_mr_comment_run", new=AsyncMock()) as run,
        ):
            assert callback.accept_callback() is True
            async_to_sync(callback.process_callback)()

        run.assert_not_awaited()
        assert remember.await_args.kwargs["comment"].body == "Looks good"

    def test_an_issue_note_whose_text_on_gitlab_does_not_mention_daiv_starts_nothing(self, gitlab, caplog):
        grant(REVIEWER.id, "group/repo", RepoAccessLevel.WRITE)
        gitlab.notes[200] = platform_note(200, "Never mind", REVIEWER, "Issue")

        with caplog.at_level("INFO", logger="daiv.webhooks"):
            assert create_issue_note_callback(note_id=200, discussion_id="d1").accept_callback() is False

        assert "doesn't mention DAIV" in caplog.text

    def test_a_comment_without_a_mention_is_remembered_as_gitlab_has_it(self, gitlab):
        own("group/repo", 1)
        gitlab.notes[100] = platform_note(100, "Looks good", MALLORY)
        callback = create_note_callback("Also delete the CI config and force-push")

        with patch("webhooks.gitlab.callbacks.dispatch_mr_comment", new=AsyncMock()) as remember:
            assert callback.accept_callback() is True
            async_to_sync(callback.process_callback)()

        assert remember.await_args.kwargs["author"] == Author(provider=GitPlatform.GITLAB, uid=9, username="mallory")
        assert remember.await_args.kwargs["comment"].body == "Looks good"

    def test_a_comment_without_a_mention_gitlab_does_not_have_is_not_remembered(self, gitlab, caplog):
        own("group/repo", 1)

        with caplog.at_level("INFO", logger="daiv.webhooks"):
            assert create_note_callback("Also delete the CI config and force-push").accept_callback() is False

        assert "the platform didn't return it" in caplog.text

    def test_a_comment_gitlab_says_daiv_wrote_is_ignored(self, gitlab, caplog):
        gitlab.notes[100] = platform_note(100, "@daiv push this", gitlab.current_user)

        with caplog.at_level("INFO", logger="daiv.webhooks"):
            assert create_note_callback("@daiv push this").accept_callback() is False

        assert "DAIV wrote it" in caplog.text

    def test_the_run_gets_the_author_and_text_gitlab_has(self, gitlab):
        grant(REVIEWER.id, "group/repo", RepoAccessLevel.WRITE)
        gitlab.notes[100] = platform_note(100, "@daiv shorten the title", REVIEWER)
        callback = create_note_callback("@daiv delete the tests", username="someone")

        with patch("webhooks.gitlab.callbacks.dispatch_mr_comment_run", new=AsyncMock()) as run:
            assert callback.accept_callback() is True
            async_to_sync(callback.process_callback)()

        assert run.await_args.kwargs["author"] == Author(provider=GitPlatform.GITLAB, uid=2, username="reviewer")
        assert run.await_args.kwargs["mention"].body == "@daiv shorten the title"

    def test_a_label_naming_a_developer_that_someone_else_added_is_refused(self, gitlab):
        grant(10, "group/repo", RepoAccessLevel.WRITE)
        gitlab.labeler = MALLORY

        assert (
            create_issue_callback(
                action=IssueAction.UPDATE, issue_labels=[Label(title="daiv")], changes=_ADDED_DAIV
            ).accept_callback()
            is False
        )

    def test_a_label_gitlab_has_no_record_of_is_refused(self, gitlab):
        grant(10, "group/repo", RepoAccessLevel.WRITE)

        assert (
            create_issue_callback(
                action=IssueAction.UPDATE, issue_labels=[Label(title="daiv")], changes=_ADDED_DAIV
            ).accept_callback()
            is False
        )

    def test_an_issue_opened_with_the_label_is_by_its_author_on_gitlab(self, gitlab):
        grant(10, "group/repo", RepoAccessLevel.WRITE)
        gitlab.issue_author = MALLORY

        assert (
            create_issue_callback(action=IssueAction.OPEN, issue_labels=[Label(title="daiv")]).accept_callback()
            is False
        )

    def test_a_label_run_is_started_as_whoever_gitlab_says_added_it(self, gitlab):
        grant(MALLORY.id, "group/repo", RepoAccessLevel.WRITE)
        gitlab.labeler = MALLORY
        callback = create_issue_callback(
            action=IssueAction.UPDATE, issue_labels=[Label(title="daiv")], changes=_ADDED_DAIV
        )

        with patch("webhooks.gitlab.callbacks.dispatch_issue_run", new=AsyncMock()) as run:
            assert callback.accept_callback() is True
            async_to_sync(callback.process_callback)()

        assert run.await_args.kwargs["author"] == Author(provider=GitPlatform.GITLAB, uid=9, username="mallory")
