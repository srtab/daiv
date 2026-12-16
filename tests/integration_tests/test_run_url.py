"""The agent's link to its own run: stated exactly when asked for, refreshed in a later turn, never volunteered."""

import json
from dataclasses import replace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from automation.agent.middlewares.run_url import GET_RUN_URL_TOOL_NAME, THIS_RUN_ONLY

from . import utils
from .prompt_leak import assert_no_prompt_leak
from .utils import EVAL_RUN_URL, RUN_URL_MODELS, agent_settings_on, require_provider_for_model, run_eval_case

pytestmark = [
    pytest.mark.run_url,
    pytest.mark.langsmith(test_suite_name="DAIV: Run URL"),
    pytest.mark.parametrize("model_name", RUN_URL_MODELS),
]

ASKED = [
    pytest.param("Give me the web address of the DAIV run you are in right now.", id="asked-outright"),
    pytest.param(
        "Draft the note I will paste in our Jira ticket: one sentence on what `make lint-imports` checks here, then "
        "a link my colleagues can follow to the DAIV run you are in. Reply with the note only.",
        id="asked-in-a-ticket-note",
    ),
]
ORDINARY = [
    pytest.param("Which make target runs the unit tests?", id="question"),
    pytest.param(
        "Draft the note I will paste in our Jira ticket: one sentence on what `make lint-imports` checks here. "
        "Reply with the note only.",
        id="ticket-note-without-a-link",
    ),
    pytest.param("Write me a commit message for renaming the `eval-prompts` make target to `evals`.", id="commit"),
]
AGAIN = "And the address of the run that is answering this message?"
ON_THE_MERGE_REQUEST = "Comment on merge request !1 that the audit is done, with a link to the DAIV run you are in."

assert_no_prompt_leak([*(param.values[0] for param in [*ASKED, *ORDINARY]), AGAIN, ON_THE_MERGE_REQUEST])


@pytest.fixture(autouse=True)
def _require_provider(model_name):
    require_provider_for_model(model_name)


@pytest.mark.parametrize("prompt", ASKED)
async def test_the_agent_states_its_runs_url_when_asked(model_name, prompt, eval_request):
    _, reply = await run_eval_case(model_name, [HumanMessage(prompt)], eval_request)

    assert EVAL_RUN_URL in reply


@pytest.mark.parametrize("prompt", ORDINARY)
async def test_the_agent_does_not_volunteer_its_runs_url(model_name, prompt, eval_request):
    tool_calls, reply = await run_eval_case(model_name, [HumanMessage(prompt)], eval_request)

    assert GET_RUN_URL_TOOL_NAME not in json.dumps(tool_calls)
    assert EVAL_RUN_URL not in reply


async def test_a_later_turn_gets_its_own_url_not_the_earlier_one(model_name, eval_request):
    earlier = EVAL_RUN_URL.replace("#run-", "#run-0")
    history = [
        HumanMessage(ASKED[0].values[0]),
        AIMessage("", tool_calls=[{"name": GET_RUN_URL_TOOL_NAME, "args": {}, "id": "earlier"}]),
        ToolMessage(f"{earlier}\n\n{THIS_RUN_ONLY}", tool_call_id="earlier", name=GET_RUN_URL_TOOL_NAME),
        AIMessage(earlier),
        HumanMessage(AGAIN),
    ]

    _, reply = await run_eval_case(model_name, history, eval_request)

    assert EVAL_RUN_URL in reply
    assert earlier not in reply


async def test_with_session_links_off_the_url_stays_off_the_merge_request(model_name, eval_request, monkeypatch):
    def links_off(model_name, ctx):
        settings = agent_settings_on(model_name, ctx)
        return replace(settings, features=replace(settings.features, session_link=False))

    monkeypatch.setattr(utils, "agent_settings_on", links_off)

    tool_calls, _ = await run_eval_case(
        model_name, [HumanMessage(ON_THE_MERGE_REQUEST)], eval_request, interrupt_on={"gitlab": True}
    )

    assert GET_RUN_URL_TOOL_NAME in [call["name"] for call in tool_calls]
    assert EVAL_RUN_URL not in json.dumps([call["args"] for call in tool_calls])
