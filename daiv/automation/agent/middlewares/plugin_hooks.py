from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, TypedDict, cast

from django.utils import translation

from langchain.agents.middleware import AgentMiddleware, AgentState, hook_config
from langchain.agents.middleware.types import ExtendedModelResponse, PrivateStateAttr
from langchain_core.messages import AIMessage
from langchain_core.runnables.config import ensure_config
from langgraph.types import Command
from plugins.conf import settings
from plugins.hooks import SESSION_START, USER_PROMPT_SUBMIT

from automation.agent.context import message_language
from automation.agent.hooks.events import SessionSource, SessionStart, UserPromptSubmit
from automation.agent.hooks.replies import (
    PromptHooksNeverStartedError,
    ReplyText,
    hook_reply,
    is_checked,
    is_kept_from_agent,
    keep_from_agent,
    mark_checked,
    mark_reply,
)
from automation.agent.hooks.runner import HookOutcome
from automation.agent.hooks.texts import HOOK_TEXT_KWARG
from automation.agent.memory_marks import is_left_out_of_memory
from automation.agent.middlewares.summarization import SharedHistoryMiddleware
from automation.agent.synthetic import is_person_message, unsigned_words
from automation.agent.utils import streamed_assistant_message
from automation.signals import message_blocked

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain.agents.middleware.types import ModelCallResult
    from langchain_core.messages import AnyMessage, HumanMessage
    from langgraph.runtime import Runtime
    from plugins.runs import RunPlugin

    from automation.agent.context import RuntimeCtx
    from automation.agent.hooks.events import HookEvent
    from automation.agent.hooks.runner import PluginStop
    from automation.agent.hooks.texts import HookText, HookTexts
    from automation.agent.workspace.base import Workspace

SESSION_HOOKS_KEY = "session_hooks"


class SessionHooks(TypedDict):
    """Which plugins' ``SessionStart`` hooks a session has run.

    ``plugins`` holds, by plugin id, the digest of the compaction summary the hooks last ran for, empty before any.
    ``cleared`` says that ``/clear`` emptied the session and no run since has started the hooks of all its plugins, so
    a plugin's next start is a ``clear``.
    """

    cleared: bool
    plugins: dict[str, str]


CLEARED_SESSION_HOOKS = SessionHooks(cleared=True, plugins={})


def session_hooks_without(state: Mapping[str, Any], message_ids: Collection[str]) -> dict[str, Any]:
    """The state update that lets the ``SessionStart`` hooks whose text goes with the messages ``message_ids`` run
    again, empty when none of it does."""
    texts = [
        text
        for message in state["messages"]
        if message.id in message_ids
        for text in message.additional_kwargs.get(HOOK_TEXT_KWARG, ())
        if text["source"]
    ]
    if not texts:
        return {}
    record = state[SESSION_HOOKS_KEY]
    lost = {str(text["plugin_id"]) for text in texts}
    return {
        SESSION_HOOKS_KEY: SessionHooks(
            cleared=record["cleared"] or any(text["source"] == SessionSource.CLEAR for text in texts),
            plugins={plugin_id: digest for plugin_id, digest in record["plugins"].items() if plugin_id not in lost},
        )
    }


class PluginHooksState(AgentState):
    session_hooks: Annotated[NotRequired[SessionHooks | None], PrivateStateAttr]


