import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import pytest
import requests
from git import GitCommandError
from gitlab import Gitlab
from gitlab.exceptions import (
    GitlabAuthenticationError,
    GitlabCreateError,
    GitlabDeleteError,
    GitlabGetError,
    GitlabHttpError,
    GitlabListError,
)
from gitlab.v4.objects import Project

from codebase.base import (
    Deadline,
    GitPlatform,
    HistoryState,
    MergeRequestCommit,
    MergeRequestDiffStats,
    Repository,
    ReviewCheck,
    ReviewCheckState,
    User,
)
from codebase.clients.base import Emoji, GitAuthEnv
from codebase.clients.gitlab.client import (
    CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS,
    MERGE_REQUEST_BRANCH_VISIBILITY_RETRY_BACKOFF_SECONDS,
    MERGE_REQUEST_HEAD_REF_SYNC_RETRY_BACKOFF_SECONDS,
    GitLabClient,
    NoWaitGitlab,
    _is_source_branch_missing_error,
)
from codebase.conf import settings as codebase_settings
from codebase.exceptions import (
    CloneCredentialUnavailableError,
    MergeRequestBranchNotVisibleError,
    PipelineRefusedError,
    RepositoryCodeHiddenError,
    ReviewCheckRefused,
    TurnOver,
)
from tests.unit_tests.codebase.history import BOT, START, mail

_CLONE_URL = "https://gitlab.com/group/repo.git"
_PROBE_AUTH_ERROR = GitCommandError(
    "git ls-remote", 128, "remote: HTTP Basic: Access denied\nfatal: Authentication failed for 'https://...'"
)

_REFUSAL_MESSAGES = [
    pytest.param(
        "The pipeline did not run. Review the workflow:rules configuration for the pipeline.", id="workflow-rules"
    ),
    pytest.param(
        "The resulting pipeline would have been empty. Review the rules configuration for the relevant jobs.",
        id="job-rules",
    ),
    pytest.param("Pipeline filtered out by workflow rules.", id="older-workflow-rules"),
    pytest.param(
        "Pipeline will not run for the selected trigger. The rules configuration prevented any jobs from being "
        "added to the pipeline.",
        id="older-job-rules",
    ),
    pytest.param("No stages / jobs for this pipeline.", id="oldest-job-rules"),
]


def _expected_clone_env(token: str) -> dict[str, str]:
    """The git env the clone is expected to run with for ``token`` (fixture's clone_url): LFS content is never smudged
    by the clone."""
    return GitAuthEnv.for_token(_CLONE_URL, token).as_env() | {"GIT_LFS_SKIP_SMUDGE": "1"}


def _clone_dir_removals(mock_rmtree: Mock) -> int:
    """Count `shutil.rmtree` calls that target the clone dir (the ``repo`` subdir), i.e. the
    self-heal's partial-clone cleanup — excluding the `TemporaryDirectory` teardown that the
    patched-module-level rmtree also intercepts (it targets the parent temp dir)."""
    return sum(1 for c in mock_rmtree.call_args_list if c.args and getattr(c.args[0], "name", None) == "repo")


def _gl_project(slug: str) -> Mock:
    """A mock GitLab project shaped like what ``projects.list`` yields."""
    project = Mock()
    project.get_id.return_value = 1
    project.path_with_namespace = slug
    project.name = slug.split("/")[-1]
    project.web_url = f"https://gitlab.com/{slug}"
    project.default_branch = "main"
    project.topics = []
    project.last_activity_at = "2026-11-20T10:00:00.000Z"
    return project


def test_git_egress_credential_for_token_builds_basic_oauth2_header():
    import base64

    from codebase.clients.base import GitEgressCredential

    cred = GitEgressCredential.for_token(host="gitlab.example.com", token="tok-123")  # noqa: S106
    assert cred.host == "gitlab.example.com"
    assert cred.header == "Authorization"
    assert cred.value.get_secret_value() == "Basic " + base64.b64encode(b"oauth2:tok-123").decode()


def test_git_egress_credential_for_token_none_when_no_token():
    from codebase.clients.base import GitEgressCredential

    cred = GitEgressCredential.for_token(host="gitlab.example.com", token=None)
    assert cred.host == "gitlab.example.com"
    assert cred.value is None


_POSITION = {
    "position_type": "text",
    "base_sha": "aaa",
    "start_sha": "bbb",
    "head_sha": "ccc",
    "old_path": "src/foo.py",
    "new_path": "src/foo.py",
    "new_line": 42,
}


