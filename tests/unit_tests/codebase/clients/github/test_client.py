import logging
from datetime import UTC, datetime
from unittest.mock import Mock, call, patch

import pytest
import requests
from git import GitCommandError
from github import Consts
from github.GithubException import GithubException, UnknownObjectException
from github.IssueComment import IssueComment
from github.NamedUser import NamedUser
from github.PullRequestComment import PullRequestComment
from github.Repository import Repository as GhRepository

from codebase.base import GitPlatform, MergeRequestCommit, Repository, ReviewCheck, ReviewCheckState, User
from codebase.clients.base import CommentThread, Emoji, GitAuthEnv
from codebase.clients.github.client import GitHubClient
from codebase.exceptions import CloneRefNotFoundError, ReviewCheckRefused


class TestGitHubClient:
    """Tests for GitHubClient."""

    @pytest.fixture
    def github_client(self):
        """Create a GitHubClient instance with mocked dependencies."""
        integration = Mock()
        mock_installation = Mock()
        mock_github = Mock()

        mock_installation.permissions = {"contents": "write"}
        mock_installation.get_github_for_installation.return_value = mock_github
        integration.get_app_installation.return_value = mock_installation

        client = GitHubClient(integration=integration, installation_id=67890)
        yield client

    @staticmethod
    def _event(event_id: int, kind: str, label: str | None, login: str, uid: int) -> Mock:
        event = Mock(id=event_id, event=kind, actor=Mock(id=uid, login=login))
        event.actor.name = login.title()
        if label is None:
            event.label = None
        else:
            event.label = Mock()
            event.label.name = label
        return event

    def test_the_labeler_is_whoever_last_added_one_of_the_labels(self, github_client):
        repo = github_client.client.get_repo.return_value
        repo.get_issue.return_value.get_events.return_value.reversed = [
            self._event(6, "closed", None, "erin", 7),
            self._event(5, "unlabeled", "daiv", "bob", 2),
            self._event(4, "labeled", "bug", "dan", 6),
            self._event(3, "labeled", "daiv", "carol", 5),
            self._event(1, "labeled", "DAIV", "bob", 2),
        ]

        labeler = github_client.get_issue_labeler("owner/repo", 7, ["daiv", "daiv-max"])

        repo.get_issue.assert_called_once_with(7)
        assert (labeler.id, labeler.username) == (5, "carol")

    def test_an_issue_no_one_added_the_labels_to_has_no_labeler(self, github_client):
        repo = github_client.client.get_repo.return_value
        repo.get_issue.return_value.get_events.return_value.reversed = [self._event(1, "labeled", "bug", "dan", 6)]

        assert github_client.get_issue_labeler("owner/repo", 7, ["daiv"]) is None

    def test_set_repository_webhooks_subscribes_to_review_comments(self, github_client):
        repo = github_client.client.get_repo.return_value
        repo.get_hooks.return_value = []

        github_client.set_repository_webhooks("owner/repo", "https://daiv.example/hook")

        events = repo.create_hook.call_args.args[2]
        assert "pull_request_review_comment" in events

    def test_list_repositories_carries_pushed_at(self, github_client):
        pushed_at = datetime(2026, 11, 20, 10, tzinfo=UTC)
        gh_repo = Mock(
            full_name="o/r",
            id=1,
            default_branch="main",
            topics=[],
            pushed_at=pushed_at,
            clone_url="https://github.com/o/r.git",
            html_url="https://github.com/o/r",
        )
        gh_repo.name = "r"
        github_client.client_installation.get_repos.return_value = [gh_repo]

        [repo] = github_client.list_repositories()

        assert repo.activity_at == pushed_at

    def test_get_repository_languages_converts_bytes_to_percentages(self, github_client):
        github_client.client.get_repo.return_value.get_languages.return_value = {"Python": 300, "Shell": 100}

        assert github_client.get_repository_languages("o/r") == {"Python": 75.0, "Shell": 25.0}
        github_client.client.get_repo.assert_called_once_with("o/r", lazy=True)

    @pytest.mark.parametrize("byte_counts", [{}, {"Python": 0}], ids=["no-languages", "zero-bytes"])
    def test_get_repository_languages_empty_repo(self, github_client, byte_counts):
        github_client.client.get_repo.return_value.get_languages.return_value = byte_counts

        assert github_client.get_repository_languages("o/r") == {}

    def test_get_repository_languages_missing_repo_is_empty(self, github_client):
        github_client.client.get_repo.return_value.get_languages.side_effect = GithubException(404, {}, None)

        assert github_client.get_repository_languages("o/r") == {}

    def test_get_repository_languages_forbidden_raises(self, github_client):
        github_client.client.get_repo.return_value.get_languages.side_effect = GithubException(403, {}, None)

        with pytest.raises(GithubException):
            github_client.get_repository_languages("o/r")

    def test_get_repository_languages_coerces_string_byte_counts(self, github_client):
        """PyGithub can return byte counts as numeric strings; the sync must not crash on them."""
        github_client.client.get_repo.return_value.get_languages.return_value = {
            "Python": "709829",
            "Go": "31119",
            "Dockerfile": "5825",
            "Makefile": "2990",
        }

        result = github_client.get_repository_languages("o/r")

        total = 709829 + 31119 + 5825 + 2990
        assert result == {
            "Python": round(709829 * 100 / total, 1),
            "Go": round(31119 * 100 / total, 1),
            "Dockerfile": round(5825 * 100 / total, 1),
            "Makefile": round(2990 * 100 / total, 1),
        }

    def test_get_repository_languages_drops_non_numeric_entries(self, github_client):
        """A stray non-numeric entry (e.g. a leaked ``url`` key) is dropped, not summed."""
        github_client.client.get_repo.return_value.get_languages.return_value = {
            "Python": "709829",
            "url": "'/repos/srtab/daiv-sandbox/languages'",
        }

        result = github_client.get_repository_languages("o/r")

        assert result == {"Python": 100.0}

    @pytest.fixture
    def lazy_requester(self, github_client):
        """Wire ``get_repo`` to a real Repository over a requester that mirrors production's
        ``get_repo(lazy=True)``, so URL building is exercised without any lookup being fetched."""
        requester = Mock()
        # base_url is read to derive full_name; is_not_lazy=False keeps every getter request-free.
        requester.base_url = "https://api.github.com"
        requester.is_not_lazy = False
        requester.requestJsonAndCheck.return_value = ({}, {"id": 1, "content": "eyes"})
        github_client.client.get_repo.return_value = GhRepository(
            requester, {}, {"url": "https://api.github.com/repos/owner/repo"}, completed=True
        )
        return requester

    def test_create_issue_emoji_converts_note_id_to_int(self, github_client):
        """Test that create_issue_emoji converts string note_id to int."""
        mock_repo = Mock()
        mock_issue = Mock()
        mock_comment = Mock()

        github_client.client.get_repo.return_value = mock_repo
        mock_repo.get_issue.return_value = mock_issue
        mock_issue.get_comment.return_value = mock_comment

        # Pass note_id as a string
        github_client.create_issue_emoji("owner/repo", 123, Emoji.THUMBSUP, 3645723306)

        # Verify that get_comment was called with an integer
        mock_issue.get_comment.assert_called_once_with(3645723306)
        mock_comment.create_reaction.assert_called_once_with("+1")

    @pytest.mark.parametrize(
        ("reactions", "emoji", "expected"),
        [
            pytest.param([("eyes", 456), ("eyes", 123)], Emoji.EYES, True, id="reaction-exists-for-current-user"),
            pytest.param([("eyes", 456)], Emoji.EYES, False, id="reaction-from-different-user"),
            pytest.param([("+1", 123)], Emoji.EYES, False, id="different-emoji"),
            pytest.param([], Emoji.EYES, False, id="no-reactions"),
        ],
    )
    def test_has_issue_reaction(self, github_client, monkeypatch, reactions, emoji, expected):
        """Test issue reaction matching for user and emoji combinations."""
        mock_repo = Mock()
        mock_issue = Mock()
        mock_reactions = []
        for content, user_id in reactions:
            reaction = Mock()
            reaction.content = content
            reaction.user = Mock(id=user_id)
            mock_reactions.append(reaction)

        monkeypatch.setattr(type(github_client), "current_user", User(id=123, username="daiv", name="DAIV"))
        github_client.client.get_repo.return_value = mock_repo
        mock_repo.get_issue.return_value = mock_issue
        mock_issue.get_reactions.return_value = mock_reactions

        result = github_client.has_issue_reaction("owner/repo", 123, emoji)
        assert result is expected

    def test_create_merge_request_note_emoji_targets_issue_comment_endpoint(self, github_client, lazy_requester):
        """A PR conversation comment id resolves only on the issue-comment endpoint, so the reaction
        must be POSTed there rather than to the pull-request review-comment endpoint."""
        github_client.create_merge_request_note_emoji("owner/repo", 712, Emoji.EYES, 5172158906)

        lazy_requester.requestJsonAndCheck.assert_called_once()
        call = lazy_requester.requestJsonAndCheck.call_args
        assert call.args[:2] == ("POST", "https://api.github.com/repos/owner/repo/issues/comments/5172158906/reactions")
        assert call.kwargs["input"] == {"content": "eyes"}

    def test_a_reaction_on_a_diff_comment_targets_the_review_comment_endpoint(self, github_client, lazy_requester):
        github_client.create_merge_request_note_emoji("owner/repo", 712, Emoji.EYES, 901, on_diff=True)

        call = lazy_requester.requestJsonAndCheck.call_args
        assert call.args[:2] == ("POST", "https://api.github.com/repos/owner/repo/pulls/comments/901/reactions")
        assert call.kwargs["input"] == {"content": "eyes"}

    def test_a_reply_in_a_diff_thread_answers_its_review_comment(self, github_client, lazy_requester):
        comment_id = github_client.create_merge_request_comment(
            "owner/repo", 712, "Done.", reply_to=CommentThread("901", on_diff=True)
        )

        call = lazy_requester.requestJsonAndCheck.call_args
        assert call.args[:2] == ("POST", "https://api.github.com/repos/owner/repo/pulls/712/comments/901/replies")
        assert call.kwargs["input"] == {"body": "Done."}
        assert comment_id == 1

    def test_a_reply_to_a_conversation_comment_is_a_new_comment(self, github_client):
        pr = github_client.client.get_repo.return_value.get_pull.return_value

        github_client.create_merge_request_comment("owner/repo", 712, "Done.", reply_to=CommentThread("5172158906"))

        pr.create_issue_comment.assert_called_once_with("Done.")
        pr.create_review_comment_reply.assert_not_called()

    def test_create_issue_emoji_targets_issue_endpoint(self, github_client, lazy_requester):
        """Without a note id the reaction goes on the issue itself."""
        github_client.create_issue_emoji("owner/repo", 42, Emoji.EYES)

        lazy_requester.requestJsonAndCheck.assert_called_once()
        assert lazy_requester.requestJsonAndCheck.call_args.args[:2] == (
            "POST",
            "https://api.github.com/repos/owner/repo/issues/42/reactions",
        )

    @staticmethod
    def _workflow_run(run_id: int, workflow_id: int, name: str) -> dict:
        url = f"https://api.github.com/repos/owner/repo/actions/runs/{run_id}"
        return {
            "id": run_id, "workflow_id": workflow_id, "name": name, "head_sha": "abc", "conclusion": "failure",
            "url": url, "jobs_url": f"{url}/jobs", "html_url": f"https://github.com/owner/repo/actions/runs/{run_id}",
        }  # fmt: skip

    def test_the_latest_pipelines_of_a_branch_are_the_newest_run_of_each_workflow_on_its_head(
        self, github_client, lazy_requester
    ):
        """GitHub runs one workflow run per workflow on a commit, so the newest run on a branch is one workflow's. The
        listing reads no jobs: the watch reads a run's jobs only to judge it."""
        repo_url = "https://api.github.com/repos/owner/repo"
        responses = {
            f"{repo_url}/branches/daiv/branch": {"name": "daiv/branch", "commit": {"sha": "abc"}},
            f"{repo_url}/actions/runs": {
                "total_count": 3,
                "workflow_runs": [
                    self._workflow_run(103, 12, "Tests"),
                    self._workflow_run(102, 11, "Lint"),
                    self._workflow_run(101, 12, "Tests"),
                ],
            },
        }
        lazy_requester.per_page = 30
        lazy_requester.requestJsonAndCheck.side_effect = lambda verb, url, **kwargs: ({}, responses[url])

        pipelines = github_client.get_latest_pipelines_for_ref("owner/repo", "daiv/branch")

        assert [(p.id, p.workflow_id, p.jobs) for p in pipelines] == [(103, 12, []), (102, 11, [])]
        requested = [(c.args[1], c.kwargs.get("parameters")) for c in lazy_requester.requestJsonAndCheck.call_args_list]
        assert requested == [
            (f"{repo_url}/branches/daiv/branch", None),
            (f"{repo_url}/actions/runs", {"branch": "daiv/branch", "head_sha": "abc"}),
        ]

    def test_a_branch_that_is_gone_has_no_latest_pipelines(self, github_client):
        github_client.client.get_repo.return_value.get_branch.side_effect = GithubException(404, None, None)

        assert github_client.get_latest_pipelines_for_ref("owner/repo", "daiv/branch") == []

    def test_an_unreadable_branch_raises(self, github_client):
        github_client.client.get_repo.return_value.get_branch.side_effect = GithubException(403, None, None)

        with pytest.raises(GithubException):
            github_client.get_latest_pipelines_for_ref("owner/repo", "daiv/branch")

    @pytest.mark.parametrize(
        ("answered_name", "failure", "exists"),
        [
            pytest.param("main", None, True, id="found"),
            # The API answers a renamed branch's old name with the branch under its new one.
            pytest.param("main-renamed", None, False, id="renamed"),
            pytest.param(None, GithubException(404, None, None), False, id="gone"),
            pytest.param(None, GithubException(502, None, None), False, id="api-error"),
            pytest.param(None, requests.ConnectionError("reset"), False, id="transport-error"),
        ],
    )
    def test_probe_branch_asks_the_branches_api(self, github_client, answered_name, failure, exists):
        repository = Mock(slug="owner/repo")
        get_branch = github_client.client.get_repo.return_value.get_branch
        get_branch.return_value.name = answered_name
        get_branch.side_effect = failure

        with patch("codebase.clients.github.client.Repo.clone_from") as clone_from:
            assert github_client.probe_branch(repository, "main") is exists

        github_client.client.get_repo.assert_called_once_with("owner/repo", lazy=True)
        github_client.client.get_repo.return_value.get_branch.assert_called_once_with("main")
        clone_from.assert_not_called()

    def test_get_merge_request_note_reads_the_comment_through_the_issue(self, github_client):
        mock_repo = Mock()
        mock_issue = Mock()
        mock_user = Mock()
        mock_user.id = 1
        mock_user.login = "testuser"
        mock_user.name = "Test User"

        mock_comment = Mock(spec=IssueComment)
        mock_comment.id = 3645723306
        mock_comment.body = "Test comment"
        mock_comment.user = mock_user
        mock_comment.issue_url = "https://api.github.com/repos/owner/repo/issues/712"

        github_client.client.get_repo.return_value = mock_repo
        mock_repo.get_issue.return_value = mock_issue
        mock_issue.get_comment.return_value = mock_comment

        result = github_client.get_merge_request_note("owner/repo", 712, 3645723306)

        # The PR is reached as an issue, so the whole PR payload is never fetched.
        mock_repo.get_pull.assert_not_called()
        mock_issue.get_comment.assert_called_once_with(3645723306)
        assert (result.id, result.body, result.noteable_type) == (3645723306, "Test comment", "MergeRequest")

    def test_get_merge_request_note_reads_a_diff_comment_as_a_review_comment(self, github_client):
        mock_repo = Mock()
        github_client.client.get_repo.return_value = mock_repo
        review_comment = mock_repo.get_pull.return_value.get_review_comment
        review_comment.return_value = Mock(
            spec=PullRequestComment,
            id=901,
            body="@daiv shorten it",
            user=Mock(id=1, login="alice"),
            pull_request_url="https://api.github.com/repos/owner/repo/pulls/42",
        )

        result = github_client.get_merge_request_note("owner/repo", 42, 901, on_diff=True)

        mock_repo.get_issue.assert_not_called()
        review_comment.assert_called_once_with(901)
        assert (result.id, result.body, result.author.username) == (901, "@daiv shorten it", "alice")

    def test_a_comment_from_another_issue_is_not_found_on_this_one(self, github_client):
        """GitHub looks a comment up by id across the repository, so one from issue #3 must not pass for #7's."""
        mock_repo = github_client.client.get_repo.return_value = Mock()
        mock_repo.get_issue.return_value.get_comment.return_value = Mock(
            spec=IssueComment,
            id=901,
            body="@daiv do it",
            user=Mock(id=1, login="alice"),
            issue_url="https://api.github.com/repos/owner/repo/issues/3",
        )

        with pytest.raises(UnknownObjectException):
            github_client.get_issue_note("owner/repo", 7, 901)
        with pytest.raises(UnknownObjectException):
            github_client.get_merge_request_note("owner/repo", 7, 901)

    def test_a_review_comment_from_another_pull_request_is_not_found_on_this_one(self, github_client):
        mock_repo = github_client.client.get_repo.return_value = Mock()
        mock_repo.get_pull.return_value.get_review_comment.return_value = Mock(
            spec=PullRequestComment,
            id=901,
            body="@daiv do it",
            user=Mock(id=1, login="alice"),
            pull_request_url="https://api.github.com/repos/owner/repo/pulls/3",
        )

        with pytest.raises(UnknownObjectException):
            github_client.get_merge_request_note("owner/repo", 7, 901, on_diff=True)

    @patch("codebase.clients.github.client.Repo.clone_from")
    def test_load_repo_configures_git_identity_with_app_bot(self, mock_clone_from, github_client, monkeypatch):
        """Test load_repo configures local git identity to the app bot user."""
        mock_repo = Mock()
        mock_writer = Mock()
        mock_repo.config_writer.return_value.__enter__ = Mock(return_value=mock_writer)
        mock_repo.config_writer.return_value.__exit__ = Mock(return_value=None)
        mock_clone_from.return_value = mock_repo

        github_client.client_installation.id = 67890
        github_client.client_installation.app_slug = "daiv-agent-test"
        github_client._integration.requester.requestJsonAndCheck.return_value = ({}, {"token": "token"})
        monkeypatch.setattr(
            type(github_client), "current_user", User(id=123456, username="daiv-agent-test", name="DAIV Agent Test")
        )

        repository = Repository(
            pk=1,
            slug="owner/repo",
            name="repo",
            clone_url="https://github.com/owner/repo.git",
            html_url="https://github.com/owner/repo",
            default_branch="main",
            git_platform=GitPlatform.GITHUB,
        )

        with github_client.load_repo(repository, "main") as loaded_repo:
            assert loaded_repo == mock_repo

        clone_url, clone_dir = mock_clone_from.call_args.args[:2]
        branch = mock_clone_from.call_args.kwargs["branch"]
        assert clone_url == "https://github.com/owner/repo.git"
        assert mock_clone_from.call_args.kwargs["env"] == GitAuthEnv.for_token(
            "https://github.com/owner/repo.git", "token"
        ).as_env() | {"GIT_LFS_SKIP_SMUDGE": "1"}
        assert clone_dir.name == "repo"
        assert branch == "main"
        mock_writer.set_value.assert_any_call("user", "name", "daiv-agent-test[bot]")
        mock_writer.set_value.assert_any_call("user", "email", "123456+daiv-agent-test[bot]@users.noreply.github.com")
        # The token must be minted restricted to this single repository — an unscoped
        # installation token would be valid for every repo the installation covers.
        github_client._integration.requester.requestJsonAndCheck.assert_called_once_with(
            "POST",
            "/app/installations/67890/access_tokens",
            headers={"Accept": Consts.mediaTypeIntegrationPreview},
            input={"permissions": {"contents": "write"}, "repository_ids": [1]},
        )
        github_client._integration.get_access_token.assert_not_called()

    def test_mint_installation_token_raises_contextual_error_on_missing_token(self, github_client):
        """A 2xx whose body lacks 'token' (API contract drift) must fail with a named, actionable
        error identifying the installation — not a bare KeyError six frames from the cause."""
        github_client.client_installation.id = 67890
        github_client._integration.requester.requestJsonAndCheck.return_value = ({}, {"unexpected": "shape"})
        repository = Repository(
            pk=1,
            slug="owner/repo",
            name="repo",
            clone_url="https://github.com/owner/repo.git",
            html_url="https://github.com/owner/repo",
            default_branch="main",
            git_platform=GitPlatform.GITHUB,
        )

        with pytest.raises(RuntimeError, match="installation.token response.*67890"):
            github_client._mint_installation_token(repository)

    @pytest.mark.parametrize(
        ("granted", "expected"),
        [
            ({"contents": "write", "workflows": "write"}, {"contents": "write", "workflows": "write"}),
            ({"contents": "write", "workflows": "read"}, {"contents": "write"}),
            ({"contents": "write"}, {"contents": "write"}),
        ],
    )
    def test_mint_installation_token_requests_workflows_only_when_granted(self, github_client, granted, expected):
        """Requesting a permission the installation lacks makes GitHub refuse the mint (422)."""
        github_client._integration.get_app_installation.return_value = Mock(permissions=granted)
        github_client._integration.requester.requestJsonAndCheck.return_value = ({}, {"token": "ghs-install"})
        repository = Repository(
            pk=1,
            slug="owner/repo",
            name="repo",
            clone_url="https://github.com/owner/repo.git",
            html_url="https://github.com/owner/repo",
            default_branch="main",
            git_platform=GitPlatform.GITHUB,
        )

        github_client._mint_installation_token(repository)

        assert github_client._integration.requester.requestJsonAndCheck.call_args.kwargs["input"] == {
            "permissions": expected,
            "repository_ids": [1],
        }

    def test_get_merge_request_commits_requests_only_the_commit_list(self, github_client, lazy_requester):
        commits_url = "https://api.github.com/repos/owner/repo/pulls/7/commits"
        payload = [
            {
                "sha": "abc",
                "url": "https://api.github.com/repos/owner/repo/commits/abc",
                "commit": {"author": {"email": "dev@example.com"}},
            },
            {"sha": "def", "url": "https://api.github.com/repos/owner/repo/commits/def", "commit": {"author": None}},
        ]
        lazy_requester.requestJsonAndCheck.side_effect = lambda verb, url, *args, **kwargs: (
            ({}, payload) if url == commits_url else pytest.fail(f"unexpected request: {verb} {url}")
        )

        result = github_client.get_merge_request_commits("owner/repo", 7)

        assert result == [
            MergeRequestCommit(sha="abc", author_email="dev@example.com"),
            MergeRequestCommit(sha="def", author_email=""),
        ]
        assert [c.args[:2] for c in lazy_requester.requestJsonAndCheck.call_args_list] == [("GET", commits_url)]

    def test_get_commit_line_stats_requests_the_commit(self, github_client, lazy_requester):
        commit_url = "https://api.github.com/repos/owner/repo/commits/abc"
        payload = {"sha": "abc", "url": commit_url, "stats": {"additions": 10, "deletions": 5, "total": 15}}
        lazy_requester.requestJsonAndCheck.side_effect = lambda verb, url, *args, **kwargs: (
            ({}, payload) if url == commit_url else pytest.fail(f"unexpected request: {verb} {url}")
        )

        assert github_client.get_commit_line_stats("owner/repo", "abc") == (10, 5)
        assert [c.args[:2] for c in lazy_requester.requestJsonAndCheck.call_args_list] == [("GET", commit_url)]

    def test_get_commit_line_stats_counts_missing_stats_as_zero(self, github_client):
        github_client.client.get_repo.return_value.get_commit.return_value = Mock(stats=None)

        assert github_client.get_commit_line_stats("owner/repo", "abc") == (0, 0)

    def test_get_commit_line_stats_counts_a_failed_commit_as_zero(self, github_client):
        github_client.client.get_repo.return_value.get_commit.side_effect = GithubException(500, "error", None)

        assert github_client.get_commit_line_stats("owner/repo", "abc") == (0, 0)

    def test_get_bot_commit_email(self, github_client, monkeypatch):
        """Test that bot commit email is formatted correctly."""
        github_client.client_installation.app_slug = "daiv-bot"
        monkeypatch.setattr(type(github_client), "current_user", User(id=12345, username="daiv-bot[bot]", name="DAIV"))

        result = github_client.get_bot_commit_email()

        assert result == "12345+daiv-bot[bot]@users.noreply.github.com"

    def test_list_branches_returns_branch_names(self, github_client):
        """`list_branches` returns branch names from PyGithub's iterator."""
        mock_repo = Mock()
        branches = []
        for name in ("main", "feat/one", "fix/two"):
            branch = Mock()
            branch.name = name
            branches.append(branch)
        mock_repo.get_branches.return_value = iter(branches)
        github_client.client.get_repo.return_value = mock_repo

        result = github_client.list_branches("owner/repo")

        assert result == ["main", "feat/one", "fix/two"]
        github_client.client.get_repo.assert_called_once_with("owner/repo", lazy=True)

    def test_list_branches_filters_client_side_case_insensitively(self, github_client):
        """Client-side substring filter is case-insensitive and preserves order."""
        mock_repo = Mock()
        branches = []
        for name in ("main", "Feat/One", "fix/two", "feat/three"):
            branch = Mock()
            branch.name = name
            branches.append(branch)
        mock_repo.get_branches.return_value = iter(branches)
        github_client.client.get_repo.return_value = mock_repo

        result = github_client.list_branches("owner/repo", search="feat")

        assert result == ["Feat/One", "feat/three"]

    def test_list_branches_respects_limit_and_stops_iteration(self, github_client):
        """Iteration stops once `limit` matches are collected — no full page scan."""
        branches = []
        for name in ("a", "b", "c", "d"):
            branch = Mock()
            branch.name = name
            branches.append(branch)
        mock_repo = Mock()
        mock_repo.get_branches.return_value = iter(branches)
        github_client.client.get_repo.return_value = mock_repo

        result = github_client.list_branches("owner/repo", limit=2)

        assert result == ["a", "b"]

    def test_get_merge_request_by_branches_returns_first_open_match(self, github_client):
        """The lookup keys on the head branch only; the MR's real (non-default) base is returned."""
        mock_repo = Mock()
        mock_pr = Mock()
        mock_pr.number = 7
        mock_pr.head = Mock(ref="feat-x", sha="abc123", repo=Mock(id=1))
        mock_pr.base = Mock(ref="release/x", repo=Mock(id=1))
        mock_pr.title = "feat: add x"
        mock_pr.body = "details"
        label = Mock()
        label.name = "enhancement"
        mock_pr.labels = [label]
        mock_pr.html_url = "https://github.com/o/r/pull/7"
        mock_user = Mock(id=1, login="alice")
        mock_user.name = "Alice"
        mock_pr.user = mock_user
        mock_pr.draft = True
        mock_repo.get_pulls.return_value = iter([mock_pr])
        github_client.client.get_repo.return_value = mock_repo

        result = github_client.get_merge_request_by_branches("owner/repo", "feat-x")

        assert result is not None
        assert result.merge_request_id == 7
        assert result.source_branch == "feat-x"
        assert result.target_branch == "release/x"
        assert result.draft is True
        assert result.web_url == "https://github.com/o/r/pull/7"
        assert result.labels == ["enhancement"]
        mock_repo.get_pulls.assert_called_once_with(state="open", head="owner:feat-x", sort="created", direction="asc")

    def test_get_merge_request_by_branches_skips_mismatched_head(self, github_client):
        """GitHub's `head` filter is advisory; a PR whose head.ref != source is ignored."""
        mock_repo = Mock()
        wrong = Mock()
        wrong.head = Mock(ref="other", sha="x")
        mock_repo.get_pulls.return_value = iter([wrong])
        github_client.client.get_repo.return_value = mock_repo

        result = github_client.get_merge_request_by_branches("owner/repo", "feat-x")

        assert result is None

    def test_get_merge_request_by_branches_warns_and_picks_oldest_on_multiple(self, github_client, caplog):
        """Several open PRs share the head branch: pick the oldest (sort=asc) and warn."""
        mock_repo = Mock()
        older = Mock(number=7)
        older.head = Mock(ref="feat-x", sha="a", repo=Mock(id=1))
        older.base = Mock(ref="main", repo=Mock(id=1))
        older.title, older.body, older.labels = "older", "", []
        older.html_url, older.draft = "https://github.com/o/r/pull/7", False
        older.user = Mock(id=1, login="alice")
        older.user.name = "Alice"
        newer = Mock(number=8)
        newer.head = Mock(ref="feat-x", sha="b", repo=Mock(id=1))
        newer.base = Mock(ref="main", repo=Mock(id=1))
        mock_repo.get_pulls.return_value = iter([older, newer])
        github_client.client.get_repo.return_value = mock_repo

        with caplog.at_level(logging.WARNING, logger="daiv.clients"):
            result = github_client.get_merge_request_by_branches("owner/repo", "feat-x")

        assert result is not None
        assert result.merge_request_id == 7
        assert "Multiple open PRs" in caplog.text

    @staticmethod
    def _mock_pr(*, assignees=(), merged=False, draft=False, state="open", head_repo_id: int | None = 1):
        """A mock PR wired with the concrete attributes ``_serialize_pull_request`` reads, plus
        ``add_to_labels``/``add_to_assignees`` spies and the given ``assignees`` list. ``head_repo_id`` ``None`` is a
        head repository that was deleted; the base repository's id is 1."""
        mock_pr = Mock(
            number=7, title="feat: add x", body="details", labels=[], merged=merged, draft=draft, state=state
        )
        head_repo = Mock(id=head_repo_id) if head_repo_id is not None else None
        mock_pr.head = Mock(ref="feat-x", sha="abc123", repo=head_repo)
        mock_pr.base = Mock(ref="main", repo=Mock(id=1))
        mock_pr.html_url = "https://github.com/o/r/pull/7"
        mock_pr.user = Mock(id=1, login="alice")
        mock_pr.user.name = "Alice"
        mock_pr.assignees = list(assignees)
        return mock_pr

    @pytest.mark.parametrize("merged", [True, False])
    def test_get_merge_request_maps_merged_state(self, github_client, merged):
        """get_merge_request reflects the PR's ``merged`` flag — the value the merged-MR skip guard
        in address_mr_comments_task reads."""
        github_client.client.get_repo.return_value.get_pull.return_value = self._mock_pr(merged=merged)

        assert github_client.get_merge_request("owner/repo", 7).merged is merged

    @pytest.mark.parametrize(
        ("state", "merged", "closed"), [("open", False, False), ("closed", True, False), ("closed", False, True)]
    )
    def test_get_merge_request_says_whether_it_was_closed_without_merging(self, github_client, state, merged, closed):
        github_client.client.get_repo.return_value.get_pull.return_value = self._mock_pr(merged=merged, state=state)

        assert github_client.get_merge_request("owner/repo", 7).closed is closed

    @pytest.mark.parametrize("draft", [True, False])
    def test_get_merge_request_maps_draft_state(self, github_client, draft):
        """get_merge_request reflects the PR's ``draft`` flag — the value the publisher's
        draft-to-ready step reads on the MR-comment path."""
        github_client.client.get_repo.return_value.get_pull.return_value = self._mock_pr(draft=draft)

        assert github_client.get_merge_request("owner/repo", 7).draft is draft

    def test_update_or_create_merge_request_skips_assignee_when_already_assigned(self, github_client):
        """The dedup guard matches usernames: ``assignee_id`` is a login on the GitHub path, so an
        already-assigned author must not be re-added. Regression guard for the int-vs-str comparison
        (``assignee.id == assignee_id``) that made this branch unreachable."""
        requester = Mock(base_url="https://api.github.com", is_not_lazy=False)
        assignee = NamedUser(requester, {}, {"login": "daiv", "id": 123}, completed=True)
        mock_pr = self._mock_pr(assignees=[assignee])
        mock_repo = Mock()
        mock_repo.create_pull.return_value = mock_pr
        github_client.client.get_repo.return_value = mock_repo

        github_client.update_or_create_merge_request(
            "owner/repo", "feat-x", "main", "feat: add x", "details", assignee_id="daiv"
        )

        mock_pr.add_to_assignees.assert_not_called()

    def test_update_or_create_merge_request_adds_assignee_when_not_assigned(self, github_client):
        """A login not already present is added exactly once."""
        requester = Mock(base_url="https://api.github.com", is_not_lazy=False)
        assignee = NamedUser(requester, {}, {"login": "someone-else", "id": 123}, completed=True)
        mock_pr = self._mock_pr(assignees=[assignee])
        mock_repo = Mock()
        mock_repo.create_pull.return_value = mock_pr
        github_client.client.get_repo.return_value = mock_repo

        github_client.update_or_create_merge_request(
            "owner/repo", "feat-x", "main", "feat: add x", "details", assignee_id="daiv"
        )

        mock_pr.add_to_assignees.assert_called_once_with("daiv")

    def test_push_uses_ephemeral_token_is_false(self, github_client):
        """GitHub pushes with a long-lived installation token, not a project-scoped ephemeral one, so
        the publisher's cross-project-CI heal never fires. This is the guarantee the polymorphic
        publish path relies on instead of a platform check."""
        repository = Repository(
            pk=1,
            slug="owner/repo",
            name="repo",
            clone_url="https://github.com/owner/repo.git",
            html_url="https://github.com/owner/repo",
            default_branch="main",
            git_platform=GitPlatform.GITHUB,
        )
        assert github_client.push_uses_ephemeral_token(repository) is False

    def test_is_branch_protected_returns_true_when_branch_protected(self, github_client):
        mock_repo = Mock()
        mock_repo.get_branch.return_value = Mock(protected=True)
        github_client.client.get_repo.return_value = mock_repo

        assert github_client.is_branch_protected("owner/repo", "main") is True
        mock_repo.get_branch.assert_called_once_with("main")

    def test_is_branch_protected_returns_false_when_branch_unprotected(self, github_client):
        mock_repo = Mock()
        mock_repo.get_branch.return_value = Mock(protected=False)
        github_client.client.get_repo.return_value = mock_repo

        assert github_client.is_branch_protected("owner/repo", "feature") is False

    @pytest.mark.parametrize(
        "error",
        [GithubException(404, "error", None), GithubException(401, "error", None), ConnectionError("reset")],
        ids=["not-found", "auth", "transport"],
    )
    def test_is_branch_protected_fails_closed_on_an_error(self, github_client, error):
        mock_repo = Mock()
        mock_repo.get_branch.side_effect = error
        github_client.client.get_repo.return_value = mock_repo

        assert github_client.is_branch_protected("owner/repo", "feature") is True

    @pytest.mark.parametrize(
        ("head_repo_id", "from_fork"), [(1, False), (2, True), (None, True)], ids=["same-repo", "fork", "deleted-fork"]
    )
    def test_get_merge_request_says_whether_it_comes_from_a_fork(self, github_client, head_repo_id, from_fork):
        github_client.client.get_repo.return_value.get_pull.return_value = self._mock_pr(head_repo_id=head_repo_id)

        assert github_client.get_merge_request("owner/repo", 7).from_fork is from_fork

    def test_get_merge_request_by_branches_skips_a_pull_request_from_a_fork(self, github_client):
        """GitHub's ``head`` filter is advisory, so a fork's pull request from a branch of the same name is dropped
        here."""
        mock_repo = Mock()
        mock_repo.get_pulls.return_value = iter([self._mock_pr(head_repo_id=2), self._mock_pr()])
        github_client.client.get_repo.return_value = mock_repo

        result = github_client.get_merge_request_by_branches("owner/repo", "feat-x")

        assert result is not None
        assert result.from_fork is False

    def test_get_merge_request_by_branches_returns_none_when_only_a_fork_matches(self, github_client):
        mock_repo = Mock()
        mock_repo.get_pulls.return_value = iter([self._mock_pr(head_repo_id=None)])
        github_client.client.get_repo.return_value = mock_repo

        assert github_client.get_merge_request_by_branches("owner/repo", "feat-x") is None

    def test_get_merge_request_by_branches_returns_none_when_empty(self, github_client):
        """No open PR for the head branch → ``None``."""
        mock_repo = Mock()
        mock_repo.get_pulls.return_value = iter([])
        github_client.client.get_repo.return_value = mock_repo

        result = github_client.get_merge_request_by_branches("owner/repo", "feat-x")

        assert result is None

    def test_get_git_egress_credential_uses_repo_scoped_installation_token(self, github_client):
        """The egress-proxy token is injected on every request to the platform host, so it must be
        minted restricted to the run's repository — not the whole installation."""
        import base64

        github_client.client_installation.id = 67890
        github_client._integration.requester.requestJsonAndCheck.return_value = ({}, {"token": "ghs-install"})
        repository = Repository(
            pk=42,
            slug="owner/repo",
            name="repo",
            clone_url="https://github.com/owner/repo.git",
            html_url="https://github.com/owner/repo",
            default_branch="main",
            git_platform=GitPlatform.GITHUB,
        )

        cred = github_client.get_git_egress_credential(repository)

        assert cred.host == "github.com"
        assert cred.header == "Authorization"
        assert cred.value.get_secret_value() == "Basic " + base64.b64encode(b"oauth2:ghs-install").decode()
        github_client._integration.requester.requestJsonAndCheck.assert_called_once_with(
            "POST",
            "/app/installations/67890/access_tokens",
            headers={"Accept": Consts.mediaTypeIntegrationPreview},
            input={"permissions": {"contents": "write"}, "repository_ids": [42]},
        )
        github_client._integration.get_access_token.assert_not_called()

    def test_the_cli_token_asks_only_for_what_the_installation_grants(self, github_client):
        github_client.client_installation.id = 67890
        github_client._integration.get_app_installation.return_value = Mock(
            permissions={
                "actions": "read",
                "administration": "write",
                "checks": "write",
                "contents": "write",
                "issues": "write",
                "metadata": "read",
                "workflows": "write",
            }
        )
        github_client._integration.requester.requestJsonAndCheck.return_value = ({}, {"token": "ghs-cli"})
        repository = Repository(
            pk=42,
            slug="owner/repo",
            name="repo",
            clone_url="https://github.com/owner/repo.git",
            html_url="https://github.com/owner/repo",
            default_branch="main",
            git_platform=GitPlatform.GITHUB,
        )

        requested = {"actions": "write", "checks": "read", "contents": "write", "metadata": "read", "statuses": "read"}

        assert github_client.mint_repository_token(repository, requested) == "ghs-cli"
        github_client._integration.requester.requestJsonAndCheck.assert_called_once_with(
            "POST",
            "/app/installations/67890/access_tokens",
            headers={"Accept": Consts.mediaTypeIntegrationPreview},
            input={
                "permissions": {"actions": "read", "checks": "read", "contents": "write", "metadata": "read"},
                "repository_ids": [42],
            },
        )

    def test_github_load_repo_raises_clone_ref_not_found_when_branch_gone(self, github_client):
        repository = Repository(
            pk=1,
            slug="owner/repo",
            name="repo",
            clone_url="https://github.com/owner/repo.git",
            html_url="https://github.com/owner/repo",
            default_branch="main",
            git_platform=GitPlatform.GITHUB,
        )
        clone_error = GitCommandError("git clone", 128, "fatal: Remote branch gone-branch not found in upstream origin")

        with (
            patch.object(type(github_client), "_mint_installation_token", return_value="ghs-token"),
            patch("codebase.clients.github.client.Repo.clone_from", side_effect=clone_error),
            pytest.raises(CloneRefNotFoundError) as exc_info,
            github_client.load_repo(repository, "gone-branch"),
        ):
            pass

        assert exc_info.value.ref == "gone-branch"
        assert exc_info.value.repo_slug == "owner/repo"

    def test_a_file_that_is_not_utf8_raises_rather_than_reading_as_missing(self, github_client):
        github_client.client.get_repo.return_value.get_contents.return_value = Mock(
            type="file", decoded_content=b"\xff\xfe"
        )

        with pytest.raises(UnicodeDecodeError):
            github_client.get_repository_file("owner/repo", ".daiv.yml", ref="main")

    @pytest.mark.parametrize("contents", [[Mock(type="file")], Mock(type="submodule")], ids=["directory", "submodule"])
    def test_a_path_holding_no_file_is_none(self, github_client, contents):
        github_client.client.get_repo.return_value.get_contents.return_value = contents

        assert github_client.get_repository_file("owner/repo", ".daiv.yml", ref="main") is None


