from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Annotated, NotRequired, Protocol, runtime_checkable

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import ExtendedModelResponse, PrivateStateAttr
from langgraph.config import get_config
from langgraph.types import Command

from automation.agent.middlewares.reminders import persist_reminder
from automation.agent.sent_prompt import SENT_PROMPT_KEY, SentPrompt, session_tools
from automation.agent.synthetic import synthetic_kind, synthetic_message

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain.agents.middleware.types import ModelCallResult
    from langchain_core.messages import AnyMessage, HumanMessage

    from automation.agent.sent_prompt import Fact

logger = logging.getLogger("daiv.agent")

CHANGED_FACTS_KIND = "changed_facts"
FACTS_KWARG = "daiv_facts"

CHANGED_FACTS_REMINDER = """\
<system-reminder>
Your system prompt and tool descriptions were written when this session started. The facts below have changed since. \
They replace what the system prompt, the tool descriptions and any earlier reminder say about the same subject.

{facts}
</system-reminder>"""
_REMINDER_TAG = re.compile(r"<(?=\s*/?\s*system-reminder)", re.IGNORECASE)


@runtime_checkable
class StatesFacts(Protocol):
    """A middleware whose part of the system prompt states facts that can change during a session."""

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        """The facts as they are now. One it can't tell on this call is left out, and the agent keeps what it knows."""
        ...


class StablePromptState(AgentState):
    sent_prompt: Annotated[NotRequired[str | None], PrivateStateAttr]
    """The :class:`~automation.agent.sent_prompt.SentPrompt` every call of the session sends, as its ``dump``."""


class StablePromptMiddleware(AgentMiddleware):
    """Sends every model call of a session with the system prompt and tools its first call sent, and tells the agent
    what changed since in a reminder.

    The two halves sit at different depths. ``send`` runs in ``AgentsMemoryMiddleware``, the last to write the system
    prompt. The reminder is a message, so it is added here, ahead of ``InlineToolDefinitionsMiddleware``. A fact is
    announced when it differs from the last reminder about it still in the conversation, or else from the sent
    prompt, so one that compaction summarized away is announced again.
    """

    state_schema = StablePromptState

    def __init__(self, *, model_guidance: str) -> None:
        super().__init__()
        self._model_guidance = model_guidance
        self._sources: list[StatesFacts] = []

    def bind(self, stack: Iterable[AgentMiddleware]) -> None:
        """Read the prompt's facts from the middlewares of ``stack`` that state some."""
        self._sources = [middleware for middleware in stack if isinstance(middleware, StatesFacts)]

    def kept(self, request: ModelRequest) -> SentPrompt | None:
        """The sent prompt this run's calls repeat, ``None`` when the next one writes it anew."""
        return SentPrompt.for_request(request, model_guidance=self._model_guidance)

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        if self._is_summary_call():
            return await handler(request)
        facts = [*await self._prompt_facts(request), *(tool.fact for tool in session_tools(request))]
        sent = self.kept(request)
        records = sent.records if sent is not None else {fact.key: fact.record for fact in facts}
        if (reminder := self._reminder(facts, records, request.messages)) is None:
            return await handler(request)
        response = await handler(request.override(messages=[*request.messages, reminder]))
        return persist_reminder(response, reminder)

    async def send(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        """Send ``request``, whose system prompt is complete, with the session's sent prompt; without one that fits,
        send it as it is and keep it."""
        if (sent := self.kept(request)) is not None:
            return await handler(sent.replay(request))
        if request.state.get(SENT_PROMPT_KEY):
            logger.info(
                "[%s] The session's tools or model guidance changed; writing its system prompt again", self.name
            )
        sent = SentPrompt.of(request, await self._prompt_facts(request), model_guidance=self._model_guidance)
        response = await handler(sent.replay(request))
        return ExtendedModelResponse(model_response=response, command=Command(update={SENT_PROMPT_KEY: sent.dump()}))

    async def _prompt_facts(self, request: ModelRequest) -> list[Fact]:
        return [fact for source in self._sources for fact in await source.prompt_facts(request)]

    @staticmethod
    def _is_summary_call() -> bool:
        """Whether compaction makes this call, to summarize a history that no reminder would join."""
        try:
            config = get_config()
        except RuntimeError:
            return False
        return (config.get("metadata") or {}).get("lc_source") == "summarization"

    @staticmethod
    def _reminder(
        facts: Sequence[Fact], records: Mapping[str, str], messages: Sequence[AnyMessage]
    ) -> HumanMessage | None:
        told: dict[str, str] = {}
        for message in messages:
            if synthetic_kind(message) == CHANGED_FACTS_KIND:
                told |= message.additional_kwargs.get(FACTS_KWARG) or {}
        news = [
            fact
            for fact in facts
            if (told[fact.key] != fact.digest if fact.key in told else fact.changed_from(records.get(fact.key)))
        ]
        if not news:
            return None
        text = "\n\n".join(fact.announcement(records.get(fact.key)) for fact in news)
        text = _REMINDER_TAG.sub("&lt;", text)
        reminder = synthetic_message(CHANGED_FACTS_REMINDER.format(facts=text), kind=CHANGED_FACTS_KIND)
        reminder.additional_kwargs[FACTS_KWARG] = {fact.key: fact.digest for fact in news}
        return reminder