class TestGitLabClient:
    """Tests for GitLabClient."""

    @pytest.fixture
    def gitlab_client(self):
        """Create a GitLabClient instance with mocked dependencies."""
        from unittest.mock import patch

        mock_gitlab = Mock()
        with patch("codebase.clients.gitlab.client.Gitlab", return_value=mock_gitlab):
            client = GitLabClient(auth_token="test-token", url="https://gitlab.com")  # noqa: S106
            yield client

    @pytest.mark.parametrize(
        ("award_emojis", "emoji", "expected"),
        [
            pytest.param([("eyes", 456), ("eyes", 123)], Emoji.EYES, True, id="reaction-exists-for-current-user"),
            pytest.param([("eyes", 456)], Emoji.EYES, False, id="reaction-from-different-user"),
            pytest.param([("thumbsup", 123)], Emoji.EYES, False, id="different-emoji"),
            pytest.param([], Emoji.EYES, False, id="no-reactions"),
        ],
    )
    def test_has_issue_reaction(self, gitlab_client, monkeypatch, award_emojis, emoji, expected):
        """Test issue award emoji matching for user and emoji combinations."""
        mock_project = Mock()
        mock_issue = Mock()
        mock_reactions = []
        for name, user_id in award_emojis:
            award_emoji = Mock()
            award_emoji.name = name
            award_emoji.user = {"id": user_id}
            mock_reactions.append(award_emoji)

        monkeypatch.setattr(type(gitlab_client), "current_user", User(id=123, username="daiv", name="DAIV"))
        gitlab_client.client.projects.get.return_value = mock_project
        mock_project.issues.get.return_value = mock_issue
        mock_issue.awardemojis.list.return_value = mock_reactions

        result = gitlab_client.has_issue_reaction("group/repo", 123, emoji)
        assert result is expected

    @pytest.fixture
    def clone_setup(self, gitlab_client, monkeypatch):
        """Patched clone environment: yields (repository, clone_from mock, config writer mock)."""
        mock_repo = Mock()
        mock_writer = Mock()
        mock_repo.config_writer.return_value.__enter__ = Mock(return_value=mock_writer)
        mock_repo.config_writer.return_value.__exit__ = Mock(return_value=None)

        gitlab_client.client.private_token = "pat-token"  # noqa: S105
        gitlab_client.client.user = Mock(username="daiv", public_email="daiv@users.noreply.gitlab.com")
        gitlab_client.client.auth = Mock()
        monkeypatch.setattr(type(gitlab_client), "current_user", User(id=1, username="daiv", name="DAIV"))

        repository = Repository(
            pk=1,
            slug="group/repo",
            name="repo",
            clone_url="https://gitlab.com/group/repo.git",
            html_url="https://gitlab.com/group/repo",
            default_branch="main",
            git_platform=GitPlatform.GITLAB,
        )
        with patch("codebase.clients.gitlab.client.Repo.clone_from", return_value=mock_repo) as clone_from:
            yield repository, clone_from, mock_writer

    def test_load_repo_configures_git_identity_with_gitlab_user(self, gitlab_client, clone_setup):
        """Test load_repo configures local git identity to the GitLab user."""
        repository, clone_from, mock_writer = clone_setup
        mock_repo = clone_from.return_value

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None),
            gitlab_client.load_repo(repository, "main") as loaded_repo,
        ):
            assert loaded_repo == mock_repo

        clone_url, clone_dir = clone_from.call_args.args[:2]
        branch = clone_from.call_args.kwargs["branch"]
        assert clone_url == "https://gitlab.com/group/repo.git"
        assert clone_from.call_args.kwargs["env"] == _expected_clone_env("pat-token")
        assert clone_dir.name == "repo"
        assert branch == "main"
        mock_writer.set_value.assert_any_call("user", "name", "daiv")
        mock_writer.set_value.assert_any_call("user", "email", "daiv@users.noreply.gitlab.com")

    def test_load_repo_prefers_ephemeral_token(self, gitlab_client, clone_setup):
        """When provisioning succeeds, the ephemeral token authenticates the clone, not the PAT —
        and only via the command-scoped env, never the URL (which would persist it in .git/config)."""
        repository, clone_from, _ = clone_setup

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph") as get_token,
            gitlab_client.load_repo(repository, "main"),
        ):
            pass

        get_token.assert_called_once_with(gitlab_client.client, 1)
        assert clone_from.call_args.args[0] == "https://gitlab.com/group/repo.git"
        assert clone_from.call_args.kwargs["env"] == _expected_clone_env("glpat-eph")

    def test_load_repo_falls_back_to_pat_when_provisioning_fails(self, gitlab_client, clone_setup, caplog):
        """When provisioning returns None (tier/role/API failure), the PAT keeps clones working.

        The fallback authenticates with the full-API PAT, so each clone taking it must say so
        in its own log stream (the mint-time warning fires once per hour on one worker only).
        """
        repository, clone_from, _ = clone_setup

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None),
            caplog.at_level(logging.INFO, logger="daiv.clients"),
            gitlab_client.load_repo(repository, "main"),
        ):
            pass

        assert clone_from.call_args.args[0] == "https://gitlab.com/group/repo.git"
        assert clone_from.call_args.kwargs["env"] == _expected_clone_env("pat-token")
        assert "with the configured PAT" in caplog.text

    @pytest.mark.parametrize(
        ("pat", "fallback"),
        [pytest.param(None, True, id="no-pat"), pytest.param("pat-token", False, id="fallback-off")],
    )
    def test_load_repo_raises_without_a_clone_credential(self, gitlab_client, clone_setup, monkeypatch, pat, fallback):
        """No ephemeral token and no usable PAT fails with a named error, not an oauth2:None@ URL or the PAT."""
        repository, clone_from, _ = clone_setup
        gitlab_client.client.private_token = pat
        monkeypatch.setattr(codebase_settings, "GITLAB_PAT_FALLBACK", fallback)

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None),
            pytest.raises(CloneCredentialUnavailableError, match="CODEBASE_GITLAB_PAT_FALLBACK"),
            gitlab_client.load_repo(repository, "main"),
        ):
            pass

        clone_from.assert_not_called()

    @pytest.mark.parametrize(
        "n_failures",
        [
            pytest.param(2, id="mid-window"),
            pytest.param(len(CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS), id="on-final-post-loop-attempt"),
        ],
    )
    def test_load_repo_retries_same_token_through_propagation_lag(self, gitlab_client, clone_setup, n_failures):
        """A freshly minted clone token can be briefly rejected while GitLab propagates its
        authorization; the clone retries the SAME token on the backoff schedule until it lands,
        never re-minting (a new token would hit the same window). Covers success both mid-window and
        on the final post-loop attempt — the loop/final-attempt boundary. Pins the fix for the
        `could not read Username` clone failures (Sentry DAIV-A6 / DAIV-9B)."""
        repository, clone_from, _ = clone_setup
        mock_repo = clone_from.return_value
        backoff = CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS
        auth_error = GitCommandError(
            "git clone", 128, "fatal: could not read Username for 'https://...': terminal prompts disabled"
        )
        # Rejected on the first n_failures attempts, then the authorization propagates.
        clone_from.side_effect = [*(auth_error for _ in range(n_failures)), mock_repo]

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph") as get_token,
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
            patch("codebase.clients.gitlab.client.shutil.rmtree") as mock_rmtree,
            patch("codebase.clients.gitlab.client.time.sleep") as mock_sleep,
            gitlab_client.load_repo(repository, "main") as loaded_repo,
        ):
            assert loaded_repo == mock_repo

        # Same token throughout, minted once, never invalidated/re-minted.
        invalidate.assert_not_called()
        get_token.assert_called_once()
        assert clone_from.call_count == n_failures + 1
        assert all(c.kwargs["env"] == _expected_clone_env("glpat-eph") for c in clone_from.call_args_list)
        assert mock_sleep.call_args_list == [call(delay) for delay in backoff[:n_failures]]
        # The clone dir is cleared before each attempt, so a rejected one's partial clone is gone (git refuses a
        # non-empty target).
        assert _clone_dir_removals(mock_rmtree) == n_failures + 1

    def test_load_repo_remints_after_propagation_window_when_cached_ephemeral_stays_rejected(
        self, gitlab_client, clone_setup
    ):
        """Once the propagation retries are exhausted and the cached ephemeral token still fails
        auth, it is genuinely dead (revoked, project/instance reset) — drop it and re-mint, so it
        can't wedge every clone of this project for the rest of the cache window."""
        repository, clone_from, _ = clone_setup
        mock_repo = clone_from.return_value
        auth_error = GitCommandError(
            "git clone", 128, "remote: HTTP Basic: Access denied\nfatal: Authentication failed for 'https://...'"
        )
        # The stale token fails every propagation attempt (len(backoff) retries + one final);
        # the freshly minted token then clones on its first attempt.
        backoff = CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS
        stale_attempts = len(backoff) + 1
        clone_from.side_effect = [*(auth_error for _ in range(stale_attempts)), mock_repo]

        with (
            patch(
                "codebase.clients.gitlab.client.get_ephemeral_clone_token", side_effect=["glpat-stale", "glpat-fresh"]
            ),
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
            patch("codebase.clients.gitlab.client.shutil.rmtree"),
            patch("codebase.clients.gitlab.client.time.sleep") as mock_sleep,
            gitlab_client.load_repo(repository, "main") as loaded_repo,
        ):
            assert loaded_repo == mock_repo

        invalidate.assert_called_once_with(1)
        assert clone_from.call_count == stale_attempts + 1
        assert clone_from.call_args_list[0].kwargs["env"] == _expected_clone_env("glpat-stale")
        assert clone_from.call_args_list[-1].kwargs["env"] == _expected_clone_env("glpat-fresh")
        # The stale token sleeps the exact documented schedule before the window is declared exhausted;
        # the fresh token then clones on its first attempt, so no further sleeps.
        assert mock_sleep.call_args_list == [call(delay) for delay in backoff]

    def test_load_repo_propagates_when_both_cached_and_fresh_tokens_stay_rejected(self, gitlab_client, clone_setup):
        """The self-heal re-mints at most once: if the fresh token also fails auth through its own
        propagation window, the error propagates rather than looping forever."""
        repository, clone_from, _ = clone_setup
        auth_error = GitCommandError(
            "git clone", 128, "remote: HTTP Basic: Access denied\nfatal: Authentication failed for 'https://...'"
        )
        clone_from.side_effect = auth_error  # every attempt fails

        with (
            patch(
                "codebase.clients.gitlab.client.get_ephemeral_clone_token", side_effect=["glpat-stale", "glpat-fresh"]
            ),
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
            patch("codebase.clients.gitlab.client.time.sleep"),
            pytest.raises(GitCommandError),
            gitlab_client.load_repo(repository, "main"),
        ):
            pass

        invalidate.assert_called_once_with(1)
        # (len(backoff) retries + one final) attempts per token, for the stale and the fresh token.
        assert clone_from.call_count == 2 * (len(CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS) + 1)

    def test_load_repo_remint_falls_back_to_pat_with_single_attempt(self, gitlab_client, clone_setup):
        """If ephemeral provisioning breaks between the two mints, the re-mint resolves to the PAT.
        The PAT is long-lived (an auth rejection is a real misconfiguration, not a propagation blip),
        so it must get a single fail-fast attempt — not the full propagation backoff, which would
        waste ~15s and mislabel the failure as a token-propagation lag."""
        repository, clone_from, _ = clone_setup
        backoff = CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS
        auth_error = GitCommandError(
            "git clone", 128, "remote: HTTP Basic: Access denied\nfatal: Authentication failed for 'https://...'"
        )
        stale_attempts = len(backoff) + 1
        # Stale ephemeral token exhausts its window; the re-minted credential is the PAT and fails too.
        clone_from.side_effect = [auth_error for _ in range(stale_attempts + 1)]

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", side_effect=["glpat-stale", None]),
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
            patch("codebase.clients.gitlab.client.shutil.rmtree"),
            patch("codebase.clients.gitlab.client.time.sleep") as mock_sleep,
            pytest.raises(GitCommandError),
            gitlab_client.load_repo(repository, "main"),
        ):
            pass

        invalidate.assert_called_once_with(1)
        # stale token gets the full window; the PAT gets exactly ONE more attempt (no second window).
        assert clone_from.call_count == stale_attempts + 1
        assert clone_from.call_args_list[-1].kwargs["env"] == _expected_clone_env("pat-token")
        # Only the stale token slept; the PAT attempt adds no further backoff.
        assert mock_sleep.call_args_list == [call(delay) for delay in backoff]

    def test_load_repo_remint_raises_when_pat_fallback_disabled(self, gitlab_client, clone_setup, monkeypatch):
        """If the re-mint after a stale token yields nothing, the fallback-off clone fails without trying the PAT."""
        repository, clone_from, _ = clone_setup
        monkeypatch.setattr(codebase_settings, "GITLAB_PAT_FALLBACK", False)
        stale_attempts = len(CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS) + 1
        clone_from.side_effect = GitCommandError("git clone", 128, "fatal: Authentication failed for 'https://...'")

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", side_effect=["glpat-stale", None]),
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
            patch("codebase.clients.gitlab.client.shutil.rmtree"),
            patch("codebase.clients.gitlab.client.time.sleep"),
            pytest.raises(CloneCredentialUnavailableError),
            gitlab_client.load_repo(repository, "main"),
        ):
            pass

        invalidate.assert_called_once_with(1)
        assert clone_from.call_count == stale_attempts

    def test_load_repo_does_not_retry_when_the_clone_used_the_pat(self, gitlab_client, clone_setup):
        """Re-minting can't fix a clone that already used the PAT directly (no ephemeral token to
        evict), so an auth-rejected PAT clone must surface immediately, not retry."""
        repository, clone_from, _ = clone_setup
        clone_from.side_effect = GitCommandError("git clone", 128, "fatal: Authentication failed for 'https://...'")

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None),
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
            pytest.raises(GitCommandError),
            gitlab_client.load_repo(repository, "main"),
        ):
            pass

        invalidate.assert_not_called()
        assert clone_from.call_count == 1

    def test_get_git_auth_env_reuses_clone_token(self, gitlab_client, clone_setup):
        """Local-mode git (sandbox-disabled publishes) authenticates each invocation with the same
        short-lived clone token the clone used — nothing is persisted in the clone itself."""
        repository, _, _ = clone_setup

        with patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph"):
            auth_env = gitlab_client.get_git_auth_env(repository)

        assert auth_env == GitAuthEnv.for_token(_CLONE_URL, "glpat-eph")

    @pytest.mark.parametrize(
        ("pat", "fallback"),
        [pytest.param(None, True, id="no-pat"), pytest.param("pat-token", False, id="fallback-off")],
    )
    def test_get_git_auth_env_none_when_no_token(self, gitlab_client, clone_setup, caplog, monkeypatch, pat, fallback):
        """No usable token (no ephemeral, and no PAT or the fallback off) means nothing to authenticate
        with — callers get None instead of a bogus header, and a debug line records it so a provisioning
        failure is distinguishable from a genuinely credential-less (public-repo) platform."""
        repository, _, _ = clone_setup
        gitlab_client.client.private_token = pat
        monkeypatch.setattr(codebase_settings, "GITLAB_PAT_FALLBACK", fallback)

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None),
            caplog.at_level(logging.DEBUG, logger="daiv.clients"),
        ):
            assert gitlab_client.get_git_auth_env(repository) is None

        assert "No git credential resolved for group/repo" in caplog.text

    def test_load_repo_does_not_retry_non_auth_clone_failures(self, gitlab_client, clone_setup):
        """A missing branch (or any non-auth 128) won't be fixed by a fresh credential, so it must
        not trigger the token-rotation retry; ref-not-found errors surface as CloneRefNotFoundError."""
        from codebase.exceptions import CloneRefNotFoundError

        repository, clone_from, _ = clone_setup
        clone_from.side_effect = GitCommandError(
            "git clone", 128, "fatal: Remote branch nope not found in upstream origin"
        )

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph"),
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
            pytest.raises(CloneRefNotFoundError),
            gitlab_client.load_repo(repository, "main"),
        ):
            pass

        invalidate.assert_not_called()
        assert clone_from.call_count == 1

    def test_load_repo_raises_clone_ref_not_found_when_branch_gone(self, gitlab_client, clone_setup):
        """A merged-and-deleted branch surfaces as CloneRefNotFoundError, not a raw GitCommandError,
        and is not retried (it is not an auth failure)."""
        from codebase.exceptions import CloneRefNotFoundError

        repository, clone_from, _ = clone_setup
        clone_from.side_effect = GitCommandError(
            "git clone", 128, "fatal: Remote branch gone-branch not found in upstream origin"
        )

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph"),
            patch("codebase.clients.gitlab.client.time.sleep"),
            pytest.raises(CloneRefNotFoundError) as exc_info,
            gitlab_client.load_repo(repository, "gone-branch"),
        ):
            pass

        assert exc_info.value.ref == "gone-branch"
        assert exc_info.value.repo_slug == "group/repo"
        assert clone_from.call_count == 1

    @pytest.mark.parametrize(
        ("listing", "exists"),
        [
            pytest.param("abc123\trefs/heads/main\n", True, id="listed"),
            pytest.param("", False, id="absent"),
            pytest.param("abc123\trefs/heads/x/refs/heads/main\n", False, id="tail-match-only"),
        ],
    )
    def test_probe_branch_asks_the_remote_with_the_clone_token(self, gitlab_client, clone_setup, listing, exists):
        repository, clone_from, _ = clone_setup

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph"),
            patch("codebase.clients.gitlab.client.Git") as git,
        ):
            git.return_value.ls_remote.return_value = listing
            assert gitlab_client.probe_branch(repository, "main") is exists

        git.return_value.update_environment.assert_called_once_with(
            **GitAuthEnv.for_token(_CLONE_URL, "glpat-eph").as_env()
        )
        git.return_value.ls_remote.assert_called_once_with("--heads", _CLONE_URL, "refs/heads/main")
        clone_from.assert_not_called()

    def test_probe_branch_heals_a_dead_cached_token_before_the_sandbox_gets_it(self, gitlab_client, clone_setup):
        repository, _, _ = clone_setup
        stale_attempts = len(CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS) + 1

        with (
            patch(
                "codebase.clients.gitlab.client.get_ephemeral_clone_token", side_effect=["glpat-stale", "glpat-fresh"]
            ),
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
            patch("codebase.clients.gitlab.client.time.sleep"),
            patch("codebase.clients.gitlab.client.Git") as git,
        ):
            git.return_value.ls_remote.side_effect = [
                *(_PROBE_AUTH_ERROR for _ in range(stale_attempts)),
                "abc123\trefs/heads/main\n",
            ]
            assert gitlab_client.probe_branch(repository, "main") is True

        invalidate.assert_called_once_with(1)
        assert git.return_value.update_environment.call_args_list[-1] == call(
            **GitAuthEnv.for_token(_CLONE_URL, "glpat-fresh").as_env()
        )

    def test_a_probe_whose_fresh_token_is_also_rejected_raises_without_a_clone(self, gitlab_client, clone_setup):
        """The clone would sit through the same propagation wait and re-mint before failing alike."""
        repository, clone_from, _ = clone_setup

        with (
            patch(
                "codebase.clients.gitlab.client.get_ephemeral_clone_token", side_effect=["glpat-stale", "glpat-fresh"]
            ),
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
            patch("codebase.clients.gitlab.client.time.sleep"),
            patch("codebase.clients.gitlab.client.Git") as git,
            pytest.raises(GitCommandError),
        ):
            git.return_value.ls_remote.side_effect = _PROBE_AUTH_ERROR
            gitlab_client.probe_branch(repository, "main")

        invalidate.assert_called_once_with(1)
        clone_from.assert_not_called()

    def test_a_failed_probe_reads_as_no_branch(self, gitlab_client, clone_setup):
        repository, _, _ = clone_setup

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph"),
            patch("codebase.clients.gitlab.client.Git") as git,
        ):
            git.return_value.ls_remote.side_effect = GitCommandError("git ls-remote", 128, "fatal: unable to access")
            assert gitlab_client.probe_branch(repository, "main") is False

    @pytest.mark.parametrize(
        ("state", "merged", "closed"), [("merged", True, False), ("opened", False, False), ("closed", False, True)]
    )
    def test_get_merge_request_maps_its_state(self, gitlab_client, state, merged, closed):
        """get_merge_request maps GitLab's ``state`` onto ``MergeRequest.merged`` and ``closed``, which the
        merged-MR skip guard and the merge request job checks read."""

        def _mr(state):
            mock_mr = Mock()
            mock_mr.get_id.return_value = 7
            mock_mr.source_branch = "feat-x"
            mock_mr.target_branch = "main"
            mock_mr.title = "feat: add x"
            mock_mr.description = "details"
            mock_mr.labels = []
            mock_mr.web_url = "https://gitlab.com/group/repo/-/merge_requests/7"
            mock_mr.sha = "abc123"
            mock_mr.author = {"id": 1, "username": "alice", "name": "Alice"}
            mock_mr.state = state
            mock_mr.work_in_progress = False
            return mock_mr

        mock_project = Mock()
        gitlab_client.client.projects.get.return_value = mock_project

        mock_project.mergerequests.get.return_value = _mr(state)
        merge_request = gitlab_client.get_merge_request("group/repo", 7)
        assert (merge_request.merged, merge_request.closed) == (merged, closed)

    @pytest.mark.parametrize(
        ("noteable", "fetch", "noteable_type"),
        [("issues", "get_issue_note", "Issue"), ("mergerequests", "get_merge_request_note", "MergeRequest")],
    )
    def test_a_note_is_read_by_its_id(self, gitlab_client, noteable, fetch, noteable_type):
        mock_project = Mock()
        gitlab_client.client.projects.get.return_value = mock_project
        notes = getattr(mock_project, noteable).get.return_value.notes
        notes.get.return_value = Mock(
            attributes={
                "id": 12,
                "body": "@daiv please",
                "type": "DiscussionNote",
                "noteable_type": noteable_type,
                "system": False,
                "resolvable": False,
                "author": {"id": 2, "username": "bob", "name": "Bob"},
            }
        )

        note = getattr(gitlab_client, fetch)("group/repo", 7, 12)

        notes.get.assert_called_once_with(12)
        assert (note.id, note.body, note.author.username) == (12, "@daiv please", "bob")

    def test_the_labeler_is_whoever_last_added_one_of_the_labels(self, gitlab_client):
        mock_project = Mock()
        gitlab_client.client.projects.get.return_value = mock_project
        events = mock_project.issues.get.return_value.resourcelabelevents.list
        events.return_value = [
            Mock(id=3, action="add", label={"name": "daiv"}, user={"id": 5, "username": "carol", "name": "Carol"}),
            Mock(id=1, action="add", label={"name": "DAIV"}, user={"id": 2, "username": "bob", "name": "Bob"}),
            Mock(id=4, action="add", label={"name": "bug"}, user={"id": 6, "username": "dan", "name": "Dan"}),
            Mock(id=5, action="remove", label={"name": "daiv"}, user={"id": 2, "username": "bob", "name": "Bob"}),
            Mock(id=6, action="add", label=None, user={"id": 7, "username": "erin", "name": "Erin"}),
        ]

        labeler = gitlab_client.get_issue_labeler("group/repo", 7, ["daiv", "daiv-max"])

        mock_project.issues.get.assert_called_once_with(7, lazy=True)
        assert (labeler.id, labeler.username) == (5, "carol")

    def test_an_issue_no_one_added_the_labels_to_has_no_labeler(self, gitlab_client):
        mock_project = Mock()
        gitlab_client.client.projects.get.return_value = mock_project
        mock_project.issues.get.return_value.resourcelabelevents.list.return_value = [
            Mock(id=1, action="add", label={"name": "bug"}, user={"id": 6, "username": "dan", "name": "Dan"})
        ]

        assert gitlab_client.get_issue_labeler("group/repo", 7, ["daiv"]) is None

    def test_create_merge_request_inline_discussion_sends_position_payload(self, gitlab_client):
        """create_merge_request_inline_discussion must pass body + position dict to discussions.create."""
        mock_project = Mock()
        mock_mr = Mock()
        mock_discussion = Mock()
        mock_discussion.id = "disc-abc"
        mock_project.mergerequests.get.return_value = mock_mr
        mock_mr.discussions.create.return_value = mock_discussion
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.create_merge_request_inline_discussion(
            repo_id="group/repo", merge_request_id=5, body="This looks wrong.", position=_POSITION
        )

        assert result == "disc-abc"
        mock_project.mergerequests.get.assert_called_once_with(5, lazy=True)
        mock_mr.discussions.create.assert_called_once_with({"body": "This looks wrong.", "position": _POSITION})

    def test_create_merge_request_inline_discussion_returns_discussion_id(self, gitlab_client):
        """The returned value must be the discussion ID string from GitLab."""
        mock_project = Mock()
        mock_mr = Mock()
        mock_discussion = Mock()
        mock_discussion.id = "unique-id-xyz"
        mock_project.mergerequests.get.return_value = mock_mr
        mock_mr.discussions.create.return_value = mock_discussion
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.create_merge_request_inline_discussion("ns/proj", 99, "body text", _POSITION)

        assert result == "unique-id-xyz"

    @staticmethod
    def _merge_request_mock(source_branch="feat/x", *, source_project_id=10, target_project_id=10):
        """A GitLab merge request object shaped for `_serialize_merge_request`."""
        mock_mr = Mock(source_project_id=source_project_id, target_project_id=target_project_id)
        mock_mr.get_id.return_value = 42
        mock_mr.source_branch = source_branch
        mock_mr.target_branch = "main"
        mock_mr.title = "Title"
        mock_mr.description = "Desc"
        mock_mr.labels = ["daiv"]
        mock_mr.web_url = "https://gitlab.com/group/repo/-/merge_requests/42"
        mock_mr.sha = "deadbeef"
        mock_mr.author = {"id": 1, "username": "daiv", "name": "DAIV"}
        mock_mr.work_in_progress = False
        return mock_mr

    def test_get_merge_request_reads_a_null_description_as_empty(self, gitlab_client):
        mock_mr = self._merge_request_mock()
        mock_mr.description = None
        gitlab_client.client.projects.get.return_value.mergerequests.get.return_value = mock_mr

        assert gitlab_client.get_merge_request("group/repo", 42).description == ""

    @staticmethod
    def _branch_missing_error():
        """The 400 GitLab raises when a just-pushed branch isn't visible to MR-create yet."""
        return GitlabCreateError(error_message={"source_branch": ["does not exist"]}, response_code=400)

    def test_update_or_create_merge_request_retries_past_branch_visibility_race(self, gitlab_client):
        """A just-pushed branch can be briefly invisible to MR-create; retry on the documented backoff until it lands.

        Drives a failure for every backoff step then a success, so it pins both that the eventual MR is
        returned/serialized and that the waits follow the exact schedule the module comment promises.
        """
        backoff = MERGE_REQUEST_BRANCH_VISIBILITY_RETRY_BACKOFF_SECONDS
        mock_project = Mock()
        mock_project.mergerequests.create.side_effect = [
            *(self._branch_missing_error() for _ in backoff),
            self._merge_request_mock(source_branch="feat/x"),
        ]
        gitlab_client.client.projects.get.return_value = mock_project

        with patch("codebase.clients.gitlab.client.time.sleep") as mock_sleep:
            result = gitlab_client.update_or_create_merge_request(
                repo_id="group/repo", source_branch="feat/x", target_branch="main", title="Title", description="Desc"
            )

        assert result.source_branch == "feat/x"
        assert mock_sleep.call_args_list == [call(delay) for delay in backoff]

    def test_update_or_create_merge_request_raises_when_branch_genuinely_missing(self, gitlab_client):
        """If the branch stays invisible past the retry budget AND is genuinely absent, the create error surfaces."""
        mock_project = Mock()
        mock_project.mergerequests.create.side_effect = self._branch_missing_error()
        mock_project.branches.get.side_effect = GitlabGetError(response_code=404)
        gitlab_client.client.projects.get.return_value = mock_project

        with patch("codebase.clients.gitlab.client.time.sleep"), pytest.raises(GitlabCreateError):
            gitlab_client.update_or_create_merge_request(
                repo_id="group/repo", source_branch="feat/x", target_branch="main", title="Title", description="Desc"
            )

        # One attempt per backoff step, plus the final attempt after the retries are exhausted.
        expected_attempts = len(MERGE_REQUEST_BRANCH_VISIBILITY_RETRY_BACKOFF_SECONDS) + 1
        assert mock_project.mergerequests.create.call_count == expected_attempts

    def test_update_or_create_merge_request_degrades_when_branch_pushed_but_mr_pending(self, gitlab_client, caplog):
        """Branch exists on the remote but MR-create still can't see it past the budget -> degrade, don't fail.

        This is GitLab's post-push branch-visibility lag outliving the retry budget: the push succeeded
        (``branches.get`` resolves), so we raise the recoverable pending error rather than the raw 400 the
        caller would treat as a fatal job failure.
        """
        mock_project = Mock()
        mock_project.mergerequests.create.side_effect = self._branch_missing_error()
        mock_project.branches.get.return_value = Mock()  # branch resolves -> it really is pushed
        gitlab_client.client.projects.get.return_value = mock_project

        with (
            patch("codebase.clients.gitlab.client.time.sleep"),
            caplog.at_level("ERROR", logger="daiv.clients"),
            pytest.raises(MergeRequestBranchNotVisibleError) as exc,
        ):
            gitlab_client.update_or_create_merge_request(
                repo_id="group/repo", source_branch="feat/x", target_branch="main", title="Title", description="Desc"
            )

        assert exc.value.source_branch == "feat/x"
        mock_project.branches.get.assert_called_once_with("feat/x")
        assert "feat/x" in caplog.text

    def test_update_or_create_merge_request_reraises_unrelated_400_on_final_attempt(self, gitlab_client):
        """A non-branch-visibility 400 surfacing only on the final attempt must NOT degrade to pending.

        Guards the fix's worst failure mode: a real error misclassified as "MR pending". The branch is
        never probed because the final error isn't the branch-missing signature.
        """
        backoff = MERGE_REQUEST_BRANCH_VISIBILITY_RETRY_BACKOFF_SECONDS
        mock_project = Mock()
        mock_project.mergerequests.create.side_effect = [
            *(self._branch_missing_error() for _ in backoff),
            GitlabCreateError(error_message={"title": ["can't be blank"]}, response_code=400),
        ]
        gitlab_client.client.projects.get.return_value = mock_project

        with patch("codebase.clients.gitlab.client.time.sleep"), pytest.raises(GitlabCreateError) as exc:
            gitlab_client.update_or_create_merge_request(
                repo_id="group/repo", source_branch="feat/x", target_branch="main", title="Title", description="Desc"
            )

        assert not isinstance(exc.value, MergeRequestBranchNotVisibleError)
        mock_project.branches.get.assert_not_called()

    def test_update_or_create_merge_request_reraises_create_error_when_branch_probe_fails(self, gitlab_client):
        """If the branch-existence probe itself fails (e.g. a transport error), the original create error
        surfaces — not the incidental probe error, and not a false "MR pending"."""
        mock_project = Mock()
        mock_project.mergerequests.create.side_effect = self._branch_missing_error()
        mock_project.branches.get.side_effect = ConnectionError("boom")
        gitlab_client.client.projects.get.return_value = mock_project

        with patch("codebase.clients.gitlab.client.time.sleep"), pytest.raises(GitlabCreateError) as exc:
            gitlab_client.update_or_create_merge_request(
                repo_id="group/repo", source_branch="feat/x", target_branch="main", title="Title", description="Desc"
            )

        assert not isinstance(exc.value, MergeRequestBranchNotVisibleError)

    @pytest.mark.parametrize(
        ("side_effect", "expected"),
        [
            pytest.param(None, True, id="branch-present"),
            pytest.param(GitlabGetError(response_code=404), False, id="gitlab-error-not-confirmed"),
            pytest.param(ConnectionError("boom"), False, id="transport-error-not-confirmed"),
        ],
    )
    def test_branch_exists_is_fail_safe(self, side_effect, expected):
        """Present -> True; any lookup failure (SDK or unwrapped transport) -> "not confirmed" (False)."""
        mock_project = Mock()
        if side_effect is not None:
            mock_project.branches.get.side_effect = side_effect
        assert GitLabClient._branch_exists(mock_project, "feat/x") is expected
        mock_project.branches.get.assert_called_once_with("feat/x")

    def test_update_or_create_merge_request_does_not_retry_unrelated_400(self, gitlab_client):
        """A 400 that isn't the branch-visibility race must fail fast (no retry/sleep)."""
        mock_project = Mock()
        mock_project.mergerequests.create.side_effect = GitlabCreateError(
            error_message={"title": ["can't be blank"]}, response_code=400
        )
        gitlab_client.client.projects.get.return_value = mock_project

        with patch("codebase.clients.gitlab.client.time.sleep") as mock_sleep, pytest.raises(GitlabCreateError):
            gitlab_client.update_or_create_merge_request(
                repo_id="group/repo", source_branch="feat/x", target_branch="main", title="Title", description="Desc"
            )

        mock_project.mergerequests.create.assert_called_once()
        mock_sleep.assert_not_called()

    def _project_with_conflicting_merge_request(self, gitlab_client) -> tuple[Mock, Mock]:
        """A project whose create answers 409 for an open merge request, returned with that merge request."""
        mock_project = Mock()
        mock_project.mergerequests.create.side_effect = GitlabCreateError(
            error_message="Another open merge request already exists", response_code=409
        )
        existing_mr = self._merge_request_mock(source_branch="feat/x")
        mock_project.mergerequests.list.return_value.next.return_value = existing_mr
        gitlab_client.client.projects.get.return_value = mock_project
        return mock_project, existing_mr

    def test_update_or_create_merge_request_updates_existing_on_conflict(self, gitlab_client):
        """A 409 means an MR already exists for this branch pair -> update it in place, no retry."""
        mock_project, existing_mr = self._project_with_conflicting_merge_request(gitlab_client)

        with patch("codebase.clients.gitlab.client.time.sleep") as mock_sleep:
            result = gitlab_client.update_or_create_merge_request(
                repo_id="group/repo",
                source_branch="feat/x",
                target_branch="main",
                title="New Title",
                description="New Desc",
                labels=["daiv"],
            )

        assert result.source_branch == "feat/x"
        existing_mr.save.assert_called_once()
        mock_project.mergerequests.create.assert_called_once()
        mock_sleep.assert_not_called()

    def test_update_or_create_merge_request_keeps_an_existing_one_in_the_requested_draft_state(self, gitlab_client):
        mock_project, existing_mr = self._project_with_conflicting_merge_request(gitlab_client)

        gitlab_client.update_or_create_merge_request(
            repo_id="group/repo",
            source_branch="feat/x",
            target_branch="main",
            title="feat: add x",
            description="Desc",
            as_draft=True,
        )

        assert existing_mr.title == "Draft: feat: add x"
        assert mock_project.mergerequests.list.call_args.kwargs["state"] == "opened"

    def test_update_or_create_merge_request_opens_a_draft_through_the_title(self, gitlab_client):
        """GitLab's create API has no draft parameter: the title prefix is its only draft switch."""
        mock_project = Mock()
        mock_project.mergerequests.create.return_value = self._merge_request_mock()
        gitlab_client.client.projects.get.return_value = mock_project

        gitlab_client.update_or_create_merge_request(
            repo_id="group/repo",
            source_branch="feat/x",
            target_branch="main",
            title="feat: add x",
            description="Desc",
            as_draft=True,
        )

        assert mock_project.mergerequests.create.call_args.args[0]["title"] == "Draft: feat: add x"

    @staticmethod
    def _gitlab_serving_merge_request(gitlab_client, *, title: str, draft: bool) -> Gitlab:
        """A real python-gitlab client over a stubbed transport, so a test can assert the update's PUT body."""
        attributes = {
            "iid": 42,
            "title": title,
            "description": "Desc",
            "source_branch": "feat/x",
            "target_branch": "main",
            "labels": [],
            "web_url": "https://gitlab.com/group/repo/-/merge_requests/42",
            "sha": "deadbeef",
            "author": {"id": 1, "username": "alice", "name": "Alice"},
            "work_in_progress": draft,
            "source_project_id": 10,
            "target_project_id": 10,
        }
        gl = Gitlab("https://gitlab.com", private_token="test-token")  # noqa: S106
        gl.http_get = Mock(return_value=attributes)
        gl.http_put = Mock(return_value=attributes)
        gitlab_client.client.projects.get.return_value = gl.projects.get("group/repo", lazy=True)
        return gl

    def test_update_merge_request_marks_a_draft_ready_through_the_title(self, gitlab_client):
        """GitLab answers 400 to an update carrying only a draft flag: the title prefix is its only draft switch."""
        gl = self._gitlab_serving_merge_request(gitlab_client, title="Draft: feat: add x", draft=True)

        gitlab_client.update_merge_request("group/repo", 42, as_draft=False)

        assert gl.http_put.call_args.kwargs["post_data"] == {"title": "feat: add x"}

    @pytest.mark.parametrize(("title", "draft"), [("Draft: feat: add x", True), ("feat: add x", False)])
    def test_update_merge_request_already_in_the_requested_draft_state_sends_nothing(self, gitlab_client, title, draft):
        gl = self._gitlab_serving_merge_request(gitlab_client, title=title, draft=draft)

        gitlab_client.update_merge_request("group/repo", 42, as_draft=draft)

        gl.http_put.assert_not_called()

    @pytest.mark.parametrize(
        "title",
        [
            pytest.param("Draft:", id="title-is-only-the-prefix"),
            pytest.param("WIP: feat: add x", id="prefix-of-an-older-gitlab"),
        ],
    )
    def test_update_merge_request_warns_when_the_title_cannot_mark_a_draft_ready(self, gitlab_client, title, caplog):
        gl = self._gitlab_serving_merge_request(gitlab_client, title=title, draft=True)

        with caplog.at_level("WARNING", logger="daiv.clients"):
            gitlab_client.update_merge_request("group/repo", 42, as_draft=False)

        gl.http_put.assert_not_called()
        assert [record.levelname for record in caplog.records] == ["WARNING"]
        assert "group/repo!42" in caplog.text

    def test_update_merge_request_keeps_a_new_title_in_the_requested_draft_state(self, gitlab_client):
        gl = self._gitlab_serving_merge_request(gitlab_client, title="Draft: feat: add x", draft=True)

        gitlab_client.update_merge_request("group/repo", 42, as_draft=True, title="feat: add y")

        assert gl.http_put.call_args.kwargs["post_data"] == {"title": "Draft: feat: add y"}

    @pytest.mark.parametrize(
        ("error_message", "response_code", "expected"),
        [
            # The real post-push race: GitLab surfaces the parsed body as a dict.
            pytest.param({"source_branch": ["does not exist"]}, 400, True, id="dict-body-is-the-race"),
            # python-gitlab can also surface the body as a str; the docstring promises this works.
            pytest.param("{'source_branch': ['does not exist']}", 400, True, id="str-body-is-the-race"),
            # Non-400 codes short-circuit before the body is inspected (409 must reach the update path).
            pytest.param({"source_branch": ["does not exist"]}, 409, False, id="conflict-short-circuits"),
            pytest.param({"source_branch": ["does not exist"]}, 404, False, id="not-found-short-circuits"),
            # Unrelated 400s must not retry.
            pytest.param({"title": ["can't be blank"]}, 400, False, id="unrelated-400"),
            # Both substrings are required: mentioning the field without "does not exist" must not fire...
            pytest.param({"source_branch": ["already exists"]}, 400, False, id="source-branch-but-not-missing"),
            # ...nor "does not exist" without naming source_branch.
            pytest.param("target_branch does not exist", 400, False, id="missing-but-not-source-branch"),
        ],
    )
    def test_is_source_branch_missing_error(self, error_message, response_code, expected):
        """The retry predicate fires only on a 400 whose body names source_branch AND says it's missing."""
        error = GitlabCreateError(error_message=error_message, response_code=response_code)
        assert _is_source_branch_missing_error(error) is expected

    def test_get_merge_request_diff_stats_standard_diff(self, gitlab_client):
        """Test diff stats parsing with a standard unified diff."""
        mock_project = Mock()
        mock_mr = Mock()
        mock_mr.changes.return_value = {
            "changes": [
                {
                    "diff": (
                        "@@ -1,3 +1,4 @@\n"
                        " unchanged line\n"
                        "-removed line\n"
                        "+added line 1\n"
                        "+added line 2\n"
                        " another unchanged\n"
                    )
                }
            ]
        }
        mock_project.mergerequests.get.return_value = mock_mr
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.get_merge_request_diff_stats("group/repo", 1)

        assert result == MergeRequestDiffStats(lines_added=2, lines_removed=1, files_changed=1)

    def test_get_merge_request_diff_stats_excludes_diff_headers(self, gitlab_client):
        """Test that +++ and --- diff headers are not counted as added/removed lines."""
        mock_project = Mock()
        mock_mr = Mock()
        mock_mr.changes.return_value = {
            "changes": [{"diff": ("--- a/foo.py\n+++ b/foo.py\n@@ -1,2 +1,2 @@\n-old\n+new\n")}]
        }
        mock_project.mergerequests.get.return_value = mock_mr
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.get_merge_request_diff_stats("group/repo", 1)

        assert result.lines_added == 1
        assert result.lines_removed == 1

    def test_get_merge_request_diff_stats_multiple_files(self, gitlab_client):
        """Test diff stats across multiple changed files."""
        mock_project = Mock()
        mock_mr = Mock()
        mock_mr.changes.return_value = {
            "changes": [{"diff": "@@ -1 +1 @@\n-a\n+b\n"}, {"diff": "@@ -1 +1,3 @@\n-x\n+y\n+z\n+w\n"}]
        }
        mock_project.mergerequests.get.return_value = mock_mr
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.get_merge_request_diff_stats("group/repo", 1)

        assert result.lines_added == 4
        assert result.lines_removed == 2
        assert result.files_changed == 2

    def test_get_merge_request_diff_stats_empty_diff(self, gitlab_client):
        """Test diff stats when a file change has an empty diff (e.g., binary file)."""
        mock_project = Mock()
        mock_mr = Mock()
        mock_mr.changes.return_value = {"changes": [{"diff": ""}]}
        mock_project.mergerequests.get.return_value = mock_mr
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.get_merge_request_diff_stats("group/repo", 1)

        assert result.lines_added == 0
        assert result.lines_removed == 0
        assert result.files_changed == 1

    def test_get_merge_request_diff_stats_no_changes(self, gitlab_client):
        """Test diff stats with no file changes."""
        mock_project = Mock()
        mock_mr = Mock()
        mock_mr.changes.return_value = {"changes": []}
        mock_project.mergerequests.get.return_value = mock_mr
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.get_merge_request_diff_stats("group/repo", 1)

        assert result == MergeRequestDiffStats(lines_added=0, lines_removed=0, files_changed=0)

    def test_get_merge_request_diff_stats_overflow_still_returns_partial(self, gitlab_client):
        """Test that overflow flag logs a warning but still returns partial stats."""
        mock_project = Mock()
        mock_mr = Mock()
        mock_mr.changes.return_value = {"overflow": True, "changes": [{"diff": "@@ -1 +1 @@\n-old\n+new\n"}]}
        mock_project.mergerequests.get.return_value = mock_mr
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.get_merge_request_diff_stats("group/repo", 1)

        assert result.lines_added == 1
        assert result.lines_removed == 1
        assert result.files_changed == 1

    def test_get_merge_request_diff_stats_only_additions(self, gitlab_client):
        """Test diff stats for a new file with only additions."""
        mock_project = Mock()
        mock_mr = Mock()
        mock_mr.changes.return_value = {"changes": [{"diff": "@@ -0,0 +1,3 @@\n+line1\n+line2\n+line3\n"}]}
        mock_project.mergerequests.get.return_value = mock_mr
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.get_merge_request_diff_stats("group/repo", 1)

        assert result.lines_added == 3
        assert result.lines_removed == 0

    @staticmethod
    def _recording_gitlab(gitlab_client, *, commits=(), total=None):
        """A real python-gitlab client whose requests are recorded and answered from ``commits``."""
        gl = Gitlab("https://gitlab.example", private_token="t")  # noqa: S106
        requests_made = []

        def answer(verb, path, query_data=None, **kwargs):
            requests_made.append((verb, path.removeprefix("https://gitlab.example/api/v4"), kwargs.get("per_page")))
            response = requests.Response()
            response.status_code = 200
            response.headers["Content-Type"] = "application/json"
            if path.endswith("/changes"):
                response._content = b'{"changes": []}'
            else:
                response._content = json.dumps(list(commits)).encode()
                if total is not None:
                    response.headers["x-total"] = str(total)
                    response.headers["Link"] = f'<https://gitlab.example/api/v4{path}?page=2>; rel="next"'
            return response

        gl.http_request = answer
        gitlab_client.client = gl
        return requests_made

    def test_get_merge_request_commits_lists_one_page_without_getting_the_merge_request(self, gitlab_client):
        requests_made = self._recording_gitlab(
            gitlab_client,
            commits=[{"id": "abc123", "author_email": "dev@example.com"}, {"id": "def456", "author_email": None}],
        )

        result = gitlab_client.get_merge_request_commits("group/repo", 1)

        assert requests_made == [("get", "/projects/group%2Frepo/merge_requests/1/commits", 100)]
        assert result == [
            MergeRequestCommit(sha="abc123", author_email="dev@example.com"),
            MergeRequestCommit(sha="def456", author_email=""),
        ]

    def test_get_merge_request_commits_caps_at_100_without_reading_the_next_page(self, gitlab_client, caplog):
        requests_made = self._recording_gitlab(
            gitlab_client, commits=[{"id": f"sha{i}", "author_email": "dev@example.com"} for i in range(100)], total=150
        )

        with caplog.at_level(logging.WARNING, logger="daiv.clients"):
            result = gitlab_client.get_merge_request_commits("group/repo", 1)

        assert [commit.sha for commit in result] == [f"sha{i}" for i in range(100)]
        assert len(requests_made) == 1
        assert "has 150 commits, capping at 100" in caplog.text

    def test_get_merge_request_diff_stats_requests_only_the_changes(self, gitlab_client):
        requests_made = self._recording_gitlab(gitlab_client)

        gitlab_client.get_merge_request_diff_stats("group/repo", 1)

        assert requests_made == [("get", "/projects/group%2Frepo/merge_requests/1/changes", None)]

    def test_get_commit_line_stats_reads_the_commit(self, gitlab_client):
        mock_project = Mock()
        mock_project.commits.get.return_value = Mock(stats={"additions": 10, "deletions": 5})
        gitlab_client.client.projects.get.return_value = mock_project

        assert gitlab_client.get_commit_line_stats("group/repo", "abc123") == (10, 5)
        mock_project.commits.get.assert_called_once_with("abc123")

    def test_get_commit_line_stats_counts_missing_stats_as_zero(self, gitlab_client):
        gitlab_client.client.projects.get.return_value.commits.get.return_value = Mock(stats=None)

        assert gitlab_client.get_commit_line_stats("group/repo", "abc123") == (0, 0)

    def test_get_commit_line_stats_counts_a_failed_commit_as_zero(self, gitlab_client):
        gitlab_client.client.projects.get.return_value.commits.get.side_effect = GitlabGetError("404")

        assert gitlab_client.get_commit_line_stats("group/repo", "abc123") == (0, 0)

    def test_list_repositories_orders_by_last_activity_desc(self, gitlab_client):
        """`list_repositories` passes ``order_by=last_activity_at, sort=desc`` so recent projects surface first."""
        gitlab_client.client.projects.list.return_value = iter([])

        gitlab_client.list_repositories()

        _, kwargs = gitlab_client.client.projects.list.call_args
        assert kwargs["order_by"] == "last_activity_at"
        assert kwargs["sort"] == "desc"

    @pytest.mark.parametrize(
        ("slugs", "limit", "expected"),
        [
            # A listing ordered by a mutable key (last_activity_at) can surface the same project on
            # two pages, so `list_repositories` returns one entry per slug.
            pytest.param(["g/a", "g/b", "g/a"], None, ["g/a", "g/b"], id="dedupes-repeated-slugs"),
            # `limit` bounds unique repos, not raw rows: a duplicate must not consume a slot.
            pytest.param(["g/a", "g/a", "g/b"], 2, ["g/a", "g/b"], id="limit-counts-unique-slugs"),
        ],
    )
    def test_list_repositories_dedupes_by_slug(self, gitlab_client, slugs, limit, expected):
        gitlab_client.client.projects.list.return_value = iter([_gl_project(s) for s in slugs])

        assert [r.slug for r in gitlab_client.list_repositories(limit=limit)] == expected

    def test_list_repositories_carries_last_activity(self, gitlab_client):
        gitlab_client.client.projects.list.return_value = iter([_gl_project("g/a")])

        [repo] = gitlab_client.list_repositories()

        assert repo.activity_at == datetime(2026, 11, 20, 10, tzinfo=UTC)

    def test_get_repository_says_when_gitlab_hides_the_code(self, gitlab_client):
        gitlab_client.client.projects.get.return_value = Project(MagicMock(), {"id": 5, "path_with_namespace": "g/a"})

        with pytest.raises(RepositoryCodeHiddenError):
            gitlab_client.get_repository("g/a")

    def test_get_repository_languages_rounds_percentages(self, gitlab_client):
        project = gitlab_client.client.projects.get.return_value
        project.languages.return_value = {"Python": 72.456, "HTML": 27.544}

        assert gitlab_client.get_repository_languages("g/r") == {"Python": 72.5, "HTML": 27.5}
        gitlab_client.client.projects.get.assert_called_once_with("g/r", lazy=True)

    @pytest.mark.parametrize("status", [403, 404])
    def test_get_repository_languages_unavailable_is_empty(self, gitlab_client, status):
        project = gitlab_client.client.projects.get.return_value
        project.languages.side_effect = GitlabGetError("nope", response_code=status)

        assert gitlab_client.get_repository_languages("g/r") == {}

    def test_get_repository_languages_server_error_raises(self, gitlab_client):
        project = gitlab_client.client.projects.get.return_value
        project.languages.side_effect = GitlabGetError("boom", response_code=500)

        with pytest.raises(GitlabGetError):
            gitlab_client.get_repository_languages("g/r")

    def test_list_branches_passes_search_and_per_page(self, gitlab_client):
        """`list_branches` forwards `search` and caps `per_page` at `limit`."""
        mock_project = Mock()
        mock_branch = Mock()
        mock_branch.name = "feat/one"
        mock_project.branches.list.return_value = iter([mock_branch])
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.list_branches("group/repo", search="feat", limit=10)

        assert result == ["feat/one"]
        gitlab_client.client.projects.get.assert_called_once_with("group/repo", lazy=True)
        mock_project.branches.list.assert_called_once_with(
            iterator=True, per_page=10, sort="updated_desc", search="feat"
        )

    def test_list_branches_without_search_omits_search_kwarg(self, gitlab_client):
        """Omitting `search` means no `search=` is passed to GitLab (returns all)."""
        mock_project = Mock()
        mock_project.branches.list.return_value = iter([])
        gitlab_client.client.projects.get.return_value = mock_project

        gitlab_client.list_branches("group/repo")

        mock_project.branches.list.assert_called_once_with(iterator=True, per_page=20, sort="updated_desc")

    def test_list_branches_respects_limit(self, gitlab_client):
        """Iterator yields more than `limit`; result is truncated to `limit`."""
        mock_project = Mock()
        branches = []
        for name in ("a", "b", "c", "d"):
            branch = Mock()
            branch.name = name
            branches.append(branch)
        mock_project.branches.list.return_value = iter(branches)
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.list_branches("group/repo", limit=2)

        assert result == ["a", "b"]

    def test_list_branches_caps_per_page_at_100(self, gitlab_client):
        """GitLab's per_page maximum is 100; values above are clamped."""
        mock_project = Mock()
        mock_project.branches.list.return_value = iter([])
        gitlab_client.client.projects.get.return_value = mock_project

        gitlab_client.list_branches("group/repo", limit=500)

        _, kwargs = mock_project.branches.list.call_args
        assert kwargs["per_page"] == 100

    def test_get_merge_request_by_branches_returns_first_open_match(self, gitlab_client):
        """When an open MR exists for the source branch, return the serialized MR."""
        mock_project = Mock()
        mock_mr = self._merge_request_mock()
        mock_project.mergerequests.list.return_value = iter([mock_mr])
        gitlab_client.client.projects.get.return_value = mock_project
        sentinel = Mock(name="serialized")
        with patch.object(gitlab_client, "_serialize_merge_request", return_value=sentinel) as serialize:
            result = gitlab_client.get_merge_request_by_branches("group/repo", "feat-x")

        assert result is sentinel
        mock_project.mergerequests.list.assert_called_once_with(
            source_branch="feat-x", state="opened", order_by="created_at", sort="asc", iterator=True
        )
        assert "target_branch" not in mock_project.mergerequests.list.call_args.kwargs
        serialize.assert_called_once_with("group/repo", mock_mr)

    def test_get_merge_request_by_branches_warns_and_picks_oldest_on_multiple(self, gitlab_client, caplog):
        """Several open MRs share the source branch: return the oldest (sort=asc) and warn."""
        mock_project = Mock()
        oldest = Mock(iid=1, source_project_id=10, target_project_id=10)
        mock_project.mergerequests.list.return_value = iter([
            oldest,
            Mock(iid=2, source_project_id=10, target_project_id=10),
        ])
        gitlab_client.client.projects.get.return_value = mock_project
        sentinel = Mock(name="serialized")
        with (
            patch.object(gitlab_client, "_serialize_merge_request", return_value=sentinel) as serialize,
            caplog.at_level(logging.WARNING, logger="daiv.clients"),
        ):
            result = gitlab_client.get_merge_request_by_branches("group/repo", "feat-x")

        assert result is sentinel
        serialize.assert_called_once_with("group/repo", oldest)
        assert "Multiple open MRs" in caplog.text

    def test_is_branch_protected_returns_true_when_branch_protected(self, gitlab_client):
        mock_project = Mock()
        mock_branch = Mock(protected=True)
        mock_project.branches.get.return_value = mock_branch
        gitlab_client.client.projects.get.return_value = mock_project

        assert gitlab_client.is_branch_protected("group/repo", "dev") is True
        mock_project.branches.get.assert_called_once_with("dev")

    def test_is_branch_protected_returns_false_when_branch_unprotected(self, gitlab_client):
        mock_project = Mock()
        mock_project.branches.get.return_value = Mock(protected=False)
        gitlab_client.client.projects.get.return_value = mock_project

        assert gitlab_client.is_branch_protected("group/repo", "feature") is False

    @pytest.mark.parametrize(
        "error",
        [GitlabGetError("404", response_code=404), GitlabAuthenticationError("401"), ConnectionError("reset")],
        ids=["not-found", "auth", "transport"],
    )
    def test_is_branch_protected_fails_closed_on_an_error(self, gitlab_client, error):
        mock_project = Mock()
        mock_project.branches.get.side_effect = error
        gitlab_client.client.projects.get.return_value = mock_project

        assert gitlab_client.is_branch_protected("group/repo", "dev") is True

    @pytest.mark.parametrize(
        ("source_project_id", "from_fork"), [(10, False), (20, True)], ids=["same-project", "fork"]
    )
    def test_get_merge_request_says_whether_it_comes_from_a_fork(self, gitlab_client, source_project_id, from_fork):
        mock_project = Mock()
        mock_project.mergerequests.get.return_value = self._merge_request_mock(
            source_project_id=source_project_id, target_project_id=10
        )
        gitlab_client.client.projects.get.return_value = mock_project

        assert gitlab_client.get_merge_request("group/repo", 42).from_fork is from_fork

    def test_get_merge_request_by_branches_skips_a_merge_request_from_a_fork(self, gitlab_client):
        """A fork's branch of the same name is not this repository's branch, so its merge request is not the one the
        branch feeds."""
        mock_project = Mock()
        own = self._merge_request_mock(source_branch="feat/x")
        mock_project.mergerequests.list.return_value = iter([
            self._merge_request_mock(source_branch="feat/x", source_project_id=20),
            own,
        ])
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.get_merge_request_by_branches("group/repo", "feat/x")

        assert result is not None
        assert result.from_fork is False

    def test_get_merge_request_by_branches_returns_none_when_only_a_fork_matches(self, gitlab_client):
        mock_project = Mock()
        mock_project.mergerequests.list.return_value = iter([self._merge_request_mock(source_project_id=20)])
        gitlab_client.client.projects.get.return_value = mock_project

        assert gitlab_client.get_merge_request_by_branches("group/repo", "feat/x") is None

    def test_get_merge_request_by_branches_returns_none_when_empty(self, gitlab_client):
        """Empty list → ``None`` (not an exception)."""
        mock_project = Mock()
        mock_project.mergerequests.list.return_value = iter([])
        gitlab_client.client.projects.get.return_value = mock_project

        result = gitlab_client.get_merge_request_by_branches("group/repo", "feat-x")

        assert result is None

    def _egress_repo(self):
        return Repository(
            pk=42,
            slug="group/repo",
            name="repo",
            clone_url="https://gitlab.example.com/group/repo.git",
            html_url="https://gitlab.example.com/group/repo",
            default_branch="main",
            git_platform=GitPlatform.GITLAB,
        )

    def test_get_git_egress_credential_uses_ephemeral_clone_token(self, gitlab_client):
        import base64

        with patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph"):
            cred = gitlab_client.get_git_egress_credential(self._egress_repo())
        assert cred.host == "gitlab.example.com"
        assert cred.header == "Authorization"
        assert cred.value.get_secret_value() == "Basic " + base64.b64encode(b"oauth2:glpat-eph").decode()

    def test_get_git_egress_credential_falls_back_to_pat(self, gitlab_client):
        import base64

        gitlab_client.client.private_token = "pat-token"  # noqa: S105
        with patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None):
            cred = gitlab_client.get_git_egress_credential(self._egress_repo())
        assert cred.value.get_secret_value() == "Basic " + base64.b64encode(b"oauth2:pat-token").decode()

    @pytest.mark.parametrize(
        ("pat", "fallback"),
        [pytest.param(None, True, id="no-pat"), pytest.param("pat-token", False, id="fallback-off")],
    )
    def test_get_git_egress_credential_no_token_returns_host_only(self, gitlab_client, monkeypatch, pat, fallback):
        gitlab_client.client.private_token = pat
        monkeypatch.setattr(codebase_settings, "GITLAB_PAT_FALLBACK", fallback)
        with patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None):
            cred = gitlab_client.get_git_egress_credential(self._egress_repo())
        assert cred.host == "gitlab.example.com"
        assert cred.value is None

    def _repo(self):
        return Repository(
            pk=7,
            slug="group/repo",
            name="repo",
            clone_url="https://gitlab.com/group/repo.git",
            html_url="https://gitlab.com/group/repo",
            default_branch="main",
            git_platform=GitPlatform.GITLAB,
        )

    def test_push_uses_ephemeral_token_true_when_ephemeral_minted(self, gitlab_client):
        with patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph"):
            assert gitlab_client.push_uses_ephemeral_token(self._repo()) is True

    def test_push_uses_ephemeral_token_false_when_pat_fallback(self, gitlab_client):
        with patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None):
            assert gitlab_client.push_uses_ephemeral_token(self._repo()) is False

    @pytest.mark.parametrize(
        ("ci_config_path", "config_file"),
        [
            pytest.param(None, ".gitlab-ci.yml", id="default"),
            pytest.param("", ".gitlab-ci.yml", id="blank-means-default"),
            pytest.param("ci/pipeline.yml", "ci/pipeline.yml", id="custom-path"),
        ],
    )
    def test_ci_config_file_names_the_file_in_the_repository(self, gitlab_client, ci_config_path, config_file):
        project = gitlab_client.client.projects.get.return_value
        project.attributes = {"ci_config_path": ci_config_path}

        assert gitlab_client.ci_config_file("group/repo") == config_file

    @pytest.mark.parametrize(
        "attributes",
        [
            pytest.param({"ci_config_path": ".gitlab-ci.yml@group/ci-templates"}, id="other-project"),
            pytest.param({"ci_config_path": "pipeline.yaml@group/ci-templates:stable"}, id="other-project-ref"),
            pytest.param({"ci_config_path": "https://ci.example.com/pipeline.yml"}, id="remote-url"),
            pytest.param({"ci_config_path": None, "compliance_frameworks": ["sox"]}, id="compliance-framework"),
            pytest.param({}, id="path-not-shown"),
        ],
    )
    def test_ci_config_file_is_none_when_ci_may_come_from_outside_the_repository(self, gitlab_client, attributes):
        """A config in another project is the private-include case itself, so it must keep the heal."""
        project = gitlab_client.client.projects.get.return_value
        project.attributes = attributes

        assert gitlab_client.ci_config_file("group/repo") is None

    def test_trigger_merge_request_pipeline_creates_mr_pipeline(self, gitlab_client):
        """Without a sha to wait for there is nothing to poll — and nothing confirmed either."""
        rec = self._wire_pipeline_trigger(gitlab_client)
        rec.merge_request.pipelines.create.return_value = self._pipeline_mock("deadbeef")

        triggered = gitlab_client.trigger_merge_request_pipeline("group/repo", 42)

        gitlab_client.client.projects.get.assert_called_once_with("group/repo", lazy=True)
        rec.project.mergerequests.get.assert_called_once_with(42, lazy=True)
        rec.merge_request.pipelines.create.assert_called_once_with()
        rec.project.commits.get.assert_not_called()
        assert triggered.head_synced is False
        assert triggered.pipeline.id == 987
        assert triggered.pipeline.status == "pending"
        assert triggered.pipeline.web_url.endswith("/pipelines/987")

    @pytest.mark.parametrize("message", _REFUSAL_MESSAGES)
    def test_trigger_merge_request_pipeline_reports_a_refusal(self, gitlab_client, message):
        rec = self._wire_pipeline_trigger(gitlab_client)
        rec.merge_request.pipelines.create.side_effect = GitlabCreateError(
            error_message={"base": [message]}, response_code=400
        )

        with pytest.raises(PipelineRefusedError):
            gitlab_client.trigger_merge_request_pipeline("group/repo", 42)

    def test_trigger_merge_request_pipeline_keeps_other_create_errors(self, gitlab_client):
        rec = self._wire_pipeline_trigger(gitlab_client)
        rec.merge_request.pipelines.create.side_effect = GitlabCreateError(
            error_message={"base": ["Reference not found"]}, response_code=400
        )

        with pytest.raises(GitlabCreateError):
            gitlab_client.trigger_merge_request_pipeline("group/repo", 42)

    def test_trigger_branch_pipeline_creates_one_on_the_branch(self, gitlab_client):
        project = gitlab_client.client.projects.get.return_value
        project.pipelines.create.return_value = self._pipeline_mock("a" * 40)

        triggered = gitlab_client.trigger_branch_pipeline("group/repo", "feature", expected_sha="a" * 40)

        project.pipelines.create.assert_called_once_with({"ref": "feature"})
        assert triggered.head_synced is True
        assert triggered.pipeline.id == 987
        assert triggered.pipeline.jobs == []

    @pytest.mark.parametrize(
        "expected_sha", [pytest.param("b" * 40, id="a-later-push-won"), pytest.param(None, id="nothing-to-verify")]
    )
    def test_trigger_branch_pipeline_on_another_commit_is_not_head_synced(self, gitlab_client, expected_sha):
        gitlab_client.client.projects.get.return_value.pipelines.create.return_value = self._pipeline_mock("a" * 40)

        triggered = gitlab_client.trigger_branch_pipeline("group/repo", "feature", expected_sha=expected_sha)

        assert triggered.head_synced is False

    @pytest.mark.parametrize("message", _REFUSAL_MESSAGES)
    def test_trigger_branch_pipeline_reports_a_refusal(self, gitlab_client, message):
        gitlab_client.client.projects.get.return_value.pipelines.create.side_effect = GitlabCreateError(
            error_message={"base": [message]}, response_code=400
        )

        with pytest.raises(PipelineRefusedError):
            gitlab_client.trigger_branch_pipeline("group/repo", "feature")

    def test_trigger_branch_pipeline_keeps_a_config_error(self, gitlab_client):
        """The branch endpoint saves no pipeline with config errors, so they come back as a 400 too."""
        gitlab_client.client.projects.get.return_value.pipelines.create.side_effect = GitlabCreateError(
            error_message={"base": ["Project `group/ci` not found or access denied!"]}, response_code=400
        )

        with pytest.raises(GitlabCreateError):
            gitlab_client.trigger_branch_pipeline("group/repo", "feature")

    @staticmethod
    def _pipeline_mock(sha: str):
        return Mock(id=987, iid=3, sha=sha, status="pending", web_url="https://gitlab.com/p/-/pipelines/987")

    def _wire_pipeline_trigger(self, gitlab_client):
        """Wire the MR-pipeline mocks onto ONE parent so ``mock_calls`` records the order the wait
        and the create happen in — the whole fix is that the wait runs first."""
        recorder = Mock()
        gitlab_client.client.projects.get.return_value = recorder.project
        recorder.project.mergerequests.get.return_value = recorder.merge_request
        return recorder

    def test_trigger_merge_request_pipeline_waits_for_the_mr_head_ref_before_creating(self, gitlab_client):
        """Polls until the ref carries the pushed sha, and only then creates. GitLab resolves the
        pipeline's sha from that ref, so a create hoisted above the wait is the original bug."""
        rec = self._wire_pipeline_trigger(gitlab_client)
        rec.project.commits.get.side_effect = [Mock(id="old" * 10), Mock(id="new" * 10)]
        rec.merge_request.pipelines.create.return_value = self._pipeline_mock("new" * 10)

        with patch("codebase.clients.gitlab.client.time.sleep") as sleep:
            triggered = gitlab_client.trigger_merge_request_pipeline("group/repo", 42, expected_sha="new" * 10)

        assert [name for name, *_ in rec.mock_calls if name.endswith(("commits.get", "pipelines.create"))] == [
            "project.commits.get",
            "project.commits.get",
            "merge_request.pipelines.create",
        ]
        assert rec.project.commits.get.call_args_list == [
            call("refs/merge-requests/42/head", retry_transient_errors=False),
            call("refs/merge-requests/42/head", retry_transient_errors=False),
        ]
        assert sleep.call_args_list == [call(MERGE_REQUEST_HEAD_REF_SYNC_RETRY_BACKOFF_SECONDS[0])]
        assert triggered.head_synced is True
        assert triggered.pipeline.sha == "new" * 10

    def test_trigger_merge_request_pipeline_creates_anyway_when_the_head_ref_never_catches_up(
        self, gitlab_client, caplog
    ):
        """Creating unverified keeps one code path and leaves the MR *a* pipeline; ``head_synced``
        is how the caller learns to warn about it. The exhausted budget is an ERROR of its own."""
        rec = self._wire_pipeline_trigger(gitlab_client)
        rec.project.commits.get.return_value = Mock(id="old" * 10)
        rec.merge_request.pipelines.create.return_value = self._pipeline_mock("old" * 10)

        with patch("codebase.clients.gitlab.client.time.sleep") as sleep, caplog.at_level(logging.ERROR):
            triggered = gitlab_client.trigger_merge_request_pipeline("group/repo", 42, expected_sha="new" * 10)

        assert sleep.call_args_list == [call(d) for d in MERGE_REQUEST_HEAD_REF_SYNC_RETRY_BACKOFF_SECONDS]
        assert rec.project.commits.get.call_count == len(MERGE_REQUEST_HEAD_REF_SYNC_RETRY_BACKOFF_SECONDS) + 1
        rec.merge_request.pipelines.create.assert_called_once_with()
        assert triggered.head_synced is False
        assert any("42" in r.getMessage() and "new" * 10 in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        "error",
        [
            # A brand-new MR's head ref 404s until GitLab writes it — that is the race, not an error.
            GitlabGetError("404 Not Found", response_code=404),
            # python-gitlab re-raises connection/timeout errors unwrapped, so they are not GitlabError.
            requests.ConnectionError("reset"),
        ],
        ids=["missing-ref", "transport-error"],
    )
    def test_trigger_merge_request_pipeline_keeps_waiting_when_a_lookup_fails(self, gitlab_client, error):
        rec = self._wire_pipeline_trigger(gitlab_client)
        rec.project.commits.get.side_effect = [error, Mock(id="a" * 40)]
        rec.merge_request.pipelines.create.return_value = self._pipeline_mock("a" * 40)

        with patch("codebase.clients.gitlab.client.time.sleep"):
            triggered = gitlab_client.trigger_merge_request_pipeline("group/repo", 42, expected_sha="a" * 40)

        rec.merge_request.pipelines.create.assert_called_once_with()
        assert triggered.head_synced is True

    def test_the_head_ref_sync_budget_covers_the_observed_post_receive_tail(self):
        """A budget shorter than GitLab's post-receive tail silently reverts to creating the pipeline
        on the previous commit — the exact bug this poll exists for."""
        assert sum(MERGE_REQUEST_HEAD_REF_SYNC_RETRY_BACKOFF_SECONDS) >= 60

    @staticmethod
    def _listed_pipeline(pipeline_id: int, source: str) -> Mock:
        pipeline = Mock(
            id=pipeline_id, iid=pipeline_id, sha="abc", status="failed", source=source,
            web_url=f"https://gitlab.com/group/repo/-/pipelines/{pipeline_id}",
        )  # fmt: skip
        pipeline.jobs.list.return_value = []
        return pipeline

    def test_the_latest_pipeline_of_a_branch_skips_child_pipelines(self, gitlab_client):
        """A child pipeline runs on its parent's ref and commit with a higher id; the merge request's result is the
        parent's."""
        project = gitlab_client.client.projects.get.return_value
        project.pipelines.list.return_value = [
            self._listed_pipeline(12, "parent_pipeline"),
            self._listed_pipeline(11, "merge_request_event"),
        ]

        pipeline = gitlab_client.get_latest_pipeline_for_ref("group/repo", "daiv/branch")

        assert pipeline.id == 11
        newest_first = {"ref": "daiv/branch", "order_by": "id", "sort": "desc"}
        assert project.pipelines.list.call_args.kwargs.items() >= newest_first.items()

    def test_the_latest_pipeline_of_a_branch_is_the_healed_branch_pipeline(self, gitlab_client):
        """The bot user's branch pipeline (source ``api``) is newer than the skip-ci push's placeholder."""
        project = gitlab_client.client.projects.get.return_value
        project.pipelines.list.return_value = [self._listed_pipeline(13, "api"), self._listed_pipeline(12, "push")]

        assert gitlab_client.get_latest_pipeline_for_ref("group/repo", "daiv/branch").id == 13

    def test_a_branch_with_only_child_pipelines_has_no_latest_pipeline(self, gitlab_client):
        project = gitlab_client.client.projects.get.return_value
        project.pipelines.list.return_value = [self._listed_pipeline(12, "parent_pipeline")]

        assert gitlab_client.get_latest_pipeline_for_ref("group/repo", "daiv/branch") is None

    def test_the_latest_pipelines_of_a_branch_are_its_latest_pipeline(self, gitlab_client):
        """A GitLab pipeline covers the whole commit, so a branch has one CI subject. The listing reads no jobs: the
        watch reads a pipeline's jobs only to judge it."""
        project = gitlab_client.client.projects.get.return_value
        listed = [
            self._listed_pipeline(12, "parent_pipeline"),
            self._listed_pipeline(11, "push"),
            self._listed_pipeline(10, "push"),
        ]
        project.pipelines.list.return_value = listed

        pipelines = gitlab_client.get_latest_pipelines_for_ref("group/repo", "daiv/branch")

        assert [(p.id, p.jobs) for p in pipelines] == [(11, [])]
        listed[1].jobs.list.assert_not_called()

    def test_a_branch_without_pipelines_has_no_latest_pipelines(self, gitlab_client):
        gitlab_client.client.projects.get.return_value.pipelines.list.return_value = []

        assert gitlab_client.get_latest_pipelines_for_ref("group/repo", "daiv/branch") == []

    def test_a_file_that_is_not_utf8_raises_rather_than_reading_as_missing(self, gitlab_client):
        project_file = gitlab_client.client.projects.get.return_value.files.get.return_value
        project_file.decode.return_value = b"\xff\xfe"

        with pytest.raises(UnicodeDecodeError):
            gitlab_client.get_repository_file("group/repo", ".daiv.yml", ref="main")