class TestSubmoduleSupport:
    @pytest.fixture
    def client(self):
        integration = Mock()
        installation = Mock(permissions={"contents": "write"})
        integration.get_app_installation.return_value = installation
        return GitHubClient(integration=integration, installation_id=67890)

    @staticmethod
    def _repository() -> Repository:
        return Repository(
            pk=3,
            slug="owner/lib",
            name="lib",
            clone_url="https://github.com/owner/lib.git",
            html_url="https://github.com/owner/lib",
            default_branch="main",
            git_platform=GitPlatform.GITHUB,
        )

    @pytest.mark.parametrize("scoped_only", [False, True])
    def test_with_git_auth_mints_a_repository_scoped_token_per_call(self, client, scoped_only):
        repository = self._repository()
        operation = Mock(return_value="ok")

        with patch.object(GitHubClient, "_mint_installation_token", side_effect=["t1", "t2"]) as mint:
            assert client.with_git_auth(repository, operation, scoped_only=scoped_only) == "ok"
            client.with_git_auth(repository, operation, scoped_only=scoped_only)

        assert mint.call_args_list == [call(repository), call(repository)]
        assert operation.call_args_list == [
            call(GitAuthEnv.for_token(repository.clone_url, "t1")),
            call(GitAuthEnv.for_token(repository.clone_url, "t2")),
        ]

    @pytest.mark.parametrize(("merged", "expected"), [(True, "abc"), (False, None)])
    def test_the_merged_commit(self, client, merged, expected):
        repo = Mock()
        repo.get_pull.return_value = Mock(merged=merged, merge_commit_sha="abc")
        client.client.get_repo = Mock(return_value=repo)

        assert client.get_merged_commit("owner/lib", 12) == expected
        repo.get_pull.assert_called_once_with(12)

    @pytest.mark.parametrize(
        ("status", "expected"), [("ahead", True), ("identical", True), ("behind", False), ("diverged", False)]
    )
    def test_ancestry_is_read_from_the_comparison(self, client, status, expected):
        repo = Mock()
        repo.compare.return_value = Mock(status=status)
        client.client.get_repo = Mock(return_value=repo)

        assert client.is_ancestor("owner/lib", "a", "b") is expected
        repo.compare.assert_called_once_with("a", "b")


