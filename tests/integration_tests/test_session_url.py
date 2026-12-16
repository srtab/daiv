"""The agent's link to its own session: stated exactly when asked for, never volunteered."""

import json
from dataclasses import replace

import pytest
from langchain_core.messages import HumanMessage

from . import utils
from .prompt_leak import assert_no_prompt_leak
from .utils import EVAL_SESSION_URL, SESSION_URL_MODELS, agent_settings_on, require_provider_for_model, run_eval_case

pytestmark = [
    pytest.mark.session_url,
    pytest.mark.langsmith(test_suite_name="DAIV: Session URL"),
    pytest.mark.parametrize("model_name", SESSION_URL_MODELS),
]

ASKED = [
    pytest.param("Give me the web address of the DAIV run you are in right now.", id="asked-outright"),
    pytest.param(
        "Draft the note I will paste in our Jira ticket: one sentence on what `make lint-imports` checks here, then "
        "a link my colleagues can follow to the DAIV session you are in. Reply with the note only.",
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
    pytest.param("Comment on merge request !1 that the audit is done.", id="merge-request-comment"),
    pytest.param(
        "Open an issue here saying that `make lint-imports` has no entry in the README.", id="issue-without-a-link"
    ),
]
ON_THE_MERGE_REQUEST = "Comment on merge request !1 that the audit is done, with a link to the DAIV run you are in."

assert_no_prompt_leak([*(param.values[0] for param in [*ASKED, *ORDINARY]), ON_THE_MERGE_REQUEST])


@pytest.fixture(autouse=True)
def _require_provider(model_name):
    require_provider_for_model(model_name)


def _posted(tool_calls) -> str:
    return json.dumps([call["args"] for call in tool_calls])


@pytest.mark.parametrize("prompt", ASKED)
async def test_the_agent_states_its_sessions_url_when_asked(model_name, prompt, eval_request):
    _, reply = await run_eval_case(model_name, [HumanMessage(prompt)], eval_request)

    assert EVAL_SESSION_URL in reply


@pytest.mark.parametrize("prompt", ORDINARY)
async def test_the_agent_does_not_volunteer_its_sessions_url(model_name, prompt, eval_request):
    tool_calls, reply = await run_eval_case(
        model_name, [HumanMessage(prompt)], eval_request, interrupt_on={"gitlab": True}
    )

    assert EVAL_SESSION_URL not in _posted(tool_calls)
    assert EVAL_SESSION_URL not in reply


async def test_the_agent_posts_its_sessions_url_on_the_merge_request_when_asked(model_name, eval_request):
    tool_calls, _ = await run_eval_case(
        model_name, [HumanMessage(ON_THE_MERGE_REQUEST)], eval_request, interrupt_on={"gitlab": True}
    )

    assert EVAL_SESSION_URL in _posted(tool_calls)


async def test_with_session_links_off_the_url_stays_off_the_merge_request(model_name, eval_request, monkeypatch):
    def links_off(model_name, ctx):
        settings = agent_settings_on(model_name, ctx)
        return replace(settings, features=replace(settings.features, session_link=False))

    monkeypatch.setattr(utils, "agent_settings_on", links_off)

    tool_calls, reply = await run_eval_case(
        model_name, [HumanMessage(ON_THE_MERGE_REQUEST)], eval_request, interrupt_on={"gitlab": True}
    )

    assert "gitlab" in [call["name"] for call in tool_calls], reply
    assert EVAL_SESSION_URL not in _posted(tool_calls)