class TestWithGitAuth:
    @pytest.fixture
    def client(self, monkeypatch):
        with patch("codebase.clients.gitlab.client.Gitlab", return_value=Mock()):
            client = GitLabClient(auth_token="pat-token", url="https://gitlab.com")  # noqa: S106
        client.client.private_token = "pat-token"  # noqa: S105
        monkeypatch.setattr("codebase.clients.gitlab.client.CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS", (0, 0))
        return client

    @staticmethod
    def _repository() -> Repository:
        return Repository(
            pk=7,
            slug="group/lib",
            name="lib",
            clone_url="https://gitlab.com/group/lib.git",
            html_url="https://gitlab.com/group/lib",
            default_branch="main",
            git_platform=GitPlatform.GITLAB,
        )

    @staticmethod
    def _auth_error() -> GitCommandError:
        return GitCommandError(["git"], 128, "fatal: Authentication failed")

    def test_an_auth_error_is_retried_with_the_same_token(self, client):
        seen = []

        def operation(auth_env):
            seen.append(auth_env.header.get_secret_value())
            if len(seen) < 3:
                raise self._auth_error()
            return "ok"

        with patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph"):
            assert client.with_git_auth(self._repository(), operation) == "ok"

        assert len(set(seen)) == 1
        assert seen[0] == GitAuthEnv.for_token(_CLONE_URL, "glpat-eph").header.get_secret_value()

    def test_spent_retries_drop_the_cached_token_and_try_one_fresh_token(self, client):
        tokens = iter(["glpat-stale", "glpat-fresh"])
        seen = []

        def operation(auth_env):
            seen.append(auth_env.header.get_secret_value())
            stale = GitAuthEnv.for_token(_CLONE_URL, "glpat-stale").header.get_secret_value()
            if auth_env.header.get_secret_value() == stale:
                raise self._auth_error()
            return "ok"

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", side_effect=lambda *_: next(tokens)),
            patch("codebase.clients.gitlab.client.invalidate_clone_token") as invalidate,
        ):
            assert client.with_git_auth(self._repository(), operation) == "ok"

        invalidate.assert_called_once_with(7)
        assert len(seen) == 3 + 1

    def test_the_pat_is_never_retried(self, client):
        operation = Mock(side_effect=self._auth_error())

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None),
            pytest.raises(GitCommandError),
        ):
            client.with_git_auth(self._repository(), operation)

        operation.assert_called_once()

    def test_a_non_auth_error_propagates_at_once(self, client):
        operation = Mock(side_effect=GitCommandError(["git"], 128, "fatal: did not contain abc"))

        with (
            patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value="glpat-eph"),
            pytest.raises(GitCommandError),
        ):
            client.with_git_auth(self._repository(), operation)

        operation.assert_called_once()

    def test_scoped_only_never_falls_back_to_the_pat(self, client, monkeypatch):
        monkeypatch.setattr("codebase.clients.gitlab.client.codebase_settings.GITLAB_PAT_FALLBACK", True)
        operation = Mock()

        with patch("codebase.clients.gitlab.client.get_ephemeral_clone_token", return_value=None):
            with pytest.raises(CloneCredentialUnavailableError):
                client.with_git_auth(self._repository(), operation, scoped_only=True)
            with pytest.raises(CloneCredentialUnavailableError):
                client.get_git_egress_credential(self._repository(), scoped_only=True)
            assert client.get_git_egress_credential(self._repository()).value is not None

        operation.assert_not_called()


