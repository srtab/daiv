import logging

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage

from automation.agent.middlewares.model_fallback import LoggedModelFallbackMiddleware


class _NamedModel(GenericFakeChatModel):
    model_name: str


def _models(*names: str) -> list[_NamedModel]:
    return [_NamedModel(messages=iter([]), model_name=name) for name in names]


async def _call(models: list[_NamedModel], failing: dict[str, Exception]) -> ModelResponse:
    async def handler(request: ModelRequest) -> ModelResponse:
        if error := failing.get(request.model.model_name):
            raise error
        return ModelResponse(result=[AIMessage(content=request.model.model_name)])

    primary, *fallbacks = models
    request = ModelRequest(model=primary, messages=[HumanMessage(content="hi")])
    return await LoggedModelFallbackMiddleware(*fallbacks).awrap_model_call(request, handler)


async def test_logs_each_model_given_up_on_with_its_own_error(caplog):
    failing = {"primary": TimeoutError("stalled"), "first": RuntimeError("no credits")}

    response = await _call(_models("primary", "first", "second"), failing)

    assert response.result[0].content == "second"
    assert [(r.levelno, r.args[0], r.exc_info[1]) for r in caplog.records] == [
        (logging.ERROR, name, error) for name, error in failing.items()
    ]


async def test_the_last_models_error_is_raised_and_left_to_the_caller_to_log(caplog):
    failing = {"primary": TimeoutError("stalled"), "last": RuntimeError("no credits")}

    with pytest.raises(RuntimeError, match="no credits"):
        await _call(_models("primary", "last"), failing)

    assert [r.args[0] for r in caplog.records] == ["primary"]
