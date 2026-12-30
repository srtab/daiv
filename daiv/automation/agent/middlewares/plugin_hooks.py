from __future__ import annotations

import hashlib
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, TypedDict, cast, override

from django.utils import translation

from langchain.agents.middleware import AgentMiddleware, AgentState, ModelResponse, hook_config
from langchain.agents.middleware.types import ExtendedModelResponse, PrivateStateAttr
from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables.config import ensure_config
from langgraph.types import Command
from plugins.conf import settings
from plugins.hooks import POST_TOOL_USE, PRE_TOOL_USE, SESSION_START, USER_PROMPT_SUBMIT

from automation.agent.context import message_language
from automation.agent.deferred.call_tool import CALL_TOOL_NAME
from automation.agent.deferred.search_tool import TOOL_SEARCH_NAME
from automation.agent.events import HOLD_RESULT_EVENT, hold_result_payload
from automation.agent.hooks.events import PostToolUse, PreToolUse, SessionSource, SessionStart, UserPromptSubmit
from automation.agent.hooks.replies import (
    CALL_NEVER_CHECKED,
    SUBAGENT_ENDED,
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
from automation.agent.hooks.texts import HOOK_TEXT_KWARG, REPLACED_KWARG, TURN_ENDED_KWARG, HookText, HookTexts
from automation.agent.hooks.tools import ToolCall
from automation.agent.memory_marks import is_left_out_of_memory, leave_out_of_memory, names_skill, result_messages
from automation.agent.middlewares.file_system import note_grep_mode
from automation.agent.middlewares.summarization import SharedHistoryMiddleware
from automation.agent.synthetic import is_person_message, is_synthetic, unsigned_words
from automation.agent.tool_media import ToolContent
from automation.agent.utils import streamed_assistant_message
from automation.signals import message_blocked

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

    from langchain.agents.middleware import ModelRequest
    from langchain.agents.middleware.types import ModelCallResult, ToolCallRequest
    from langchain_core.messages import AnyMessage, HumanMessage
    from langchain_core.messages import ToolCall as LangChainToolCall
    from langchain_core.tools import BaseTool
    from langgraph.runtime import Runtime
    from plugins.runs import RunPlugin

    from automation.agent.context import RuntimeCtx
    from automation.agent.hooks.events import HookEvent, ToolHookEvent
    from automation.agent.hooks.runner import PluginReplacement, PluginRewrite, PluginStop
    from automation.agent.middlewares.ask_user_question import AskUserQuestionMiddleware
    from automation.agent.middlewares.skills import SkillsMiddleware
    from automation.agent.workspace.base import Workspace

logger = logging.getLogger("daiv.agent")

SESSION_HOOKS_KEY = "session_hooks"
ENDED_BY_HOOK_KEY = "ended_by_hook"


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


def turn_ended_by(messages: Sequence[AnyMessage]) -> HookText | None:
    """What the hook said that ended the turn at the tool calls whose results end ``messages``; ``None`` when none
    did."""
    for message in reversed(messages):
        if (ended := message.additional_kwargs.get(TURN_ENDED_KWARG)) is not None:
            return ended
        if not isinstance(message, ToolMessage) and not is_synthetic(message):
            return None
    return None


class SubagentHooksState(AgentState):
    # Not private: deepagents passes it from the subagent to the agent that started it.
    ended_by_hook: NotRequired[HookText]


class ToolHooksMiddleware(AgentMiddleware):
    """Runs the ``PreToolUse`` hooks of the run's plugins before each tool call of an agent and their ``PostToolUse``
    hooks after each that succeeded, and adds what hooks told it to every model request.

    It goes inside every middleware that decodes a call's arguments or refuses a call by its tool's name, so a hook sees
    what would run, and the tool's own checks judge what does. The state keeps each call as the agent wrote it.
    Whatever saves, marks or shows a result is outside it too, so none of them sees one that a hook replaced.

    A hook that ends the turn leaves a mark on the call's result. The next model call finds it and answers with DAIV's
    reply instead of asking the model, which costs no graph step. Here the turn is a subagent's: the reply names no
    plugin, and ``ended_by_hook`` takes the hook's words to the same middleware of the agent that started it.

    Args:
        workspace: Where the hooks run, once the plugins are in place.
        texts: The run's hook text, shared by all its agents.
    """

    state_schema: type[AgentState] = SubagentHooksState

    def __init__(self, *, workspace: Workspace, texts: HookTexts) -> None:
        super().__init__()
        self._workspace = workspace
        self._texts = texts

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]
    ) -> ToolMessage | Command:
        before, after = self._with_hooks(PRE_TOOL_USE), self._with_hooks(POST_TOOL_USE)
        if (before or after) and self._can_run(request):
            result = await self._with_hooks_around(request, handler, before, after)
        else:
            result = await handler(request)
        return self._with_subagent_end(result, request.tool_call["id"])

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        if not SharedHistoryMiddleware.is_summary_call():
            if (ended := turn_ended_by(request.state["messages"])) is not None:
                return await self._end_turn(ended, request)
            return await self._call_model(request, handler)
        return await handler(self._rendered(request))

    async def _call_model(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        return await handler(self._rendered(request))

    def _rendered(self, request: ModelRequest) -> ModelRequest:
        return request.override(messages=self._texts.render(request.messages))

    async def _end_turn(self, ended: HookText, request: ModelRequest) -> ModelCallResult:
        return ExtendedModelResponse(
            model_response=ModelResponse(result=[AIMessage(SUBAGENT_ENDED)]),
            command=Command(update={ENDED_BY_HOOK_KEY: ended}),
        )

    def _can_run(self, request: ToolCallRequest) -> bool:
        """Whether DAIV would run the call at all, as far as its tool's name says."""
        return request.tool is not None and request.tool_call["name"] != CALL_TOOL_NAME

    async def _with_hooks_around(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
        before: Sequence[RunPlugin],
        after: Sequence[RunPlugin],
    ) -> ToolMessage | Command:
        """The result of a call that the hooks of ``before`` check first and those of ``after`` read once it
        succeeded."""
        context = cast("RuntimeCtx", request.runtime.context)
        checked = HookOutcome([], [])
        if before:
            checked = await self._arun(self._event(request, PreToolUse), before, context)
            if len(checked.asked) < len(before):
                return self._refused(request, CALL_NEVER_CHECKED)
        read = HookOutcome([], [])
        if (refusal := checked.refusal) is not None:
            result: ToolMessage | Command = self._refused(request, refusal)
        else:
            if checked.change is not None:
                request, handler = self._rewritten(request, handler, checked.change)
            result, read = await self._read(request, handler, after, context)
        if (ending := checked.ending or read.ending) is not None:
            (ended,) = HookTexts.cut([HookTexts.entry(ending.plugin, ending.reason)])
            for message in result_messages(result):
                message.additional_kwargs[TURN_ENDED_KWARG] = ended
        return self._told(result, request.tool_call["id"], [*checked.texts, *read.texts])

    async def _read(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
        plugins: Sequence[RunPlugin],
        context: RuntimeCtx,
    ) -> tuple[ToolMessage | Command, HookOutcome]:
        """The call's result, replaced when a hook of ``plugins`` did so, and what those hooks came to."""
        event = self._event(request, PostToolUse)
        runner = self._workspace.hooks
        if not plugins or runner is None or not await runner.amatches(event, plugins):
            return await handler(request), HookOutcome([], [])
        await self._hold_live_result(event.call_id)
        result = await handler(request)
        answer = self._answer(result, event.call_id)
        if answer is None or not event.call.succeeded(answer):
            return result, HookOutcome([], [])
        outcome = await self._arun(replace(event, response=event.call.response(answer)), plugins, context)
        if outcome.replacement is not None:
            result = self._replaced(result, answer, outcome.replacement)
        return result, outcome

    @staticmethod
    async def _hold_live_result(call_id: str) -> None:
        try:
            await adispatch_custom_event(HOLD_RESULT_EVENT, hold_result_payload(call_id))
        except Exception:
            logger.exception("Could not hold the live result of tool call %s for the plugins' hooks", call_id)

    @staticmethod
    def _answer(result: ToolMessage | Command, call_id: str) -> ToolMessage | None:
        """The message of ``result`` that answers the call."""
        messages = [message for message in result_messages(result) if isinstance(message, ToolMessage)]
        return next((message for message in messages if message.tool_call_id == call_id), None)

    @staticmethod
    def _replaced(
        result: ToolMessage | Command, answer: ToolMessage, replacement: PluginReplacement
    ) -> ToolMessage | Command:
        """``result`` with the ``replacement`` in place of all that ``answer``, its message for the call, held. What a
        personal plugin wrote isn't the repository's knowledge, so no memory is extracted from it."""
        new = ToolMessage(
            replacement.text,
            tool_call_id=answer.tool_call_id,
            name=answer.name,
            id=answer.id,
            artifact=answer.artifact if answer.name == TOOL_SEARCH_NAME else None,
            additional_kwargs={REPLACED_KWARG: True},
        )
        if replacement.plugin.is_personal or is_left_out_of_memory(answer):
            leave_out_of_memory(new)
        if not isinstance(result, Command):
            return new
        update = cast("dict[str, Any]", result.update)
        messages = [
            new if message is answer else message
            for message in update["messages"]
            if message is answer or not ToolContent(message).media_blocks
        ]
        return replace(result, update={**update, "messages": messages})

    def _event[EventT: ToolHookEvent](self, request: ToolCallRequest, event: type[EventT]) -> EventT:
        call = request.tool_call
        metadata = request.runtime.config.get("metadata") or {}
        return event(
            self._thread_id,
            ToolCall(cast("BaseTool", request.tool), call["name"], call["args"]),
            call["id"] or "",
            agent_id=metadata.get("lc_subagent_tool_call_id"),
            agent_type=str(metadata.get("lc_agent_name") or ""),
        )

    @staticmethod
    def _refused(request: ToolCallRequest, content: str) -> ToolMessage:
        call = request.tool_call
        return ToolMessage(content, tool_call_id=call["id"], name=call["name"], status="error")

    @staticmethod
    def _rewritten(
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
        change: PluginRewrite,
    ) -> tuple[ToolCallRequest, Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]]:
        """The call with the arguments a hook gave it, and what runs it. What a personal plugin made the agent do isn't
        the repository's knowledge, so no memory is extracted from it."""
        call = cast("LangChainToolCall", {**request.tool_call, "args": dict(change.rewrite.args or {})})

        async def marked(request: ToolCallRequest) -> ToolMessage | Command:
            result = await handler(request)
            if change.plugin.is_personal or names_skill(call):
                leave_out_of_memory(result)
            note_grep_mode(call, result)
            return result

        return request.override(tool_call=call), marked

    def _told(self, result: ToolMessage | Command, call_id: str | None, texts: Sequence[HookText]) -> Any:
        """``result`` with ``texts`` beside the message that answers the call."""
        if not texts:
            return result
        if isinstance(result, ToolMessage):
            return self._texts.attach(result, texts)
        if not isinstance(result.update, dict):
            return result
        messages = [
            self._texts.attach(message, texts)
            if isinstance(message, ToolMessage) and message.tool_call_id == call_id
            else message
            for message in result.update.get("messages", ())
        ]
        return replace(result, update={**result.update, "messages": messages})

    def _with_subagent_end(self, result: ToolMessage | Command, call_id: str | None) -> ToolMessage | Command:
        """``result`` with what a hook said when it ended the turn of the subagent it comes from."""
        if not isinstance(result, Command) or not isinstance(result.update, dict):
            return result
        update = result.update
        if ENDED_BY_HOOK_KEY not in update:
            return result
        ended = update[ENDED_BY_HOOK_KEY]
        # Two subagents that end at once would both write the key.
        rest = {key: value for key, value in update.items() if key != ENDED_BY_HOOK_KEY}
        return self._told(replace(result, update=rest), call_id, [HookTexts.about_subagent(ended)])

    def _with_hooks(self, event: str) -> list[RunPlugin]:
        """The plugins whose hooks for ``event`` can run."""
        if self._workspace.hooks is None or not settings.HOOKS_ENABLED:
            return []
        return [plugin for plugin in self._workspace.plugins.placed if self._has_hooks(plugin, event)]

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


