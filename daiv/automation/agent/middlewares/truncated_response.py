from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage

from automation.agent.middlewares.reminders import call_with_reminder
from automation.agent.usage_tracking import chat_model_name
from automation.agent.utils import streamed_assistant_message

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain.agents.middleware.types import ModelCallResult

logger = logging.getLogger("daiv.agent")

# OpenAI chat completions and OpenRouter, OpenAI Responses, Anthropic, Google.
LENGTH_STOP_REASONS = frozenset({"length", "max_output_tokens", "max_tokens", "MAX_TOKENS"})

TRUNCATED_RESPONSE_NUDGE = (
    "<system-reminder>"
    "Your previous reply hit the output token limit and was discarded; none of its tool calls ran. "
    "Continue the task with shorter replies: make fewer tool calls at once, and write a large file in several "
    "smaller edits."
    "</system-reminder>"
)


class TruncatedResponseMiddleware(AgentMiddleware):
    """Retry a reply the model's output token limit cut off, and say so when the retry is cut off too.

    A cut-off tool call either parses to no tool call, which ends the agent loop as if the task were done, or, when
    streamed, to one with half its arguments, which would run. So no tool call of a cut-off reply is kept.

    Works in ``awrap_model_call`` so it adds no graph node (see ``StepBudgetMiddleware.bind``). ``terminal`` is
    ``LoopBreakerMiddleware``'s: ``"error"`` (subagents) ends with the ``ERROR:`` text the caller parses, and
    ``"finalize"`` (parent) with a notice for the user. Both keep the text the model did write.
    """

    def __init__(self, *, terminal: Literal["error", "finalize"]) -> None:
        super().__init__()
        self.terminal = terminal

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        response = await handler(request)
        if self._truncated_reply(response) is None:
            return response

        model_name = chat_model_name(request.model)
        logger.warning("Reply from '%s' was cut off at the output token limit; retrying once.", model_name)
        response = await call_with_reminder(request, handler, TRUNCATED_RESPONSE_NUDGE, kind="truncated_response")
        if (reply := self._truncated_reply(response)) is None:
            return response

        logger.error("Reply from '%s' was cut off at the output token limit twice; ending the run.", model_name)
        return replace(response, result=[*response.result[:-1], await self._flagged(reply)])

    @staticmethod
    def _truncated_reply(response: ModelResponse) -> AIMessage | None:
        message = response.result[-1]
        if not isinstance(message, AIMessage):
            return None
        metadata = message.response_metadata
        reason = (
            metadata.get("finish_reason")
            or metadata.get("stop_reason")
            or (metadata.get("incomplete_details") or {}).get("reason")
        )
        return message if reason in LENGTH_STOP_REASONS else None

    async def _flagged(self, reply: AIMessage) -> AIMessage:
        if self.terminal == "error":
            notice = (
                "ERROR: stopped because the reply was cut off at the model's output token limit twice. The task did "
                "NOT complete — this is a failure, not a result."
            )
            return self._text_only(reply, f"{notice}\n\nPartial reply:\n{reply.text}" if reply.text else notice)
        # Only the notice is streamed: the partial text already was, as the model wrote it.
        notice = await streamed_assistant_message(
            "I stopped because my reply was cut off at the model's output token limit twice, and could not complete "
            "the task."
        )
        return self._text_only(reply, f"{reply.text}\n\n{notice.text}") if reply.text else notice

    @staticmethod
    def _text_only(reply: AIMessage, text: str) -> AIMessage:
        """``reply`` with ``text`` as its whole content: no tool call, and no reasoning a provider would refuse back."""
        return AIMessage(
            id=reply.id, content=text, response_metadata=reply.response_metadata, usage_metadata=reply.usage_metadata
        )