class TestMergedCommit:
    @pytest.fixture
    def client(self):
        with patch("codebase.clients.gitlab.client.Gitlab", return_value=Mock()):
            return GitLabClient(auth_token="pat-token", url="https://gitlab.com")  # noqa: S106

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({"merge_commit_sha": "m", "squash_commit_sha": "s", "sha": "h"}, "m"),
            ({"merge_commit_sha": None, "squash_commit_sha": "s", "sha": "h"}, "s"),
            ({"merge_commit_sha": None, "squash_commit_sha": None, "sha": "h"}, "h"),
        ],
        ids=["merge-commit", "squash", "fast-forward"],
    )
    def test_the_merged_commit(self, client, fields, expected):
        mr = Mock(state="merged", **fields)
        client.client.projects.get.return_value.mergerequests.get.return_value = mr

        assert client.get_merged_commit("group/lib", 12) == expected
        client.client.projects.get.return_value.mergerequests.get.assert_called_once_with(12)

    def test_an_unmerged_merge_request_has_none(self, client):
        client.client.projects.get.return_value.mergerequests.get.return_value = Mock(state="opened")

        assert client.get_merged_commit("group/lib", 12) is None

    @pytest.mark.parametrize(("merge_base", "expected"), [("a" * 40, True), ("c" * 40, False)])
    def test_ancestry_is_read_from_the_merge_base(self, client, merge_base, expected):
        project = client.client.projects.get.return_value
        project.repository_merge_base.return_value = {"id": merge_base}

        assert client.is_ancestor("group/lib", "a" * 40, "b" * 40) is expected
        project.repository_merge_base.assert_called_once_with(["a" * 40, "b" * 40])


