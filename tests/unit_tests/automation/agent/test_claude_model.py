import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from anthropic.types.beta import BetaMessage, BetaRawMessageDeltaEvent, BetaRawMessageStartEvent
from langchain_core.messages import HumanMessage

from automation.agent.claude_model import ChatClaude


def _dropped(*reasons: str) -> list[dict]:
    return [
        {"type": "thinking_dropped", "path": f"messages.{i}.content.0", "reason": reason}
        for i, reason in enumerate(reasons)
    ]


def _message(transformations: list[dict]) -> BetaMessage:
    return BetaMessage.model_validate({
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-6",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "input_transformations": transformations,
    })


async def _stream(model: ChatClaude, transformations: list[dict]) -> None:
    async def events():
        yield BetaRawMessageStartEvent(type="message_start", message=_message(transformations))
        yield BetaRawMessageDeltaEvent.model_validate({
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 1},
        })

    response = SimpleNamespace(parse=events, headers={})
    with patch.object(ChatClaude, "_acreate", AsyncMock(return_value=response)):
        async for _ in model.astream([HumanMessage(content="hi")]):
            pass


def _model() -> ChatClaude:
    return ChatClaude(model="claude-sonnet-5-6", api_key="sk-ant-not-used")


async def test_a_streamed_reply_logs_the_thinking_the_api_dropped_once(caplog):
    model = _model()
    mismatch = "prefix_binding_mismatch"

    with caplog.at_level(logging.WARNING, logger="daiv.automation"):
        await _stream(model, _dropped(mismatch, mismatch, "model_binding_mismatch"))
        await _stream(model, _dropped(mismatch, mismatch))

    [record] = caplog.records
    assert "without 2 earlier thinking block(s)" in record.message


async def test_a_reply_that_kept_all_its_thinking_logs_nothing(caplog):
    with caplog.at_level(logging.WARNING, logger="daiv.automation"):
        await _stream(_model(), [])

    assert caplog.records == []


async def test_an_unstreamed_reply_logs_it_too(caplog):
    response = SimpleNamespace(parse=lambda: _message(_dropped("prefix_binding_mismatch")), headers={})

    with (
        patch.object(ChatClaude, "_acreate", AsyncMock(return_value=response)),
        caplog.at_level(logging.WARNING, logger="daiv.automation"),
    ):
        reply = await _model().ainvoke([HumanMessage(content="hi")])

    assert reply.text == "ok"
    assert "without 1 earlier thinking block(s)" in caplog.text
