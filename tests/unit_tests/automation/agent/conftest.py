from unittest.mock import AsyncMock, Mock, patch

import pytest

from automation.agent.constants import EXTRA_REPOS_PATH
from automation.agent.context import RepoHandle, WorkerClone
from codebase.base import MergeRequest, User
from codebase.repo_config import Checkout


@pytest.fixture(autouse=True)
def _no_unusable_model_reported_yet():
    from automation.agent import configured_models

    configured_models._reported.clear()


@pytest.fixture
def emit_custom_event():
    """Stub the sink ``streamed_assistant_message`` dispatches through.

    Shared so the patch target lives in one place: an ``assert_not_awaited()`` against a stale
    target passes vacuously, which is exactly the "message silently never streams" failure these
    tests exist to catch.
    """
    with patch("automation.agent.utils.adispatch_custom_event", AsyncMock()) as emit:
        yield emit


def make_merge_request(**overrides) -> MergeRequest:
    defaults = {
        "repo_id": "owner/repo",
        "merge_request_id": 42,
        "source_branch": "feature",
        "target_branch": "main",
        "title": "Test MR",
        "description": "Test description",
        "web_url": "https://example.com/owner/repo/-/merge_requests/42",
        "author": User(id=1, username="testuser"),
    }
    defaults.update(overrides)
    return MergeRequest(**defaults)


def declared_parameters(block: dict) -> list[str]:
    """The parameters of the tool a ``tool_addition`` or an ``additional_tools`` block declares."""
    schema = block["tool"]["definition"]["input_schema"] if "tool" in block else block["tools"][0]["parameters"]
    return list(schema["properties"])


def make_repo_handle(
    slug: str,
    *,
    current_ref: str = "main",
    default_branch: str = "main",
    head_detached: bool = False,
    workspace_path: str | None = None,
) -> RepoHandle:
    """A handle at ``workspace_path``, an extra repository's ``/workspace/repos/<slug>`` by default."""
    return RepoHandle(
        repo_id=slug,
        client=Mock(),
        repository=Mock(slug=slug),
        clone=WorkerClone(repo=Mock(), seconds=0.0),
        config=Mock(default_branch=default_branch, checkout=Checkout()),
        ref=current_ref,
        current_ref=current_ref,
        head_detached=head_detached,
        workspace_path=workspace_path or f"{EXTRA_REPOS_PATH}/{slug}",
    )