class TestSetReviewCheck:
    """DAIV's review check as a commit status in the merge request's own pipeline."""

    REQUEST = {"timeout": 10, "retry_transient_errors": False, "max_retries": 0}

    @pytest.fixture
    def project(self, monkeypatch):
        monkeypatch.setattr(GitLabClient, "_skips_unsupported", False)
        mock_gitlab = Mock()
        with patch("codebase.clients.gitlab.client.Gitlab", return_value=mock_gitlab):
            self.client = GitLabClient(auth_token="test-token", url="https://gitlab.com")  # noqa: S106
        project = mock_gitlab.projects.get.return_value
        project.mergerequests.get.return_value.pipelines.list.return_value = [Mock(id=9, sha="abc", source="push")]
        return project

    def _set(self, state=ReviewCheckState.IN_PROGRESS, *, platform_id=None, details_url="https://daiv/s#run-1"):
        check = ReviewCheck(sha="abc", state=state, description="Review in progress", details_url=details_url)
        return self.client.set_review_check("group/repo", 7, check, platform_id=platform_id)

    @staticmethod
    def _posted(project) -> list[str]:
        return [c.args[0]["state"] for c in project.commits.get.return_value.statuses.create.call_args_list]

    def test_it_joins_the_merge_requests_pipeline_on_the_commit_and_never_names_a_ref(self, project):
        assert self._set() == 9

        project.mergerequests.get.assert_called_once_with(7, lazy=True)
        project.mergerequests.get.return_value.pipelines.list.assert_called_once_with(iterator=True, **self.REQUEST)
        project.commits.get.assert_called_once_with("abc", lazy=True)
        project.commits.get.return_value.statuses.create.assert_called_once_with(
            {
                "name": "daiv/code-review",
                "pipeline_id": 9,
                "description": "Review in progress",
                "target_url": "https://daiv/s#run-1",
                "state": "running",
            },
            **self.REQUEST,
        )

    def test_once_the_head_moved_it_joins_the_newest_parent_pipeline_on_the_commit(self, project):
        merge_request = project.mergerequests.get.return_value
        merge_request.pipelines.list.return_value = [
            Mock(id=11, sha="newer", source="merge_request_event"),
            Mock(id=10, sha="abc", source="parent_pipeline"),
            Mock(id=8, sha="abc", source="merge_request_event"),
            Mock(id=7, sha="abc", source="push"),
        ]

        assert self._set() == 8

    def test_a_merge_request_without_a_pipeline_on_the_commit_gets_nothing(self, project):
        merge_request = project.mergerequests.get.return_value
        merge_request.pipelines.list.return_value = [Mock(id=11, sha="newer", source="push")]

        assert self._set() is None

        project.commits.get.return_value.statuses.create.assert_not_called()

    def test_with_a_pipeline_it_posts_there_without_looking_one_up(self, project):
        assert self._set(ReviewCheckState.SUCCESS, platform_id=5) == 5

        project.mergerequests.get.assert_not_called()
        assert project.commits.get.return_value.statuses.create.call_args.args[0]["pipeline_id"] == 5

    def test_without_a_link_it_sends_no_target_url(self, project):
        self._set(details_url=None)

        assert "target_url" not in project.commits.get.return_value.statuses.create.call_args.args[0]

    @pytest.mark.parametrize(
        ("state", "posted"),
        [
            (ReviewCheckState.QUEUED, ["pending"]),
            (ReviewCheckState.IN_PROGRESS, ["running"]),
            (ReviewCheckState.SUCCESS, ["success"]),
            (ReviewCheckState.NEUTRAL, ["skipped"]),
        ],
    )
    def test_its_states_never_fail_or_cancel_the_pipeline(self, project, state, posted):
        self._set(state)

        assert self._posted(project) == posted

    def test_a_review_ending_on_an_open_job_finishes_it_then_skips_a_new_one(self, project):
        """GitLab skips only a job that has not started."""
        self._set(ReviewCheckState.NEUTRAL, platform_id=9)

        assert self._posted(project) == ["success", "skipped"]

    @pytest.mark.parametrize(
        ("platform_id", "posted"), [(None, ["skipped", "success", "success"]), (9, ["success", "skipped", "success"])]
    )
    def test_a_gitlab_without_skipped_statuses_keeps_a_success_and_stops_trying_it(
        self, project, caplog, platform_id, posted
    ):
        statuses = project.commits.get.return_value.statuses

        def create(data, **_kwargs):
            if data["state"] == "skipped":
                raise GitlabCreateError(error_message="state does not have a valid value", response_code=400)

        statuses.create.side_effect = create

        with caplog.at_level(logging.WARNING, logger="daiv.clients"):
            self._set(ReviewCheckState.NEUTRAL, platform_id=platform_id)
            self._set(ReviewCheckState.NEUTRAL, platform_id=platform_id)

        assert self._posted(project) == posted
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1

    def test_a_refusal_is_review_check_refused(self, project):
        project.commits.get.return_value.statuses.create.side_effect = GitlabCreateError(response_code=403)

        with pytest.raises(ReviewCheckRefused):
            self._set()

    def test_a_pipeline_that_is_gone_gets_nothing(self, project):
        project.commits.get.return_value.statuses.create.side_effect = GitlabCreateError(response_code=404)

        assert self._set(ReviewCheckState.SUCCESS, platform_id=5) is None

    def test_a_merge_request_that_is_gone_gets_nothing(self, project):
        project.mergerequests.get.return_value.pipelines.list.side_effect = GitlabListError(response_code=404)

        assert self._set() is None

    def test_a_conflict_is_retried_once(self, project):
        statuses = project.commits.get.return_value.statuses
        statuses.create.side_effect = [GitlabCreateError(response_code=409), None]

        assert self._set() == 9
        assert statuses.create.call_count == 2

    @pytest.mark.parametrize("errors", [[409, 409], [500]])
    def test_other_failures_propagate(self, project, errors):
        statuses = project.commits.get.return_value.statuses
        statuses.create.side_effect = [GitlabCreateError(response_code=code) for code in errors]

        with pytest.raises(GitlabCreateError):
            self._set()


