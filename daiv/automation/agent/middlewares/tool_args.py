from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain.agents.middleware.types import ModelCallResult

logger = logging.getLogger("daiv.agent")

# The checkpointer stores up to 2**64 - 1, but daiv-sandbox refuses a signed 64-bit overflow.
MIN_INTEGER = -(2**63)
MAX_INTEGER = 2**63 - 1


class ToolArgumentBoundsMiddleware(AgentMiddleware):
    """Clamps the integers in a reply's tool-call arguments to signed 64 bits.

    A checkpoint cannot store a much larger one, so a model that asks for ``limit=10**30`` would otherwise
    fail the whole run when its reply is saved.
    """

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        response = await handler(request)
        return replace(response, result=[self._bounded(m) if isinstance(m, AIMessage) else m for m in response.result])

    def _bounded(self, message: AIMessage) -> AIMessage:
        # Anthropic's content blocks repeat each call's arguments.
        update = {"tool_calls": self._clamp(message.tool_calls), "content": self._clamp(message.content)}
        if update == {"tool_calls": message.tool_calls, "content": message.content}:
            return message
        logger.warning(
            "Clamped an integer over signed 64 bits in a tool call to %s", [c["name"] for c in message.tool_calls]
        )
        return message.model_copy(update=update)

    def _clamp(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {key: self._clamp(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._clamp(item) for item in value]
        if isinstance(value, int) and not MIN_INTEGER <= value <= MAX_INTEGER:
            return MAX_INTEGER if value > 0 else MIN_INTEGER
        return value