class TestSetReviewCheck:
    """DAIV's review check as a check run created by the App."""

    REPO_URL = "https://api.github.com/repos/owner/repo"

    @pytest.fixture
    def requester(self):
        integration = Mock()
        integration.get_app_installation.return_value.get_github_for_installation.return_value = Mock()
        self.client = GitHubClient(integration=integration, installation_id=67890)
        requester = Mock(base_url="https://api.github.com", is_not_lazy=False)
        requester.requestJsonAndCheck.return_value = ({}, {"id": 77})
        self.client.client.get_repo.return_value = GhRepository(requester, {}, {"url": self.REPO_URL}, completed=True)
        return requester

    def _set(self, state=ReviewCheckState.IN_PROGRESS, *, platform_id=None, details_url="https://daiv/s#run-1"):
        check = ReviewCheck(sha="abc", state=state, description="Review in progress", details_url=details_url)
        return self.client.set_review_check("owner/repo", 7, check, platform_id=platform_id)

    def test_it_creates_a_check_run_on_the_commit(self, requester):
        assert self._set() == 77

        requester.requestJsonAndCheck.assert_called_once_with(
            "POST",
            f"{self.REPO_URL}/check-runs",
            input={
                "name": "daiv/code-review",
                "head_sha": "abc",
                "details_url": "https://daiv/s#run-1",
                "status": "in_progress",
                "output": {"title": "Review in progress", "summary": "Review in progress"},
            },
        )

    def test_it_edits_the_check_run_it_created(self, requester):
        assert self._set(ReviewCheckState.SUCCESS, platform_id=77) == 77

        requester.requestJsonAndCheck.assert_called_once()
        verb, url = requester.requestJsonAndCheck.call_args.args
        assert (verb, url) == ("PATCH", f"{self.REPO_URL}/check-runs/77")
        assert requester.requestJsonAndCheck.call_args.kwargs["input"]["conclusion"] == "success"

    @pytest.mark.parametrize(
        ("state", "fields"),
        [
            (ReviewCheckState.QUEUED, {"status": "queued"}),
            (ReviewCheckState.IN_PROGRESS, {"status": "in_progress"}),
            (ReviewCheckState.SUCCESS, {"status": "completed", "conclusion": "success"}),
            (ReviewCheckState.NEUTRAL, {"status": "completed", "conclusion": "neutral"}),
        ],
    )
    def test_no_state_fails_a_required_check(self, requester, state, fields):
        self._set(state)

        sent = requester.requestJsonAndCheck.call_args.kwargs["input"]
        assert {key: sent[key] for key in ("status", "conclusion") if key in sent} == fields

    def test_without_a_link_it_sends_no_details_url(self, requester):
        self._set(details_url=None)

        assert "details_url" not in requester.requestJsonAndCheck.call_args.kwargs["input"]

    def test_a_missing_checks_permission_is_review_check_refused(self, requester):
        requester.requestJsonAndCheck.side_effect = GithubException(403, {"message": "Resource not accessible"}, None)

        with pytest.raises(ReviewCheckRefused):
            self._set()

    def test_another_failure_propagates(self, requester):
        requester.requestJsonAndCheck.side_effect = GithubException(500, None, None)

        with pytest.raises(GithubException):
            self._set(platform_id=77)