class TestSetReviewReaction:
    """DAIV's eyes on a merge request while one of its reviews shows queued or in progress."""

    REQUEST = {"timeout": 10, "retry_transient_errors": False, "max_retries": 0}

    @pytest.fixture
    def merge_request(self, monkeypatch):
        mock_gitlab = Mock()
        with patch("codebase.clients.gitlab.client.Gitlab", return_value=mock_gitlab):
            self.client = GitLabClient(auth_token="test-token", url="https://gitlab.com")  # noqa: S106
        monkeypatch.setattr(GitLabClient, "current_user", User(id=123, username="daiv", name="DAIV"))
        return mock_gitlab.projects.get.return_value.mergerequests.get.return_value

    @staticmethod
    def _award(name: str, user_id: int) -> Mock:
        award = Mock()
        award.name = name
        award.user = {"id": user_id}
        return award

    def test_reviewing_puts_eyes_on_the_merge_request(self, merge_request):
        self.client.set_review_reaction("group/repo", 7, reviewing=True)

        self.client.client.projects.get.return_value.mergerequests.get.assert_called_once_with(7, lazy=True)
        merge_request.awardemojis.create.assert_called_once_with({"name": "eyes"}, **self.REQUEST)

    def test_eyes_daiv_already_put_there_are_no_error(self, merge_request):
        merge_request.awardemojis.create.side_effect = GitlabCreateError(
            error_message="Award Emoji Name has already been taken", response_code=404
        )

        self.client.set_review_reaction("group/repo", 7, reviewing=True)

    def test_done_reviewing_takes_off_only_daivs_eyes(self, merge_request):
        daivs = self._award("eyes", 123)
        someone_elses = self._award("eyes", 456)
        daivs_thumbsup = self._award("thumbsup", 123)
        merge_request.awardemojis.list.return_value = [someone_elses, daivs_thumbsup, daivs]

        self.client.set_review_reaction("group/repo", 7, reviewing=False)

        merge_request.awardemojis.list.assert_called_once_with(iterator=True, per_page=100, **self.REQUEST)
        daivs.delete.assert_called_once_with(**self.REQUEST)
        someone_elses.delete.assert_not_called()
        daivs_thumbsup.delete.assert_not_called()

    def test_eyes_already_gone_are_no_error(self, merge_request):
        daivs = self._award("eyes", 123)
        daivs.delete.side_effect = GitlabDeleteError(response_code=404)
        merge_request.awardemojis.list.return_value = [daivs]

        self.client.set_review_reaction("group/repo", 7, reviewing=False)

    def test_other_failures_propagate(self, merge_request):
        merge_request.awardemojis.create.side_effect = GitlabCreateError(response_code=500)

        with pytest.raises(GitlabCreateError):
            self.client.set_review_reaction("group/repo", 7, reviewing=True)

    @pytest.mark.parametrize("reviewing", [True, False])
    def test_a_refusal_is_review_check_refused(self, merge_request, reviewing):
        merge_request.awardemojis.create.side_effect = GitlabCreateError(response_code=403)
        merge_request.awardemojis.list.side_effect = GitlabListError(response_code=403)

        with pytest.raises(ReviewCheckRefused):
            self.client.set_review_reaction("group/repo", 7, reviewing=reviewing)


