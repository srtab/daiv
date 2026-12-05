from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from gitlab.exceptions import GitlabError
from sessions.repo_state import aforget_merge_request, aget_cached_mr_payload, aget_existing_mr_payload, mr_to_payload

from codebase.base import MergeRequest
from codebase.base import User as CBUser


def _make_mr(**overrides):
    base = {
        "repo_id": "a/b",
        "merge_request_id": 42,
        "source_branch": "feature-x",
        "target_branch": "main",
        "title": "Add feature X",
        "description": "",
        "labels": [],
        "web_url": "https://gitlab.example/a/b/-/merge_requests/42",
        "sha": "deadbeef",
        "author": CBUser(id=1, username="u", name="U"),
        "draft": True,
    }
    base.update(overrides)
    return MergeRequest(**base)


async def test_returns_none_when_repo_id_missing():
    with patch("sessions.repo_state.RepositoryConfig.get_config") as get_config:
        result = await aget_existing_mr_payload("", "feature-x")
    assert result is None
    get_config.assert_not_called()


async def test_returns_none_when_ref_missing():
    with patch("sessions.repo_state.RepositoryConfig.get_config") as get_config:
        result = await aget_existing_mr_payload("a/b", "")
    assert result is None
    get_config.assert_not_called()


async def test_returns_none_when_ref_is_default_branch_and_skips_lookup():
    repo_client = MagicMock()
    with (
        patch("sessions.repo_state.RepositoryConfig.get_config", return_value=MagicMock(default_branch="main")),
        patch("sessions.repo_state.RepoClient.create_instance", return_value=repo_client) as factory,
    ):
        result = await aget_existing_mr_payload("a/b", "main")

    assert result is None
    factory.assert_not_called()
    repo_client.get_merge_request_by_branches.assert_not_called()


async def test_returns_payload_on_happy_path():
    repo_client = MagicMock()
    repo_client.get_merge_request_by_branches.return_value = _make_mr()
    with (
        patch("sessions.repo_state.RepositoryConfig.get_config", return_value=MagicMock(default_branch="main")),
        patch("sessions.repo_state.RepoClient.create_instance", return_value=repo_client),
    ):
        result = await aget_existing_mr_payload("a/b", "feature-x")

    assert result == mr_to_payload(_make_mr())
    assert result["id"] == 42
    assert result["draft"] is True
    repo_client.get_merge_request_by_branches.assert_called_once_with("a/b", "feature-x")


async def test_returns_none_when_lookup_returns_none():
    repo_client = MagicMock()
    repo_client.get_merge_request_by_branches.return_value = None
    with (
        patch("sessions.repo_state.RepositoryConfig.get_config", return_value=MagicMock(default_branch="main")),
        patch("sessions.repo_state.RepoClient.create_instance", return_value=repo_client),
    ):
        result = await aget_existing_mr_payload("a/b", "feature-x")

    assert result is None


async def test_a_config_read_failure_is_not_read_as_no_merge_request():
    import requests

    with (
        patch(
            "sessions.repo_state.RepositoryConfig.get_config",
            side_effect=requests.ConnectionError("platform unreachable"),
        ),
        pytest.raises(requests.ConnectionError),
    ):
        await aget_existing_mr_payload("a/b", "feature-x")


async def test_a_lookup_failure_is_not_read_as_no_merge_request():
    repo_client = MagicMock()
    repo_client.get_merge_request_by_branches.side_effect = GitlabError("api 500")
    with (
        patch("sessions.repo_state.RepositoryConfig.get_config", return_value=MagicMock(default_branch="main")),
        patch("sessions.repo_state.RepoClient.create_instance", return_value=repo_client),
        pytest.raises(GitlabError),
    ):
        await aget_existing_mr_payload("a/b", "feature-x")


@pytest.mark.parametrize(("payload_input", "expected_keys"), [(None, None), ("not-a-mr", None)])
def test_mr_to_payload_handles_invalid_inputs(payload_input, expected_keys):
    assert mr_to_payload(payload_input) is expected_keys


def test_mr_to_payload_accepts_dict_form():
    """Re-hydrated checkpointer state stores MRs as dicts; payload converter must accept that shape."""
    raw = {
        "merge_request_id": 7,
        "web_url": "https://x/7",
        "title": "T",
        "draft": True,
        "source_branch": "f",
        "target_branch": "m",
    }
    payload = mr_to_payload(raw)
    assert payload == {
        "id": 7,
        "url": "https://x/7",
        "title": "T",
        "draft": True,
        "source_branch": "f",
        "target_branch": "m",
        "working_branch": "f",
    }


@pytest.mark.parametrize("form", ["model", "dict"])
def test_a_fork_merge_requests_payload_works_on_its_target_branch(form):
    merge_request = _make_mr(from_fork=True)

    payload = mr_to_payload(merge_request if form == "model" else merge_request.model_dump())

    assert (payload["source_branch"], payload["working_branch"]) == ("feature-x", "main")


async def test_a_cached_answer_is_shared_by_the_branch_and_only_by_it():
    lookup = AsyncMock(side_effect=[{"id": 1}, None, {"id": 2}])

    with patch("sessions.repo_state.aget_existing_mr_payload", lookup):
        first = await aget_cached_mr_payload("a/b", "feature-x")
        again = await aget_cached_mr_payload("a/b", "feature-x")
        other_branch = await aget_cached_mr_payload("a/b", "feature-y")
        other_repo = await aget_cached_mr_payload("a/c", "feature-x")

    assert (first, again, other_branch, other_repo) == (
        ({"id": 1}, True),
        ({"id": 1}, True),
        (None, True),
        ({"id": 2}, True),
    )
    assert lookup.await_count == 3


async def test_a_failed_lookup_is_not_cached():
    lookup = AsyncMock(side_effect=[GitlabError("api 500"), {"id": 1}])

    with patch("sessions.repo_state.aget_existing_mr_payload", lookup):
        failed = await aget_cached_mr_payload("a/b", "feature-x")
        retried = await aget_cached_mr_payload("a/b", "feature-x")

    assert (failed, retried) == ((None, False), ({"id": 1}, True))


async def test_forgetting_a_merge_request_drops_only_its_branch():
    lookup = AsyncMock(side_effect=[None, None, {"id": 1}])

    with patch("sessions.repo_state.aget_existing_mr_payload", lookup):
        await aget_cached_mr_payload("a/b", "feature-x")
        await aget_cached_mr_payload("a/b", "feature-y")
        await aforget_merge_request("a/b", "feature-x")
        await aget_cached_mr_payload("a/b", "feature-y")
        forgotten = await aget_cached_mr_payload("a/b", "feature-x")

    assert forgotten == ({"id": 1}, True)
    assert lookup.await_count == 3


async def test_an_answer_read_while_its_branch_was_forgotten_is_not_served():
    answers = iter([None, {"id": 1}])

    async def _lookup(repo_id, ref):
        answer = next(answers)
        if answer is None:
            await aforget_merge_request(repo_id, ref)
        return answer

    with patch("sessions.repo_state.aget_existing_mr_payload", side_effect=_lookup) as lookup:
        stale = await aget_cached_mr_payload("a/b", "feature-x")
        fresh = await aget_cached_mr_payload("a/b", "feature-x")
        again = await aget_cached_mr_payload("a/b", "feature-x")

    assert (stale, fresh, again) == ((None, True), ({"id": 1}, True), ({"id": 1}, True))
    assert lookup.await_count == 2
