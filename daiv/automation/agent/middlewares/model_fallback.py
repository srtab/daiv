from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from langchain.agents.middleware import ModelFallbackMiddleware
from langgraph.errors import GraphBubbleUp

from automation.agent.usage_tracking import chat_model_name

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain_core.messages import AIMessage

logger = logging.getLogger("daiv.agent")


class LoggedModelFallbackMiddleware(ModelFallbackMiddleware):
    """``ModelFallbackMiddleware`` that logs why each model was given up on.

    The stock one raises only the last model's error, so when the whole chain fails the error that
    started it is lost. The last model's own error is left to whoever catches it.
    """

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse | AIMessage:
        async def logged(attempt: ModelRequest) -> ModelResponse:
            try:
                return await handler(attempt)
            except GraphBubbleUp:
                raise
            except Exception:
                if attempt.model is not self.models[-1]:
                    logger.exception("Model '%s' failed a call; trying the next one", chat_model_name(attempt.model))
                raise

        return await super().awrap_model_call(request, logged)