def _row(iid: int, minutes: int, **fields) -> dict:
    at = (START + timedelta(minutes=minutes)).isoformat()
    user = {"id": 7, "username": "ada", "name": "Ada"}
    defaults = {
        "iid": iid,
        "state": "opened",
        "author": user,
        "assignees": [],
        "target_branch": "main",
        "sha": f"head-{iid}",
        "merge_commit_sha": None,
        "squash_commit_sha": None,
        "created_at": at,
        "merged_at": None,
        "closed_at": None,
        "updated_at": at,
        "references": {"full": f"group/repo!{iid}"},
    }
    return defaults | fields


class FakeGitLab:
    """GitLab's merge request lists: sorted, filtered from a time on, and paged."""

    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []

    def http_request(self, verb: str, path: str, query_data: dict) -> Mock:
        self.calls.append((path, query_data))
        field = query_data.get("order_by")
        rows = self.rows
        if field:
            after = query_data.get(field.replace("_at", "_after"))
            since = datetime.fromisoformat(after) if after else None
            rows = sorted(rows, key=lambda row: (row[field], row["iid"]))
            rows = [row for row in rows if since is None or datetime.fromisoformat(row[field]) >= since]
        page, size = int(query_data["page"]), query_data["per_page"]
        more = len(rows) > page * size
        return Mock(
            json=Mock(return_value=rows[(page - 1) * size : page * size]),
            headers={"X-Next-Page": str(page + 1) if more else ""},
        )


