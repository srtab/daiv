from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage

from automation.agent.deferred.call_tool import CALL_TOOL_NAME, called_tool
from automation.agent.deferred.coercion import decode_stringified_args
from automation.agent.deferred.conf import settings as deferred_settings
from automation.agent.deferred.definitions import LoadedTool
from automation.agent.deferred.dispatch import dispatch_view, make_call_tool, record_dispatch
from automation.agent.deferred.index import DeferredToolsIndex
from automation.agent.deferred.inline import inline_format, with_inline_definitions
from automation.agent.deferred.prompt import build_deferred_tools_block, deferred_tool_lines
from automation.agent.deferred.search_tool import TOOL_SEARCH_NAME, make_tool_search
from automation.agent.deferred.state import LOADED_TOOL_NAMES_KEY, DeferredToolsState
from automation.agent.sent_prompt import LinesFact
from automation.agent.usage_tracking import chat_model_name

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

    from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
    from langchain_core.messages import ToolCall
    from langchain_core.tools import BaseTool
    from langgraph.types import Command

    from automation.agent.context import RuntimeCtx
    from automation.agent.sent_prompt import Fact

logger = logging.getLogger("daiv.tools")


def _model_name(model: object) -> str:
    """Best-effort model-name string from a BaseChatModel instance.

    ChatAnthropic exposes it on ``.model``; ChatOpenAI/ChatOpenRouter on ``.model_name``. A non-str
    (e.g. a test MagicMock attribute) yields "" so the caller treats it as non-frozen instead of
    crashing on ``.startswith``. A real (non-None) model reaching that fallback is a
    misconfiguration or an upstream shape change that silently forfeits the cache benefit, so it is
    logged rather than swallowed.
    """
    if name := chat_model_name(model):
        return name
    if model is not None:
        logger.warning(
            "deferred-tools: model %s exposes no str name attribute; treating as non-frozen (cache not preserved)",
            type(model).__name__,
        )
    return ""


def _listed(model: object, prefixes: Iterable[str]) -> bool:
    """Whether the model's name starts with one of ``prefixes`` (``FROZEN_TOOLS_MODELS``, ``DISPATCH_TOOLS_MODELS``).

    Always false with ``EMBED_SCHEMAS_IN_RESULTS`` off: a frozen or dispatch model gets its schemas only from
    tool_search results, so with embedding disabled it would get neither bound tools nor embedded schemas and could
    call nothing. That config degrades to the array-append + summary (pre-change) behaviour for every model instead.
    """
    if not deferred_settings.EMBED_SCHEMAS_IN_RESULTS:
        return False
    prefixes = tuple(prefixes)
    return bool(prefixes) and _model_name(model).startswith(prefixes)


