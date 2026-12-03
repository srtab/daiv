from unittest.mock import MagicMock, patch

from django.core.cache import cache

import pytest
from sessions.repo_state import aforget_merge_request, aget_existing_mr_payload, merge_request_cache_key, mr_to_payload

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
    from gitlab.exceptions import GitlabError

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
    }


def test_the_merge_request_cache_key_names_the_repository_and_branch():
    assert merge_request_cache_key("a/b", "feature-x") != merge_request_cache_key("a/b", "feature-y")
    assert merge_request_cache_key("a/b", "feature-x") != merge_request_cache_key("a/c", "feature-x")


async def test_forgetting_a_merge_request_drops_only_its_branch():
    await cache.aset(merge_request_cache_key("a/b", "feature-x"), {"merge_request": None})
    await cache.aset(merge_request_cache_key("a/b", "feature-y"), {"merge_request": None})

    await aforget_merge_request("a/b", "feature-x")

    assert await cache.aget(merge_request_cache_key("a/b", "feature-x")) is None
    assert await cache.aget(merge_request_cache_key("a/b", "feature-y")) is not None
    await cache.adelete(merge_request_cache_key("a/b", "feature-y"))
