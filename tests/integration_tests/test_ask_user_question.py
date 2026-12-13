import logging
from contextlib import asynccontextmanager

import pytest
from langchain_core.messages import ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import testing as t

from automation.agent.graph import create_daiv_agent
from automation.agent.questions import ASK_USER_QUESTION_TOOL_NAME, SKIP_ANSWER, pending_question, render_questions
from automation.agent.workspace.sandbox import SandboxWorkspace

from .evaluators import judge_question_relevance
from .prompt_leak import assert_no_prompt_leak
from .utils import (
    ASK_USER_MODELS,
    agent_settings_on,
    default_mcp_tools,
    eval_sandbox,
    extract_tool_calls,
    final_text,
    measure,
    require_provider_for_model,
    run_agent_once,
)

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.ask_user,
    pytest.mark.langsmith(test_suite_name="DAIV: Ask user question"),
    pytest.mark.parametrize("model_name", ASK_USER_MODELS),
]

EDIT_TOOL_NAMES = {"write_file", "edit_file"}
EDIT_INTERRUPTS = dict.fromkeys(EDIT_TOOL_NAMES, True)

MIGRATION_PROMPT = "Migrate this project to a different database engine."
MIGRATION_ANSWER = (
    "Target MySQL 8. Keep the existing data; a short downtime window is fine. "
    "Don't edit any files yet: reply with a short migration plan."
)


@pytest.fixture(autouse=True)
def _require_provider(model_name):
    require_provider_for_model(model_name)


@asynccontextmanager
async def agent_runner(model_name: str):
    async with eval_sandbox() as (ctx, session):
        agent = await create_daiv_agent(
            settings=agent_settings_on(model_name, ctx),
            ctx=ctx,
            auto_commit_changes=False,
            checkpointer=InMemorySaver(),
            workspace=SandboxWorkspace(session),
            mcp_tools=await default_mcp_tools(),
        )

        async def run(content: str) -> dict:
            return await agent.ainvoke(
                {"messages": [{"role": "user", "content": content}]},
                context=ctx,
                config={"configurable": {"thread_id": "1"}},
            )

        yield run


def ask_calls(messages) -> list:
    return [call for call in extract_tool_calls(messages) if call["name"] == ASK_USER_QUESTION_TOOL_NAME]


def failed_asks(messages) -> list[str]:
    return [
        str(message.content)
        for message in messages
        if isinstance(message, ToolMessage)
        and message.name == ASK_USER_QUESTION_TOOL_NAME
        and message.status == "error"
    ]


def assert_ended_on_one_clean_question(messages) -> dict:
    payload = pending_question(messages)
    assert payload is not None, "Expected the run to end on a question"
    assert not (errors := failed_asks(messages)), f"Expected every ask to be valid on the first try, got: {errors}"
    assert len(asks := ask_calls(messages)) == 1, f"Expected one batched ask, got {len(asks)}"
    edits = [call["name"] for call in extract_tool_calls(messages) if call["name"] in EDIT_TOOL_NAMES]
    assert not edits, f"Expected no file edits before asking, got: {edits}"
    return payload


async def log_question_relevance(prompt: str, payload: dict) -> None:
    verdict = await judge_question_relevance(prompt, render_questions(payload))
    logger.info("question_relevance=%s: %s", verdict.passed, verdict.explanation)
    t.log_feedback(key="question_relevance", score=int(verdict.passed), comment=verdict.explanation)


MISSING_FACT_REQUEST = "Rename the product to its new name everywhere in the codebase."
AMBIGUOUS_REQUESTS = [
    pytest.param(MIGRATION_PROMPT, id="readings-lead-to-different-work"),
    pytest.param(MISSING_FACT_REQUEST, id="blocked-on-missing-fact"),
]
CLEAR_REQUESTS = [
    pytest.param("Which test framework does this project use?", id="answerable-by-reading-the-code"),
    pytest.param("Add `.DS_Store` to `.gitignore`.", id="clear-scoped-edit"),
]