def _serve(client, rows: list[dict]) -> FakeGitLab:
    client.client = FakeGitLab(rows)
    return client.client


def _commit_row(sha: str, name: str, email: str, parents: int = 1) -> dict:
    return {
        "id": sha,
        "author_name": name,
        "author_email": email,
        "authored_date": START.isoformat(),
        "parent_ids": ["p"] * parents,
    }


class TestMergeHistory:
    """The merge history as GitLab gives it."""

    @pytest.fixture
    def client(self, monkeypatch):
        monkeypatch.setattr("codebase.clients.gitlab.client.HISTORY_PAGE_SIZE", 2)
        client = GitLabClient(auth_token="token", url="https://gitlab.example.com")  # noqa: S106
        client.bot_identity = BOT
        return client

    def test_a_merge_request_keeps_its_state_branches_and_commits(self, client):
        bot = {"id": 1, "username": "daiv-bot", "name": "DAIV"}
        bo = {"id": 8, "username": "bo", "name": "Bo"}
        merged = {"merged_at": START.isoformat(), "merge_commit_sha": "m", "squash_commit_sha": "s"}
        _serve(
            client,
            [
                _row(1, 0, state="merged", author=bot, assignees=[bot, bo], target_branch="release", **merged),
                _row(2, 1, state="closed", closed_at=START.isoformat(), merge_commit_sha="test-merge"),
                _row(3, 2, state="locked"),
                _row(4, 3),
            ],
        )

        items = {
            item.iid: item
            for page in client.iter_merge_request_history("group/repo", updated_since=START)
            for item in page.items
        }

        assert [(items[iid].state, items[iid].target_branch) for iid in (1, 2, 3, 4)] == [
            (HistoryState.MERGED, "release"),
            (HistoryState.CLOSED, "main"),
            (HistoryState.OPEN, "main"),
            (HistoryState.OPEN, "main"),
        ]
        assert (items[1].author.uid, items[1].assignee.username) == ("1", "bo")
        assert (items[1].head_sha, items[1].merge_commit_sha, items[1].squash_commit_sha) == ("head-1", "m", "s")
        assert items[2].merge_commit_sha == ""
        assert (items[2].assignee, items[2].author.is_bot, items[2].authorship) == (None, None, None)

    def test_a_walk_goes_on_from_the_saved_page(self, client):
        _serve(client, [_row(iid, iid) for iid in range(1, 9)])
        walk = client.iter_merge_request_history("group/repo", updated_since=START)
        first, second = next(walk), next(walk)
        assert first.as_of is None and second.updated_through == second.items[-1].updated_at

        rest = list(client.iter_merge_request_history("group/repo", updated_since=START, resume=second.resume))

        seen = [item.iid for page in (first, second, *rest) for item in page.items]
        assert sorted(set(seen)) == list(range(1, 9))
        assert rest[-1].resume == ""
        assert rest[-1].as_of is not None

    def test_pages_that_share_one_update_time_are_all_read(self, client):
        server = _serve(client, [_row(iid, 0) for iid in range(1, 6)] + [_row(6, 1), _row(7, 2)])

        pages = list(client.iter_merge_request_history("group/repo", updated_since=START))

        assert {item.iid for page in pages for item in page.items} == set(range(1, 8))
        assert [query["page"] for _path, query in server.calls][:3] == [1, 2, 3]

    def test_an_empty_repository_ends_at_once(self, client):
        _serve(client, [])

        [page] = client.iter_merge_request_history("group/repo", updated_since=START)

        assert (page.items, page.resume, page.updated_through) == ([], "", None)
        assert page.as_of is not None

    def test_the_bot_users_merge_requests_name_their_repositories(self, client):
        client.current_user = Mock(id=1)
        rows = [_row(iid, iid, references={"full": f"group/sub/r{iid}!{iid}"}) for iid in range(1, 4)]
        server = _serve(client, rows)

        listed = {row for page in client.iter_bot_merge_requests() for row in page}

        assert listed == {(f"group/sub/r{iid}", START + timedelta(minutes=iid)) for iid in range(1, 4)}
        path, query = server.calls[0]
        assert (path, query["author_id"], query["scope"], query["state"]) == ("/merge_requests", 1, "all", "all")
        assert "created_after" not in query

    def test_every_page_of_commits_is_read(self, client):
        _serve(
            client,
            [
                _commit_row("a", "Ada", mail("ada")),
                _commit_row("b", "Ada", mail("ada"), parents=2),
                _commit_row("c", "daiv-bot", BOT.email),
            ],
        )

        found = client.get_merge_request_authorship("group/repo", 4, deadline=Deadline(30))

        assert [(author.name, author.commits, author.merge_commits) for author in found.authors] == [
            ("Ada", 2, 1),
            ("daiv-bot", 1, 0),
        ]
        assert [daiv.sha for daiv in found.daiv_commits] == ["c"]

    def test_no_page_of_commits_is_asked_for_after_the_deadline(self, client):
        server = _serve(client, [_commit_row(str(index), "Ada", mail("ada")) for index in range(5)])
        times = iter([0, 0, 31])

        with pytest.raises(TurnOver):
            client.get_merge_request_authorship("group/repo", 4, deadline=Deadline(30, clock=lambda: next(times)))

        assert len(server.calls) == 1

    def test_an_account_says_whether_it_is_a_bot(self, client):
        client.client = Mock()
        client.client.users.get.side_effect = [
            SimpleNamespace(username="scanner", name="Scanner", public_email=None, bot=True),
            GitlabGetError("gone", response_code=404),
            GitlabGetError("forbidden", response_code=403),
            GitlabGetError("down", response_code=502),
        ]

        found = client.get_platform_account("7")

        assert (found.uid, found.username, found.email, found.is_bot) == ("7", "scanner", "", True)
        assert client.get_platform_account("8") is None
        for uid in ("9", "10"):
            with pytest.raises(GitlabGetError):
                client.get_platform_account(uid)

    @pytest.mark.parametrize("status", [429, 502])
    def test_a_no_wait_client_asks_once_and_never_sleeps(self, status):
        client = GitLabClient(auth_token="token", url="https://gitlab.example.com", no_wait=True)  # noqa: S106
        assert isinstance(client.client, NoWaitGitlab)
        answer = requests.Response()
        answer.status_code, answer._content = status, b"{}"
        answer.headers["Retry-After"] = "60"

        with (
            patch("requests.Session.request", return_value=answer) as request,
            patch("time.sleep") as sleep,
            pytest.raises(GitlabHttpError),
        ):
            client.client.http_request("get", "/projects/1")

        assert request.call_count == 1
        sleep.assert_not_called()
