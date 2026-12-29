"""Shared scaffolding for the manager tests.

``BaseManager.__init__`` builds a ``RepoClient``, so every test that drives a manager stubs it out. One stub here
rather than one per module, so a new ``__init__`` dependency is a single edit.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sessions.executor.lock import NoLock
from sessions.merge_request_runs.base import BaseManager
from skills.catalog import SkillCatalog

from automation.agent.workspace.disk import DiskWorkspace
from codebase.base import GitPlatform, Scope
from tests.unit_tests.sessions.executor.conftest import agent_stack, resolved_to


def stub_client() -> MagicMock:
    """A ``RepoClient`` stand-in on GitLab whose bot is ``daiv-bot``."""
    client = MagicMock()
    client.git_platform = GitPlatform.GITLAB
    client.current_user.username = "daiv-bot"
    return client


def _stub_init(client: MagicMock):
    def _init(self, *, repo_id, thread_id, mention_comment_id=None, mention_note_id=None, requeue=None):
        self.repo_id = repo_id
        self.thread_id = thread_id
        self.mention_comment_id = mention_comment_id
        self.mention_note_id = mention_note_id
        self.requeue = requeue
        self.client = client

    return _init


@pytest.fixture
def stub_base_init():
    with patch.object(BaseManager, "__init__", _stub_init(stub_client())):
        yield


@pytest.fixture
def captured_client():
    """Stub ``BaseManager.__init__`` so every manager instance shares one client mock the test can inspect."""
    client = stub_client()
    with patch.object(BaseManager, "__init__", _stub_init(client)):
        yield client


def clone_raising(exc: Exception) -> MagicMock:
    """A ``set_runtime_ctx`` stand-in whose clone fails with ``exc``."""
    entered = MagicMock()
    entered.__aenter__ = AsyncMock(side_effect=exc)
    return MagicMock(return_value=entered)


def addressor_ctx() -> SimpleNamespace:
    """The ``RuntimeCtx`` the stubbed clone yields: only what the executor reads, the clone's working dir included."""
    return SimpleNamespace(
        config=MagicMock(),
        repo=SimpleNamespace(ref="feature", clone_seconds=0.0, submodules=()),
        gitrepo=SimpleNamespace(working_dir="/clone"),
        plugins=(),
        skills=SkillCatalog(),
        extra_repos=(),
        repos=(),
        sandbox=None,
        sandbox_client=None,
        bot_username="daiv",
        scope=Scope.MERGE_REQUEST,
    )


def addressor_agent(*, state_values: dict | None = None, **ainvoke) -> MagicMock:
    """An agent whose ``ainvoke`` is an ``AsyncMock(**ainvoke)`` and whose checkpoint holds ``state_values``."""
    agent = MagicMock()
    agent.get_name.return_value = "daiv"
    agent.ainvoke = AsyncMock(**ainvoke)
    agent.aget_state = AsyncMock(return_value=SimpleNamespace(values=state_values or {}))
    return agent


@contextmanager
def addressor_run(
    agent: MagicMock,
    *,
    draft_published: bool = False,
    kwargs_error: Exception | None = None,
    stub_recovery: bool = True,
    real_lock: bool = False,
    ctx=None,
    context=None,
    resolve=None,
    site=None,
    checkpointed=None,
):
    """Stub the executor around ``agent`` for one manager run; yield the ``agent_stack`` namespace plus ``recover``.

    ``stub_recovery=False`` keeps the real draft recovery (``recover`` is then ``None``). ``real_lock`` keeps the
    real session lock; otherwise the run is unlocked and needs no database.
    """
    resolve = resolve or MagicMock(return_value=resolved_to("m", thinking_level="medium"), side_effect=kwargs_error)
    recovery = (
        patch(
            "sessions.executor.run.recover_draft",
            AsyncMock(return_value=SimpleNamespace(created_merge_request=False) if draft_published else None),
        )
        if stub_recovery
        else nullcontext()
    )
    with (
        agent_stack(agent, ctx=ctx, context=context, resolve=resolve, site=site, checkpointed=checkpointed) as stack,
        nullcontext() if real_lock else patch.object(BaseManager, "_lock_policy", return_value=NoLock()),
        patch.object(DiskWorkspace, "aplace_skills", AsyncMock()),
        recovery as recover,
    ):
        stack.recover = recover
        yield stack
