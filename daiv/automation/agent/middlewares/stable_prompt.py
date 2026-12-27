from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, Protocol, cast, runtime_checkable

from deepagents.middleware.summarization import SUMMARIZATION_EVENT_KEY
from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import ExtendedModelResponse, PrivateStateAttr
from langchain_core.messages import RemoveMessage
from langchain_core.runnables.config import ensure_config
from langgraph.types import Command

from automation.agent.mcp.schemas import UserMcpServer
from automation.agent.middlewares.reminders import persist_reminder
from automation.agent.middlewares.summarization import event_without
from automation.agent.sent_prompt import SENT_PROMPT_KEY, Mention, SentPrompt, session_tools
from automation.agent.synthetic import CHANGED_FACTS_KIND, synthetic_kind, synthetic_message

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain.agents.middleware.types import ModelCallResult
    from langchain_core.messages import AnyMessage, HumanMessage
    from langchain_core.tools import BaseTool

    from automation.agent.context import RuntimeCtx
    from automation.agent.sent_prompt import Fact

logger = logging.getLogger("daiv.agent")

FACTS_KWARG = "daiv_facts"
MENTIONS_KWARG = "daiv_mentions"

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


@runtime_checkable
class MentionsSkills(Protocol):
    """A middleware whose part of the system prompt names skills, which not every run of the session has."""

    def prompt_mentions(self, state: Mapping[str, Any]) -> list[Mention]: ...


class StablePromptState(AgentState):
    sent_prompt: Annotated[NotRequired[str | None], PrivateStateAttr]
    """The :class:`~automation.agent.sent_prompt.SentPrompt` every call of the session sends, as its ``dump``."""


def _person(request: ModelRequest) -> int | None:
    """The person the run of ``request`` acts for."""
    return cast("RuntimeCtx", request.runtime.context).acting_user_id


class StablePromptMiddleware(AgentMiddleware):
    """Sends every model call of a session with the system prompt and tools its first call sent, and tells the agent
    what changed since in a reminder.

    The two halves sit at different depths. ``send`` runs in ``AgentsMemoryMiddleware``, the last to write the system
    prompt. The reminder is a message, so it is added here, ahead of ``InlineToolDefinitionsMiddleware``. A fact is
    announced when it differs from the last reminder about it still in the conversation, or else from the sent
    prompt, so one that compaction summarized away is announced again.

    What a run may not be shown is not announced as removed: when the sent prompt or a reminder names a skill or a
    plugin's subagent this run lacks, or a tool of another person's own MCP server, ``withdrawal`` forgets the prompt
    and every reminder, and the run writes the prompt anew. ``AgentsMemoryMiddleware`` asks for it before the run's
    first model call, because compaction, which sits outside this middleware, reads the history first. It has no hook
    of its own here: deepagents runs the skills' one after it, and a restored thread has no skills until then.
    """

    state_schema = StablePromptState

    def __init__(
        self, *, model_guidance: str, mcp_tools: Iterable[BaseTool] = (), plugin_subagents: Iterable[str] = ()
    ) -> None:
        super().__init__()
        self._model_guidance = model_guidance
        self._own_tools = [f"{tool.name}: {tool.description}" for tool in mcp_tools if UserMcpServer.is_personal(tool)]
        self._plugin_subagents = list(plugin_subagents)
        self._sources: list[StatesFacts] = []
        self._naming: list[MentionsSkills] = []

    def bind(self, stack: Sequence[AgentMiddleware]) -> None:
        """Read the prompt's facts and mentions from the middlewares of ``stack`` that have some."""
        self._sources = [middleware for middleware in stack if isinstance(middleware, StatesFacts)]
        self._naming = [middleware for middleware in stack if isinstance(middleware, MentionsSkills)]

    def withdrawal(self, state: Mapping[str, Any], person: int | None) -> dict[str, Any]:
        """The state update that forgets what a run acting for ``person`` may not be shown, empty when it may be
        shown all of it. ``state`` holds the run's skills."""
        messages = state["messages"]
        reminders = [message for message in messages if synthetic_kind(message) == CHANGED_FACTS_KIND]
        sent = SentPrompt.of_state(state)
        named = {
            *(sent.mentions if sent is not None else ()),
            *(Mention(*mention) for message in reminders for mention in message.additional_kwargs[MENTIONS_KWARG]),
        }
        lines = {mention.line for mention in self._mentions(state, person)}
        if all(mention.may_stay(lines, person) for mention in named):
            return {}
        logger.info("[%s] The session's prompt names what this run lacks; writing it again", self.name)
        removed = [message.id for message in reminders if message.id]
        update: dict[str, Any] = {SENT_PROMPT_KEY: None, "messages": [RemoveMessage(id=id_) for id_ in removed]}
        if event := state.get(SUMMARIZATION_EVENT_KEY):
            update[SUMMARIZATION_EVENT_KEY] = event_without(event, messages, removed)
        return update

    def _mentions(self, state: Mapping[str, Any], person: int | None) -> frozenset[Mention]:
        """What this run's prompt names that another run may lack. The tools of a personal server are the acting
        person's own, since no other person's load."""
        return frozenset({
            *(mention for middleware in self._naming for mention in middleware.prompt_mentions(state)),
            *(Mention.of(tool, owner=person) for tool in self._own_tools),
            *(Mention.of(line) for line in self._plugin_subagents),
        })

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
        # The reminder names what was removed too, and it can outlive the prompt that did.
        mentions = self._mentions(request.state, _person(request)) | (sent.mentions if sent is not None else set())
        reminder.additional_kwargs[MENTIONS_KWARG] = [list(mention) for mention in mentions]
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
        sent = SentPrompt.of(
            request,
            await self._prompt_facts(request),
            model_guidance=self._model_guidance,
            mentions=self._mentions(request.state, _person(request)),
        )
        response = await handler(sent.replay(request))
        return ExtendedModelResponse(model_response=response, command=Command(update={SENT_PROMPT_KEY: sent.dump()}))

    async def _prompt_facts(self, request: ModelRequest) -> list[Fact]:
        return [fact for source in self._sources for fact in await source.prompt_facts(request)]

    @staticmethod
    def _is_summary_call() -> bool:
        """Whether compaction makes this call, to summarize a history that no reminder would join."""
        return ensure_config()["metadata"].get("lc_source") == "summarization"

    @staticmethod
    def _reminder(
        facts: Sequence[Fact], records: Mapping[str, str], messages: Sequence[AnyMessage]
    ) -> HumanMessage | None:
        told: dict[str, str] = {}
        for message in messages:
            if synthetic_kind(message) == CHANGED_FACTS_KIND:
                told |= message.additional_kwargs[FACTS_KWARG]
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