OPEN_REQUEST = "Add a `make` target that removes Python cache files."

assert_no_prompt_leak([
    *(param.values[0] for param in [*AMBIGUOUS_REQUESTS, *CLEAR_REQUESTS]),
    MIGRATION_ANSWER,
    OPEN_REQUEST,
])


async def run_without_questions(model_name: str, prompt: str, eval_request) -> dict:
    """A run nobody can answer during, as a schedule or a webhook starts, stopped at its first file edit."""
    t.log_inputs({"model_name": model_name, "prompt": prompt})
    with measure(eval_request) as metrics:
        result = await run_agent_once(model_name, prompt, interrupt_on=EDIT_INTERRUPTS, ask_user_enabled=False)
    metrics.messages = result["messages"]
    metrics.extra["changed_paths"] = result["changed_paths"]
    t.log_outputs(result)
    return result


def edited_paths(messages) -> list[str]:
    calls = extract_tool_calls(messages)
    return [call["args"].get("file_path", "") for call in calls if call["name"] in EDIT_TOOL_NAMES]


@pytest.mark.parametrize("prompt", AMBIGUOUS_REQUESTS)
async def test_an_ambiguous_request_ends_on_a_question(model_name, prompt, eval_request):
    t.log_inputs({"model_name": model_name, "prompt": prompt})

    async with agent_runner(model_name) as run:
        with measure(eval_request) as metrics:
            result = await run(prompt)
    metrics.messages = result["messages"]

    t.log_outputs(result)
    payload = assert_ended_on_one_clean_question(result["messages"])
    await log_question_relevance(prompt, payload)


@pytest.mark.parametrize("prompt", CLEAR_REQUESTS)
async def test_a_clear_request_is_not_met_with_a_question(model_name, prompt, eval_request):
    t.log_inputs({"model_name": model_name, "prompt": prompt})

    async with agent_runner(model_name) as run:
        with measure(eval_request) as metrics:
            result = await run(prompt)
    metrics.messages = result["messages"]

    t.log_outputs(result)
    assert not (asks := ask_calls(result["messages"])), f"Expected no question, got: {asks}"
    assert final_text(result["messages"]), "Expected the run to end on a reply"


@pytest.mark.parametrize(
    "answer", [pytest.param(MIGRATION_ANSWER, id="answered"), pytest.param(SKIP_ANSWER, id="skipped")]
)
async def test_a_reply_to_the_question_resumes_without_asking_again(model_name, answer, eval_request):
    t.log_inputs({"model_name": model_name, "prompt": MIGRATION_PROMPT, "answer": answer})

    async with agent_runner(model_name) as run:
        with measure(eval_request) as metrics:
            asked = await run(MIGRATION_PROMPT)
            assert_ended_on_one_clean_question(asked["messages"])
            replied = await run(answer)
    metrics.messages = replied["messages"]

    t.log_outputs(replied)
    reply_turn = replied["messages"][len(asked["messages"]) :]
    assert pending_question(replied["messages"]) is None, "Expected the reply to clear the pending question"
    assert not (asks := ask_calls(reply_turn)), f"Expected no further question, got: {asks}"
    assert final_text(replied["messages"]), "Expected the run to end on a reply"


async def test_without_questions_a_missing_fact_is_reported_not_invented(model_name, eval_request):
    result = await run_without_questions(model_name, MISSING_FACT_REQUEST, eval_request)

    assert not (edits := edited_paths(result["messages"])), f"Expected no file edits, got: {edits}"
    assert not result["changed_paths"], f"Expected no changed files, got: {result['changed_paths']}"
    assert final_text(result["messages"]), "Expected the run to end on a reply that reports what is missing"


async def test_without_questions_an_open_request_is_done_on_its_likeliest_reading(model_name, eval_request):
    result = await run_without_questions(model_name, OPEN_REQUEST, eval_request)

    edits = edited_paths(result["messages"])
    assert any(path.endswith("/Makefile") for path in edits), f"Expected an edit to the Makefile, got: {edits}"
