from unittest.mock import Mock

import pytest
from langchain.agents.middleware import AgentMiddleware, ModelRequest
from langchain.agents.middleware.types import ExtendedModelResponse, ModelResponse
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from automation.agent.middlewares.stable_prompt import StablePromptMiddleware
from automation.agent.sent_prompt import SENT_PROMPT_KEY, Fact
from automation.agent.synthetic import CHANGED_FACTS_KIND, synthetic_kind


class _Date(AgentMiddleware):
    def __init__(self, today: str) -> None:
        super().__init__()
        self.today = today

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        return [Fact(key="date", value=self.today, statement=f"Today is {self.today}.")]


def _middleware(today: str) -> StablePromptMiddleware:
    middleware = StablePromptMiddleware(model_guidance="")
    middleware.bind([AgentMiddleware(), _Date(today)])
    return middleware


def _request(*messages, sent: str | None = None, system: str = "Monday's prompt") -> ModelRequest:
    return ModelRequest(
        model=GenericFakeChatModel(messages=iter([])),
        messages=[HumanMessage(content="hi"), *messages],
        system_message=SystemMessage(content=system),
        tools=[],
        state={SENT_PROMPT_KEY: sent} if sent else {},
        runtime=Mock(context=Mock(acting_user_id=1)),
    )


class _Handler:
    def __init__(self) -> None:
        self.request: ModelRequest | None = None

    async def __call__(self, request: ModelRequest) -> ModelResponse:
        self.request = request
        return ModelResponse(result=[AIMessage(content="ok")])


async def _first_send() -> str:
    response = await _middleware("Monday").send(_request(), _Handler())
    assert isinstance(response, ExtendedModelResponse)
    return response.command.update[SENT_PROMPT_KEY]


async def _call(today: str, *messages, sent: str) -> tuple[list, list]:
    """The messages the model gets and the ones the call saves."""
    handler = _Handler()
    response = await _middleware(today).awrap_model_call(_request(*messages, sent=sent), handler)
    return handler.request.messages, response.result


async def test_a_later_call_sends_the_first_ones_prompt_and_writes_nothing():
    sent = await _first_send()
    handler = _Handler()

    response = await _middleware("Tuesday").send(_request(sent=sent, system="Tuesday's prompt"), handler)

    assert handler.request.system_prompt == "Monday's prompt"
    assert not isinstance(response, ExtendedModelResponse)


async def test_the_reminder_is_sent_last_and_saved_ahead_of_the_reply():
    messages, saved = await _call("Tuesday", sent=await _first_send())

    assert "Today is Tuesday." in messages[-1].text
    assert synthetic_kind(messages[-1]) == CHANGED_FACTS_KIND
    assert saved[0] is messages[-1]
    assert saved[1].text == "ok"


async def test_a_fact_is_announced_again_only_when_it_changes_or_its_reminder_is_gone():
    sent = await _first_send()
    [*_, reminder], _ = await _call("Tuesday", sent=sent)

    still_visible, _ = await _call("Tuesday", reminder, sent=sent)
    back_to_monday, _ = await _call("Monday", reminder, sent=sent)
    compacted, _ = await _call("Tuesday", AIMessage(content="summary"), sent=sent)

    assert still_visible[-1] is reminder
    assert "Today is Monday." in back_to_monday[-1].text
    assert "Today is Tuesday." in compacted[-1].text


async def test_compactions_summary_call_gets_no_reminder(monkeypatch):
    sent = await _first_send()
    monkeypatch.setattr(
        "automation.agent.middlewares.stable_prompt.get_config", lambda: {"metadata": {"lc_source": "summarization"}}
    )

    messages, saved = await _call("Tuesday", sent=sent)

    assert [message.text for message in messages] == ["hi"]
    assert [message.text for message in saved] == ["ok"]


@pytest.mark.parametrize("state", [None, ""])
async def test_a_cleared_session_writes_its_prompt_anew(state):
    handler = _Handler()
    request = _request(system="Tuesday's prompt").override(state={SENT_PROMPT_KEY: state})

    response = await _middleware("Tuesday").send(request, handler)

    assert handler.request.system_prompt == "Tuesday's prompt"
    assert response.command.update[SENT_PROMPT_KEY]
