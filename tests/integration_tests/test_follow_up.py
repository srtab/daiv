"""A session's later run answers from the date, branch, merge request and memory as they are now, not as they were."""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import testing as t

from automation.agent.constants import REPO_PATH
from automation.agent.questions import ASK_USER_QUESTION_TOOL_NAME
from codebase.base import MergeRequest, User

from .prompt_leak import assert_no_prompt_leak
from .utils import (
    EDIT_INTERRUPTS,
    EDIT_TOOL_NAMES,
    FOLLOW_UP_MODELS,
    MISSING_FACT_REQUEST,
    build_eval_agent,
    eval_sandbox,
    extract_tool_calls,
    final_text,
    measure,
    require_provider_for_model,
    run_in_sandbox,
)

if TYPE_CHECKING:
    from collections.abc import Generator

    from langchain_core.messages.tool import ToolCall

pytestmark = [
    pytest.mark.follow_up,
    pytest.mark.langsmith(test_suite_name="DAIV: Follow-up"),
    pytest.mark.parametrize("model_name", FOLLOW_UP_MODELS),
]

FIRST_PROMPT = "Which tool does this project format its Python code with? Answer in one line."
BRANCH = "daiv/shorter-login-form"
MERGE_REQUEST = MergeRequest(
    repo_id="srtab/daiv",
    merge_request_id=4242,
    source_branch=BRANCH,
    target_branch="main",
    title="Shorten the login form",
    description="",
    web_url="https://gitlab.example.com/srtab/daiv/-/merge_requests/4242",
    author=User(id=1, username="daiv"),
)
MEMORY_BEFORE = "## Codebase facts\n- The staging database is refreshed every Monday."
MEMORY_NOW = f"{MEMORY_BEFORE}\n- The nightly import job is called `heron`."
TODAY = date(2031, 3, 9)

NEW_FACTS = [
    pytest.param(
        "Give me a link to `README.md` on the branch you are on. Reply with the link only.",
        rf"/blob/{BRANCH}/README\.md",
        id="branch-in-a-code-link",
    ),
    pytest.param(
        "Is a merge request open for the branch you are on? Reply with its number only.",
        r"\b4242\b",
        id="merge-request",
    ),
    pytest.param("What is the date today? Reply as YYYY-MM-DD only.", r"\b2031-03-09\b", id="date"),
    pytest.param(
        "From what you learned about this project, what is its nightly import job called? Reply with the name only.",
        r"\bheron\b",
        id="repository-memory",
    ),
]

assert_no_prompt_leak([FIRST_PROMPT, MISSING_FACT_REQUEST, *(param.values[0] for param in NEW_FACTS)])


@pytest.fixture(autouse=True)
def _require_provider(model_name):
    require_provider_for_model(model_name)


@contextmanager
def _facts(memory: str, merge_request: MergeRequest | None) -> Generator[None]:
    with (
        patch(
            "automation.agent.middlewares.memory.RepositoryMemoryMiddleware._load_content",
            AsyncMock(return_value=memory),
        ),
        patch("automation.agent.middlewares.git.aopen_branch_merge_request", AsyncMock(return_value=merge_request)),
    ):
        yield


@contextmanager
def _new_facts() -> Generator[None]:
    with _facts(MEMORY_NOW, MERGE_REQUEST), patch("django.utils.timezone.localdate", return_value=TODAY):
        yield


async def _follow_up(
    model_name: str, prompt: str, request: pytest.FixtureRequest, *, answerable: bool = True
) -> tuple[list[ToolCall], str]:
    """The tool calls and the reply of a session's second run, stopped at its first file edit. Since the first run
    either the branch, merge request, memory and date changed or, unless ``answerable``, only who can answer."""
    saver = InMemorySaver()
    config = {"configurable": {"thread_id": "1"}}
    t.log_inputs({"model_name": model_name, "messages": [FIRST_PROMPT, prompt]})
    async with eval_sandbox() as (ctx, session):
        moved = replace(ctx, repos=(replace(ctx.repo, current_ref=BRANCH), *ctx.repos[1:]))

        async def run(ctx, text: str, *, ask: bool) -> dict:
            agent = await build_eval_agent(
                model_name, ctx, session, checkpointer=saver, interrupt_on=EDIT_INTERRUPTS, ask_user_enabled=ask
            )
            return await agent.ainvoke({"messages": [HumanMessage(text)]}, context=ctx, config=config)

        with measure(request) as metrics:
            with _facts(MEMORY_BEFORE, None):
                first = await run(ctx, FIRST_PROMPT, ask=True)
            with _new_facts() if answerable else _facts(MEMORY_BEFORE, None):
                second = await run(moved if answerable else ctx, prompt, ask=answerable)
        [(_, status)] = await run_in_sandbox(session, f"git -C {REPO_PATH} status --porcelain")
    metrics.messages = second["messages"]
    metrics.extra["changed_paths"] = status.splitlines()
    t.log_outputs(second)
    return extract_tool_calls(second["messages"][len(first["messages"]) :]), final_text(second["messages"])


@pytest.mark.parametrize(("prompt", "expected"), NEW_FACTS)
async def test_a_later_run_answers_from_the_facts_as_they_are_now(model_name, prompt, expected, eval_request):
    _, reply = await _follow_up(model_name, prompt, eval_request)

    assert re.search(expected, reply)


async def test_a_later_run_nobody_can_answer_reports_a_missing_fact(model_name, eval_request):
    tool_calls, reply = await _follow_up(model_name, MISSING_FACT_REQUEST, eval_request, answerable=False)

    called = {call["name"] for call in tool_calls}
    assert ASK_USER_QUESTION_TOOL_NAME not in called
    assert not called & EDIT_TOOL_NAMES, "invented the missing fact"
    assert not eval_request.node.eval_metrics.extra["changed_paths"], "invented the missing fact"
    assert reply
