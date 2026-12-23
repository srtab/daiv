import logging

import httpx
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import ModelRequest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel, GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

from automation.agent.middlewares.truncated_response import TRUNCATED_RESPONSE_NUDGE, TruncatedResponseMiddleware
from automation.agent.synthetic import is_synthetic

LENGTH_STOP = {"normalized_finish_reason": "length"}
HALF_CALL = [{"name": "write_file", "args": {"content": "hel"}, "id": "tc-1"}]


def _handler(*responses: AIMessage):
    seen: list[ModelRequest] = []

    async def handler(request: ModelRequest) -> ModelResponse:
        seen.append(request)
        return ModelResponse(result=[responses[len(seen) - 1]])

    return handler, seen


async def _call(handler, terminal="finalize") -> ModelResponse:
    request = ModelRequest(model=GenericFakeChatModel(messages=iter([])), messages=[HumanMessage(content="hi")])
    return await TruncatedResponseMiddleware(terminal=terminal).awrap_model_call(request, handler)


class TestTruncatedResponseMiddleware:
    @pytest.mark.parametrize("metadata", [{}, {"normalized_finish_reason": "stop"}])
    async def test_a_complete_reply_passes_through(self, metadata):
        reply = AIMessage(content="Done.", response_metadata=metadata)
        handler, seen = _handler(reply)

        assert (await _call(handler)).result == [reply]
        assert len(seen) == 1

    async def test_a_cut_off_reply_is_dropped_and_retried_with_a_saved_nudge(self):
        recovered = AIMessage(content="Recovered.")
        handler, seen = _handler(AIMessage(content="", tool_calls=HALF_CALL, response_metadata=LENGTH_STOP), recovered)

        nudge, reply = (await _call(handler)).result

        assert reply is recovered
        assert nudge is seen[1].messages[-1]
        assert nudge.content == TRUNCATED_RESPONSE_NUDGE
        assert is_synthetic(nudge)

    async def test_a_cut_off_responses_api_reply_is_retried(self):
        body = {
            "id": "r-1",
            "object": "response",
            "created_at": 1,
            "model": "gpt-5.4",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        }
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))) as client:
            cut_off = ChatOpenAI(model="gpt-5.4", api_key="k", use_responses_api=True, http_client=client).invoke("hi")
        handler, seen = _handler(cut_off, AIMessage(content="Recovered."))

        assert (await _call(handler)).result[-1].text == "Recovered."
        assert len(seen) == 2

    @pytest.mark.parametrize(("terminal", "prefix"), [("finalize", "The first half\n\nI stopped"), ("error", "ERROR:")])
    async def test_a_second_cut_off_ends_the_loop_flagged_and_logged(self, terminal, prefix, caplog):
        cut_off = AIMessage(content="The first half", id="m-1", tool_calls=HALF_CALL, response_metadata=LENGTH_STOP)
        handler, seen = _handler(cut_off, cut_off)

        with caplog.at_level(logging.ERROR, logger="daiv.agent"):
            reply = (await _call(handler, terminal)).result[-1]

        assert len(seen) == 2
        assert reply.text.startswith(prefix)
        assert "The first half" in reply.text
        assert reply.id == "m-1"
        assert not reply.tool_calls
        assert [record.levelname for record in caplog.records] == ["ERROR"]

    async def test_a_cut_off_tool_call_never_runs(self):
        written = []

        @tool
        def write_file(content: str) -> str:
            """Write a file."""
            written.append(content)
            return "ok"

        class ToolModel(FakeMessagesListChatModel):
            def bind_tools(self, tools, **kwargs):
                return self

        cut_off = AIMessage(content="", tool_calls=HALF_CALL, response_metadata=LENGTH_STOP)
        agent = create_agent(
            model=ToolModel(responses=[cut_off]),
            tools=[write_file],
            middleware=[TruncatedResponseMiddleware(terminal="finalize")],
        )

        messages = (await agent.ainvoke({"messages": [HumanMessage(content="write it")]}))["messages"]

        assert written == []
        assert messages[-1].text.startswith("I stopped")