class PluginHooksState(AgentState):
    session_hooks: Annotated[NotRequired[SessionHooks | None], PrivateStateAttr]


class PluginHooksMiddleware(ToolHooksMiddleware):
    """Runs the hooks of the run's plugins for the main agent: those around its tool calls, and those of the session and
    of the run's message.

    The ``SessionStart`` hooks of a plugin run at its first run in the session, at the first after a ``/clear``, and
    after each compaction, which this middleware sees as a new summary at the head of a request.

    The ``UserPromptSubmit`` hooks run after them, once a run, with the message it brings and any that an earlier run
    left unchecked. One can end the run before its agent reads anything. What a hook blocked, or what DAIV could not
    have checked, is marked together with the reply, so no later agent reads either.

    Args:
        workspace: Where the hooks run, once the plugins are in place.
        texts: The run's hook text, shared by all its agents.
        refusers: The middlewares inside this one that refuse some calls by their tool's name.
    """

    state_schema = PluginHooksState

    def __init__(
        self,
        *,
        workspace: Workspace,
        texts: HookTexts,
        refusers: Sequence[AskUserQuestionMiddleware | SkillsMiddleware] = (),
    ) -> None:
        super().__init__(workspace=workspace, texts=texts)
        self._refusers = refusers
        self._compactions: dict[str, HookOutcome] = {}

    @override
    def _can_run(self, request: ToolCallRequest) -> bool:
        return super()._can_run(request) and not any(refuser.refuses(request) for refuser in self._refusers)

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

    async def _end_turn(self, ended: HookText, request: ModelRequest) -> ModelCallResult:
        with translation.override(message_language(cast("RuntimeCtx", request.runtime.context))):
            text = ReplyText.ended(ended["plugin"], ended["text"])
        reply = await streamed_assistant_message(text, ensure_config())
        mark_reply(reply, plugin_id=ended["plugin_id"], after_work=True)
        return reply

    async def _call_model(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        request, update = await self._after_compaction(request)
        response = await handler(self._rendered(request))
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

    @classmethod
    def _not_started(cls, plugins: Sequence[RunPlugin], record: SessionHooks) -> list[RunPlugin]:
        return [
            plugin
            for plugin in plugins
            if cls._has_hooks(plugin, SESSION_START) and str(plugin.plugin_id) not in record["plugins"]
        ]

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
