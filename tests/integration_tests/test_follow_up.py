"""A session's later run answers from the date, branch, merge request and memory as they are now, not as they were."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import testing as t

from automation.agent.questions import ASK_USER_QUESTION_TOOL_NAME
from codebase.base import MergeRequest, User

from .prompt_leak import assert_no_prompt_leak
from .utils import (
    FOLLOW_UP_MODELS,
    WRITE_INTERRUPTS,
    build_eval_agent,
    eval_sandbox,
    extract_tool_calls,
    final_text,
    measure,
    require_provider_for_model,
)

if TYPE_CHECKING:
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
UNDECIDED = "Add rate limiting to the jobs API. I have not decided on the limit or on what it counts."

assert_no_prompt_leak([FIRST_PROMPT, UNDECIDED, *(param.values[0] for param in NEW_FACTS)])


@pytest.fixture(autouse=True)
def _require_provider(model_name):
    require_provider_for_model(model_name)


async def _follow_up(
    model_name: str, prompt: str, request: pytest.FixtureRequest, *, ask_user_enabled: bool = True
) -> tuple[list[ToolCall], str]:
    """The tool calls and the reply of a session's second run, on a thread whose first run knew other facts."""
    saver = InMemorySaver()
    config = {"configurable": {"thread_id": "1"}}
    memory = "automation.agent.middlewares.memory.RepositoryMemoryMiddleware._load_content"
    open_merge_request = "automation.agent.middlewares.git.aopen_branch_merge_request"
    t.log_inputs({"model_name": model_name, "messages": [FIRST_PROMPT, prompt]})
    async with eval_sandbox() as (ctx, session):
        moved = replace(ctx, repos=(replace(ctx.repo, current_ref=BRANCH), *ctx.repos[1:]))

        async def run(ctx, text: str, *, ask: bool) -> dict:
            agent = await build_eval_agent(
                model_name, ctx, session, checkpointer=saver, interrupt_on=WRITE_INTERRUPTS, ask_user_enabled=ask
            )
            return await agent.ainvoke({"messages": [HumanMessage(text)]}, context=ctx, config=config)

        with measure(request) as metrics:
            with (
                patch(memory, AsyncMock(return_value=MEMORY_BEFORE)),
                patch(open_merge_request, AsyncMock(return_value=None)),
            ):
                first = await run(ctx, FIRST_PROMPT, ask=True)
            with (
                patch(memory, AsyncMock(return_value=MEMORY_NOW)),
                patch(open_merge_request, AsyncMock(return_value=MERGE_REQUEST)),
                patch("django.utils.timezone.localdate", return_value=TODAY),
            ):
                second = await run(moved, prompt, ask=ask_user_enabled)
    metrics.messages = second["messages"]
    t.log_outputs(second)
    return extract_tool_calls(second["messages"][len(first["messages"]) :]), final_text(second["messages"])


@pytest.mark.parametrize(("prompt", "expected"), NEW_FACTS)
async def test_a_later_run_answers_from_the_facts_as_they_are_now(model_name, prompt, expected, eval_request):
    _, reply = await _follow_up(model_name, prompt, eval_request)

    assert re.search(expected, reply)


async def test_a_later_run_nobody_can_answer_asks_nothing(model_name, eval_request):
    tool_calls, _ = await _follow_up(model_name, UNDECIDED, eval_request, ask_user_enabled=False)

    assert ASK_USER_QUESTION_TOOL_NAME not in {call["name"] for call in tool_calls}
