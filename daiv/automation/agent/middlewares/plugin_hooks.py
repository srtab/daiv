from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, TypedDict, cast

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import ExtendedModelResponse, PrivateStateAttr
from langchain_core.messages import AIMessage
from langchain_core.runnables.config import ensure_config
from langgraph.types import Command
from plugins.conf import settings
from plugins.hooks import SESSION_START

from automation.agent.hooks.events import SessionSource, SessionStart
from automation.agent.hooks.runner import HookOutcome
from automation.agent.hooks.texts import HOOK_TEXT_KWARG
from automation.agent.middlewares.summarization import SharedHistoryMiddleware

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain.agents.middleware.types import ModelCallResult
    from langchain_core.messages import AnyMessage
    from langgraph.runtime import Runtime
    from plugins.runs import RunPlugin

    from automation.agent.context import RuntimeCtx
    from automation.agent.hooks.texts import HookTexts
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
    """The state update that lets the hooks whose text goes with the messages ``message_ids`` run again, empty when
    none of it does."""
    texts = [
        text
        for message in state["messages"]
        if message.id in message_ids
        for text in message.additional_kwargs.get(HOOK_TEXT_KWARG, ())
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

    async def abefore_agent(self, state: Mapping[str, Any], runtime: Runtime[RuntimeCtx]) -> dict[str, Any] | None:  # ty: ignore[incompatible-method-override]
        record = self._record(state)
        starting = self._not_started(self._plugins, record)
        message = self._last_for_agent(state["messages"])
        if message is None or not (starting or record["cleared"]):
            return None
        source = SessionSource.CLEAR if record["cleared"] else SessionSource.STARTUP
        outcome = await self._arun(source, starting, runtime.context)
        event = state.get("_summarization_event")
        update = self._update(record, outcome, self._digest(event["summary_message"]) if event else "")
        plugins = self._workspace.plugins
        if not self._not_started([*plugins.placed, *plugins.unplaced], update[SESSION_HOOKS_KEY]):
            update[SESSION_HOOKS_KEY]["cleared"] = False
        if outcome.texts:
            update["messages"] = [self._texts.attach(message, outcome.texts)]
        return update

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
            plugin for plugin in self._plugins if record["plugins"].get(str(plugin.plugin_id), digest) != digest
        ]
        if not compacted:
            return request, None
        held = {message.id: message for message in request.state["messages"] if message.id}
        message = self._last_for_agent([message for message in request.messages if message.id in held])
        if message is None:
            return request, None
        if digest not in self._compactions:
            context = cast("RuntimeCtx", request.runtime.context)
            self._compactions[digest] = await self._arun(SessionSource.COMPACT, compacted, context)
        outcome = self._compactions[digest]
        update = self._update(record, outcome, digest)
        if outcome.texts:
            update["messages"] = [self._texts.attach(held[str(message.id)], outcome.texts)]
            told = self._texts.attach(message, outcome.texts)
            request = request.override(messages=[told if m is message else m for m in request.messages])
        return request, update

    @property
    def _plugins(self) -> list[RunPlugin]:
        """The plugins whose ``SessionStart`` hooks can run."""
        if self._workspace.hooks is None or not settings.HOOKS_ENABLED:
            return []
        return [plugin for plugin in self._workspace.plugins.placed if self._has_session_hooks(plugin)]

    @classmethod
    def _not_started(cls, plugins: Sequence[RunPlugin], record: SessionHooks) -> list[RunPlugin]:
        return [
            plugin
            for plugin in plugins
            if cls._has_session_hooks(plugin) and str(plugin.plugin_id) not in record["plugins"]
        ]

    @staticmethod
    def _has_session_hooks(plugin: RunPlugin) -> bool:
        return any(hook.event == SESSION_START for hook in plugin.manifest.hooks)

    async def _arun(self, source: SessionSource, plugins: Sequence[RunPlugin], context: RuntimeCtx) -> HookOutcome:
        thread_id = str(ensure_config().get("configurable", {}).get("thread_id") or "")
        if (runner := self._workspace.hooks) is None:
            return HookOutcome([], [])
        return await runner.arun(SessionStart(source, thread_id), plugins, run_id=context.run_id)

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
        return next((message for message in reversed(messages) if not isinstance(message, AIMessage)), None)

    @staticmethod
    def _digest(summary: AnyMessage) -> str:
        return hashlib.sha256(summary.text.encode(errors="replace")).hexdigest()