class DeferredToolsMiddleware(AgentMiddleware):
    """Defers every tool not in ``always_loaded`` behind a ``tool_search`` capability.

    On the first model call, the middleware snapshots the union of ``request.tools`` and
    ``extra_tools``, sends the always-loaded tools to the model, and indexes the rest for
    ``tool_search``. On allowlisted models (``FROZEN_TOOLS_MODELS``) the bound array stays frozen
    and loaded schemas arrive via ``tool_search`` results; on models that take mid-conversation
    definitions (``INLINE_TOOLS_MODELS``) it stays frozen too and its paired
    ``InlineToolDefinitionsMiddleware`` declares loaded tools in place; on ``DISPATCH_TOOLS_MODELS``
    it stays frozen with ``call_tool`` bound, which runs loaded tools; elsewhere, already-loaded
    deferred tools are appended to the array as before. Subsequent calls reuse the index.
    """

    state_schema = DeferredToolsState

    def __init__(
        self,
        *,
        always_loaded: Iterable[str],
        extra_tools: Iterable[BaseTool] = (),
        top_k_default: int = 5,
        top_k_max: int = 10,
    ) -> None:
        if not 0 < top_k_default <= top_k_max:
            raise ValueError(f"require 0 < top_k_default <= top_k_max, got {top_k_default=} {top_k_max=}")
        super().__init__()
        # tool_search itself is always loaded — without it the agent can't load deferred tools.
        self._always_loaded: set[str] = {*always_loaded, TOOL_SEARCH_NAME}
        self._extra_tools: list[BaseTool] = list(extra_tools)
        self._index: DeferredToolsIndex | None = None
        self._call_tool = make_call_tool(self._get_index, self._always_loaded)
        # Expose extra_tools to the agent factory so they are registered with the runtime ToolNode
        # at build time (langchain/agents/factory.py collects middleware.tools into available_tools).
        # awrap_model_call still filters them out of the model's view until they're loaded via
        # tool_search — registration here only makes them executable when the model calls them.
        self.tools = [
            make_tool_search(self._get_index, top_k_default=top_k_default, top_k_max=top_k_max),
            self._call_tool,
            *self._extra_tools,
        ]

    def _get_index(self) -> DeferredToolsIndex:
        if self._index is None:
            # Defensive: tool_search shouldn't be reachable before the first awrap_model_call,
            # since the model can't call it until the wrapped handler runs at least once.
            return DeferredToolsIndex([])
        return self._index

    def _build_index(self, request_tools: Iterable[BaseTool]) -> DeferredToolsIndex:
        seen: set[str] = set()
        deferred: list[BaseTool] = []
        for tool in (*request_tools, *self._extra_tools):
            if tool.name == CALL_TOOL_NAME and tool is not self._call_tool:
                logger.warning("deferred-tools: a tool named %s is shadowed by the dispatch proxy", CALL_TOOL_NAME)
            if tool.name in seen or tool.name in self._always_loaded or tool.name == CALL_TOOL_NAME:
                seen.add(tool.name)
                continue
            seen.add(tool.name)
            deferred.append(tool)
        return DeferredToolsIndex(deferred)

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        if self._index is None:
            self._index = self._build_index(request.tools)  # ty: ignore[invalid-argument-type]

        loaded_names: set[str] = request.state.get(LOADED_TOOL_NAMES_KEY) or set()
        if loaded_names:
            stale = sorted(loaded_names - set(self._index.names()))
            if stale:
                logger.warning("Dropping stale loaded_tool_names not present in deferred index: %s", stale)

        # Evaluated per call, so a mid-run fallback model is gated right.
        frozen, dispatch = self._strategy(request.model)

        suffix = build_deferred_tools_block(self._index, dispatch=dispatch)
        new_system_prompt = request.system_prompt or ""
        if suffix:
            new_system_prompt = f"{new_system_prompt}\n\n{suffix}" if new_system_prompt else suffix

        # Filter request.tools to always-loaded ones; the rest are deferred.
        allowed: list[BaseTool] = []
        seen_names: set[str] = set()
        for tool in request.tools:
            if tool.name in self._always_loaded and tool.name not in seen_names:  # ty: ignore[missing-union-attribute]
                allowed.append(tool)  # ty: ignore[invalid-argument-type]
                seen_names.add(tool.name)  # ty: ignore[missing-union-attribute]
        # Surface any always-loaded tools the request doesn't already carry (self.tools includes
        # tool_search itself and all extra_tools).
        for tool in self.tools:
            if tool.name in self._always_loaded and tool.name not in seen_names:
                allowed.append(tool)
                seen_names.add(tool.name)

        if dispatch:
            allowed.append(self._call_tool)
        if frozen or dispatch:
            new_tools = allowed
        else:
            # Iterate the index in its (insertion-ordered) registration order, not the `loaded_names`
            # set. Set iteration is not contractually stable across CPython versions, and any
            # reordering of the tools array invalidates Anthropic's cached prefix.
            loaded_tools = [entry.tool for entry in self._index.deferred_entries() if entry.name in loaded_names]
            new_tools = [*allowed, *loaded_tools]

        overrides: dict[str, Any] = {"tools": new_tools, "system_prompt": new_system_prompt}
        if dispatch:
            overrides["messages"] = dispatch_view(request.messages)
        response = await handler(request.override(**overrides))
        self._inject_corrective_messages(response, request, loaded_names, dispatch=dispatch)
        if messages := getattr(response, "result", None):
            response.result = [
                record_dispatch(message, self._index, self._always_loaded)
                if isinstance(message, AIMessage)
                else message
                for message in messages
            ]
        return response

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        lines = deferred_tool_lines(self._get_index())
        listed = LinesFact(key="deferred_tools", value=lines, statement="The list of deferred tools")
        return [listed, *(tool.fact for tool in self._loaded_tools(request))]

    @staticmethod
    def _strategy(model: object) -> tuple[bool, bool]:
        """``(frozen, dispatch)``: with neither, a loaded tool's live definition joins the tools array."""
        frozen = _listed(model, deferred_settings.FROZEN_TOOLS_MODELS) or inline_format(model) is not None
        return frozen, not frozen and _listed(model, deferred_settings.DISPATCH_TOOLS_MODELS)

    def _loaded_tools(self, request: ModelRequest) -> list[LoadedTool]:
        """The tools the model knows by the definition it loaded. None on a model that gets each loaded tool's live
        definition in its tools array."""
        if not any(self._strategy(request.model)):
            return []
        return LoadedTool.all_in(request.state.get("messages") or (), self._get_index())

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]
    ) -> ToolMessage | Command:
        """Decode stringified args on deferred-tool calls before they execute.

        Frozen-array models call deferred tools that aren't in the API ``tools`` array, so the provider
        can't type their arguments and may send them as strings, which strict MCP servers reject. Runs
        for every model; non-string values and calls to always-loaded tools pass through unchanged, and
        any decoding failure passes the original args through.
        """
        name = request.tool_call["name"]
        args = request.tool_call["args"]
        entry = self._get_index().get(name)
        decoded: dict[str, Any] = {}
        if entry is not None and entry.definition is not None:
            try:
                decoded = decode_stringified_args(args, entry.definition.function["parameters"])
            except Exception:
                logger.exception("deferred-tools: arg decoding failed for %s; args passed through as-is", name)
        if decoded:
            logger.debug("deferred-tools: decoded stringified args %s for %s", sorted(decoded), name)
            request = request.override(tool_call={**request.tool_call, "args": {**args, **decoded}})
        return await handler(request)

    def _inject_corrective_messages(
        self, response: ModelResponse, request: ModelRequest, loaded_names: set[str], *, dispatch: bool
    ) -> None:
        """Answer the calls that can't run, saying what to do instead.

        Otherwise the tool node gives a generic "unknown tool" error, which models often retry blindly, or the server
        gets arguments meant for an older version of its tool.
        """
        # A handler may return something without ``result``, which then gets no nudge.
        messages = getattr(response, "result", None)
        if not messages:
            return
        last = messages[-1]
        if not isinstance(last, AIMessage) or not getattr(last, "tool_calls", None):
            return

        changed = {tool.name for tool in self._loaded_tools(request) if tool.parameters_changed}
        retry = f"run it with {CALL_TOOL_NAME}" if dispatch else "retry"
        corrective = [
            message
            for call in last.tool_calls
            if (message := self._corrective_message(call, loaded_names, changed, retry)) is not None
        ]
        if corrective:
            response.result = [*messages, *corrective]

    def _corrective_message(
        self, call: ToolCall, loaded_names: set[str], changed: set[str], retry: str
    ) -> ToolMessage | None:
        """What answers ``call`` in place of the tool, or ``None`` if it can run."""
        index = self._get_index()
        name, _ = called_tool(call["name"], call["args"])
        load_first = f"Call {TOOL_SEARCH_NAME} with select=['{name}'] first, then {retry}."
        if name in changed:
            return ToolMessage(
                content=f"Tool '{name}' changed after you loaded it, so this call did not run. {load_first}",
                tool_call_id=call["id"],
                status="error",
            )
        if name in loaded_names - self._always_loaded and index.get(name) is None:
            return ToolMessage(
                content=f"Tool '{name}' is no longer available, so this call did not run.",
                tool_call_id=call["id"],
                status="error",
            )
        if index.get(call["name"]) is not None and call["name"] not in loaded_names:
            return ToolMessage(
                content=f"Tool '{name}' is deferred and not yet loaded. {load_first}", tool_call_id=call["id"]
            )
        return None