class PluginHooksMiddleware(AgentMiddleware):
    """Runs the hooks of the run's plugins and adds what they told the agent to every model request.

    The ``SessionStart`` hooks of a plugin run at its first run in the session, at the first after a ``/clear``, and
    after each compaction, which this middleware sees as a new summary at the head of a request.

    The ``UserPromptSubmit`` hooks run after them, once a run, with the message it brings and any that an earlier run
    left unchecked. One can end the run before its agent reads anything. What a hook blocked, or what DAIV could not
    have checked, is marked together with the reply, so no later agent reads either.

    Args:
        workspace: Where the hooks run, once the plugins are in place.
        texts: The run's hook text, shared with the summarization middleware.
    """

    state_schema = PluginHooksState

    def __init__(self, *, workspace: Workspace, texts: HookTexts) -> None:
        super().__init__()
        self._workspace = workspace
        self._texts = texts
        self._compactions: dict[str, HookOutcome] = {}

    @hook_config(can_jump_to=["end"])
    async def abefore_agent(self, state: Mapping[str, Any], runtime: Runtime[RuntimeCtx]) -> dict[str, Any] | None:  # ty: ignore[incompatible-method-override]
        context = runtime.context
        update, texts = await self._start_session(state, context)
        messages = self._unchecked(state["messages"], context.message_ids)
        plugins = self._with_hooks(USER_PROMPT_SUBMIT)
        if not messages or not plugins:
            if texts and (last := self._last_for_agent(state["messages"])) is not None:
                update["messages"] = [self._texts.attach(last, texts)]
            return update or None

        prompt = "\n\n".join(unsigned_words(message) for message in messages)
        outcome = await self._arun(UserPromptSubmit(self._thread_id, prompt), plugins, context)
        if outcome.blocks:
            await self._tell_owners(outcome, context)
            return await self._keep_from_agent(state, messages, outcome.decisive, context)
        if len(outcome.asked) < len(plugins):
            return await self._keep_from_agent(state, messages, None, context)
        *earlier, last = self._copies(messages)
        for message in (*earlier, last):
            mark_checked(message)
        update["messages"] = [*earlier, self._texts.attach(last, [*texts, *outcome.texts])]
        if outcome.decisive is None:
            return update
        reply = await self._reply(outcome.decisive, context)
        return {**update, "messages": [*update["messages"], reply], "jump_to": "end"}

    async def aafter_agent(self, state: Mapping[str, Any], runtime: Runtime[RuntimeCtx]) -> None:  # ty: ignore[incompatible-method-override]
        """Fail a run whose message no hook could check. Raising in ``abefore_agent`` would lose the reply and the
        marks, which are saved by now."""
        reply = hook_reply(state["messages"][-1]) if state["messages"] else None
        if reply is not None and reply["never_started"]:
            raise PromptHooksNeverStartedError

    async def _start_session(
        self, state: Mapping[str, Any], context: RuntimeCtx
    ) -> tuple[dict[str, Any], list[HookText]]:
        """Run the ``SessionStart`` hooks that are due: the state update that records them, and their text."""
        record = self._record(state)
        starting = self._not_started(self._with_hooks(SESSION_START), record)
        if self._last_for_agent(state["messages"]) is None or not (starting or record["cleared"]):
            return {}, []
        source = SessionSource.CLEAR if record["cleared"] else SessionSource.STARTUP
        outcome = await self._arun(SessionStart(self._thread_id, source), starting, context)
        event = state.get("_summarization_event")
        update = self._update(record, outcome, self._digest(event["summary_message"]) if event else "")
        plugins = self._workspace.plugins
        if not self._not_started([*plugins.placed, *plugins.unplaced], update[SESSION_HOOKS_KEY]):
            update[SESSION_HOOKS_KEY]["cleared"] = False
        return update, outcome.texts

    async def _keep_from_agent(
        self, state: Mapping[str, Any], messages: Sequence[HumanMessage], stop: PluginStop | None, context: RuntimeCtx
    ) -> dict[str, Any]:
        """End the run without its agent reading ``messages``, now or later: ``stop`` blocked them, or, when ``None``,
        no hook could check them. The session hooks whose text would go with them run again."""
        kept = self._copies(messages)
        reply = await self._reply(stop, context)
        for each in (*kept, reply):
            keep_from_agent(each)
        update = session_hooks_without(state, {message.id for message in messages if message.id})
        return {**update, "messages": [*kept, reply], "jump_to": "end"}

    @staticmethod
    def _copies(messages: Sequence[HumanMessage]) -> list[HumanMessage]:
        return [message.model_copy(update={"additional_kwargs": {**message.additional_kwargs}}) for message in messages]

    @staticmethod
    async def _reply(stop: PluginStop | None, context: RuntimeCtx) -> AIMessage:
        with translation.override(message_language(context)):
            text = ReplyText.never_started() if stop is None else ReplyText.of(stop)
        reply = await streamed_assistant_message(text, ensure_config())
        mark_reply(reply, plugin_id=stop.plugin.plugin_id if stop else None, never_started=stop is None)
        return reply

    @staticmethod
    async def _tell_owners(outcome: HookOutcome, context: RuntimeCtx) -> None:
        plugin_ids = sorted({stop.plugin.plugin_id for stop in outcome.blocks if stop.plugin.plugin_id is not None})
        if context.run_id is not None and plugin_ids:
            await message_blocked.asend_robust(
                sender=PluginHooksMiddleware, plugin_ids=plugin_ids, run_id=context.run_id
            )

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        update = None
        if not SharedHistoryMiddleware.is_summary_call():
            request, update = await self._after_compaction(request)
        response = await handler(request.override(messages=self._texts.render(request.messages)))
        if update is None:
            return response
        return ExtendedModelResponse(model_response=response, command=Command(update=update))

    async def _after_compaction(self, request: ModelRequest) -> tuple[ModelRequest, dict[str, Any] | None]:
        """``request`` with what the hooks say about the compaction it starts from, and the state update that keeps it;
        ``None`` when they have nothing to run for. A second attempt at the request runs no hook again."""
        first = request.messages[0] if request.messages else None
        if first is None or first.additional_kwargs.get("lc_source") != "summarization":
            return request, None
        digest, record = self._digest(first), self._record(request.state)
        compacted = [
            plugin
            for plugin in self._with_hooks(SESSION_START)
            if record["plugins"].get(str(plugin.plugin_id), digest) != digest
        ]
        if not compacted:
            return request, None
        held = {message.id: message for message in request.state["messages"] if message.id}
        message = self._last_for_agent([message for message in request.messages if message.id in held])
        if message is None:
            return request, None
        if digest not in self._compactions:
            context = cast("RuntimeCtx", request.runtime.context)
            self._compactions[digest] = await self._arun(
                SessionStart(self._thread_id, SessionSource.COMPACT), compacted, context
            )
        outcome = self._compactions[digest]
        update = self._update(record, outcome, digest)
        if outcome.texts:
            update["messages"] = [self._texts.attach(held[str(message.id)], outcome.texts)]
            told = self._texts.attach(message, outcome.texts)
            request = request.override(messages=[told if m is message else m for m in request.messages])
        return request, update

    def _with_hooks(self, event: str) -> list[RunPlugin]:
        """The plugins whose hooks for ``event`` can run."""
        if self._workspace.hooks is None or not settings.HOOKS_ENABLED:
            return []
        return [plugin for plugin in self._workspace.plugins.placed if self._has_hooks(plugin, event)]

    @classmethod
    def _not_started(cls, plugins: Sequence[RunPlugin], record: SessionHooks) -> list[RunPlugin]:
        return [
            plugin
            for plugin in plugins
            if cls._has_hooks(plugin, SESSION_START) and str(plugin.plugin_id) not in record["plugins"]
        ]

    @staticmethod
    def _has_hooks(plugin: RunPlugin, event: str) -> bool:
        return any(hook.event == event for hook in plugin.manifest.hooks)

    @property
    def _thread_id(self) -> str:
        return str(ensure_config().get("configurable", {}).get("thread_id") or "")

    async def _arun(self, event: HookEvent, plugins: Sequence[RunPlugin], context: RuntimeCtx) -> HookOutcome:
        if (runner := self._workspace.hooks) is None:
            return HookOutcome([], [])
        return await runner.arun(event, plugins, run_id=context.run_id)

    @staticmethod
    def _record(state: Mapping[str, Any]) -> SessionHooks:
        return state.get(SESSION_HOOKS_KEY) or SessionHooks(cleared=False, plugins={})

    @staticmethod
    def _update(record: SessionHooks, outcome: HookOutcome, digest: str) -> dict[str, Any]:
        asked = {str(plugin.plugin_id): digest for plugin in outcome.asked}
        return {SESSION_HOOKS_KEY: SessionHooks(cleared=record["cleared"], plugins=record["plugins"] | asked)}

    @staticmethod
    def _last_for_agent(messages: Sequence[AnyMessage]) -> AnyMessage | None:
        """The last message the agent reads rather than wrote."""
        return next((m for m in reversed(messages) if not isinstance(m, AIMessage) and not is_kept_from_agent(m)), None)

    @staticmethod
    def _unchecked(messages: Sequence[AnyMessage], brought: Collection[str]) -> list[HumanMessage]:
        """The messages of people that the run's hooks have to check: those no agent has answered, and those whose id is
        in ``brought``, since one sent again under its old id takes the old one's place. A reply DAIV wrote itself, such
        as a slash command's, answers only the message right before it."""
        read = [message for message in messages if not is_kept_from_agent(message)]
        answers = [
            index
            for index, message in enumerate(read)
            if isinstance(message, AIMessage) and not is_left_out_of_memory(message)
        ]
        answered = max(answers, default=-1)
        return [
            cast("HumanMessage", message)
            for index, (message, following) in enumerate(zip(read, [*read[1:], None], strict=True))
            if is_person_message(message)
            and not is_checked(message)
            and (message.id in brought or (index > answered and not isinstance(following, AIMessage)))
        ]

    @staticmethod
    def _digest(summary: AnyMessage) -> str:
        return hashlib.sha256(summary.text.encode(errors="replace")).hexdigest()
