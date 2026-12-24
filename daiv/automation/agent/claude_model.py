from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from langchain_anthropic import ChatAnthropic
from pydantic import PrivateAttr

if TYPE_CHECKING:
    from langchain_core.outputs import ChatResult

logger = logging.getLogger("daiv.automation")


class ChatClaude(ChatAnthropic):
    """``ChatAnthropic`` that logs the thinking blocks the API left out of a request because the conversation before
    them changed, which langchain-anthropic discards.

    The call succeeds without that reasoning, so the log is the only sign that the history or the prompt was edited. A
    block left out once is left out of every later call, so only a rise in their number is logged.
    """

    _dropped_thinking: int = PrivateAttr(default=0)

    def _make_message_chunk_from_anthropic_event(self, event: Any, **kwargs: Any) -> Any:
        if event.type == "message_start":
            self._log_dropped_thinking(event.message)
        return super()._make_message_chunk_from_anthropic_event(event, **kwargs)

    def _format_output(self, data: Any, **kwargs: Any) -> ChatResult:
        self._log_dropped_thinking(data)
        return super()._format_output(data, **kwargs)

    def _log_dropped_thinking(self, message: Any) -> None:
        dropped = sum(
            entry.type == "thinking_dropped" and entry.reason == "prefix_binding_mismatch"
            for entry in getattr(message, "input_transformations", None) or ()
        )
        if dropped > self._dropped_thinking:
            logger.warning(
                "'%s' answered without %d earlier thinking block(s): the prompt, tools or messages before them changed",
                self.model,
                dropped,
            )
        self._dropped_thinking = max(dropped, self._dropped_thinking)