class InlineToolDefinitionsMiddleware(AgentMiddleware):
    """Declares the loaded deferred tools in place on models that take mid-conversation definitions.

    Pairs with the ``DeferredToolsMiddleware`` whose index it reads, which keeps those models' tools
    array frozen. It must sit inside every middleware that appends messages: see
    ``automation.agent.deferred.inline``.
    """

    def __init__(self, get_index: Callable[[], DeferredToolsIndex]) -> None:
        super().__init__()
        self._get_index = get_index

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        inline = inline_format(request.model)
        loaded: set[str] = request.state.get(LOADED_TOOL_NAMES_KEY) or set()
        if inline is not None and loaded:
            history = request.state.get("messages") or ()
            person = cast("RuntimeCtx", request.runtime.context).acting_user_id
            messages = with_inline_definitions(
                request.messages, self._get_index(), loaded, inline, history, person=person
            )
            request = request.override(messages=messages)
        return await handler(request)


def direct_mcp_tools(mcp_tools: list[BaseTool] | None) -> list[BaseTool]:
    """MCP tools to bind directly on an agent's model.

    The non-deferred half of the defer-or-bind decision, shared by the main agent and the
    general-purpose/custom subagents: when deferral is OFF the MCP tools are bound eagerly
    (returned here); when ON they ride on ``DeferredToolsMiddleware`` instead, so none are bound
    directly here (the middleware already registers them as executable tools; binding them directly
    too would be redundant — the ToolNode dedupes by name).
    """
    if not mcp_tools or deferred_settings.ENABLED:
        return []
    return list(mcp_tools)


def deferred_tools_middleware(
    always_loaded: Iterable[str], mcp_tools: list[BaseTool] | None
) -> list[DeferredToolsMiddleware]:
    """The deferred half: a ``DeferredToolsMiddleware`` hiding ``mcp_tools`` (and any other tool not
    in ``always_loaded``) behind ``tool_search``.

    Installed whenever deferral is enabled — both the main agent and the general-purpose/custom
    subagents keep only the file/bash/todo core eagerly bound, so they always have non-always-loaded
    tools (web search/fetch, git-platform, and any MCP tools) to defer. A loaded deferred tool stays
    loaded for the rest of the session; the agent discovers tool needs incrementally, so expect
    several ``tool_search`` calls per session — on allowlisted models each merely extends the cached
    prefix instead of rewriting it.
    """
    if not deferred_settings.ENABLED:
        return []
    return [
        DeferredToolsMiddleware(
            always_loaded=always_loaded,
            extra_tools=mcp_tools or [],
            top_k_default=deferred_settings.TOP_K_DEFAULT,
            top_k_max=deferred_settings.TOP_K_MAX,
        )
    ]


def inline_tool_definitions_middleware(
    deferred: Sequence[DeferredToolsMiddleware],
) -> list[InlineToolDefinitionsMiddleware]:
    """The ``InlineToolDefinitionsMiddleware`` for each ``DeferredToolsMiddleware`` in ``deferred``."""
    return [InlineToolDefinitionsMiddleware(m._get_index) for m in deferred]
