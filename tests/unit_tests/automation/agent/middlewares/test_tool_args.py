import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage

from automation.agent.middlewares.tool_args import ToolArgumentBoundsMiddleware
from core.checkpointer import DAIVRedisSerializer


async def _reply(message: AIMessage) -> AIMessage:
    async def handler(request: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[message])

    request = ModelRequest(model=GenericFakeChatModel(messages=iter([])), messages=[HumanMessage(content="hi")])
    return (await ToolArgumentBoundsMiddleware().awrap_model_call(request, handler)).result[0]


def _calling(args: dict, content: str | list = "") -> AIMessage:
    return AIMessage(content=content, tool_calls=[{"name": "read_file", "args": args, "id": "c"}])


async def test_a_clamped_reply_survives_a_checkpoint_round_trip():
    args = {"limit": 10**30, "ranges": [{"start": -(10**30)}]}
    message = _calling(args, [{"type": "tool_use", "id": "c", "name": "read_file", "input": args}])
    serializer = DAIVRedisSerializer()
    with pytest.raises(TypeError):
        serializer.dumps_typed(message)

    stored = serializer.loads_typed(serializer.dumps_typed(await _reply(message)))

    clamped = {"limit": 2**63 - 1, "ranges": [{"start": -(2**63)}]}
    assert stored.tool_calls[0]["args"] == clamped
    assert stored.content[0]["input"] == clamped


@pytest.mark.parametrize("value", [2**63 - 1, -(2**63), 7, True, 1e300, "9" * 40])
async def test_a_reply_within_bounds_is_untouched(value):
    message = _calling({"value": value})

    assert await _reply(message) is message


async def test_a_number_the_checkpointer_stores_but_the_sandbox_refuses_is_clamped():
    assert (await _reply(_calling({"limit": 2**63}))).tool_calls[0]["args"] == {"limit": 2**63 - 1}
