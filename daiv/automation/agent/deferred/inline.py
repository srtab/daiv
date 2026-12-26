"""Native mid-conversation tool definitions for loaded deferred tools.

On a model whose API takes a tool definition mid-conversation (``INLINE_TOOLS_MODELS``), each loaded deferred tool is
declared in a ``SystemMessage`` right after the batch of tool results holding the ``tool_search`` result that loaded
it: an Anthropic ``tool_addition`` block or an OpenAI Responses ``additional_tools`` item. The tools array keeps its
frozen shape and every earlier message keeps its bytes, so a load costs no cache miss, and the model calls a declared
tool with provider-typed arguments instead of reading the schema out of the result text.

The declarations live only in the request: every call rebuilds them from the definitions each ``tool_search`` result
keeps (``automation.agent.deferred.definitions``), so each lands at the same position with the same bytes, whatever
became of the live tool. Loading a tool again declares it again only if its definition changed. A tool whose result
compaction hid is declared after the first human turn instead, a one-off shift that the compaction already paid for. A
result that predates stored definitions falls back to the live tool, and so does one that loaded a tool from the MCP
server of a person other than the run's. A tool that can't be declared (no JSON schema, or a top-level
``oneOf``/``anyOf``/``allOf``, which Anthropic rejects) stays reachable the frozen way, through the schema in its
``tool_search`` result, and so does one whose latest definition can't be: its earlier ones are left out too.

Anthropic accepts a mid-conversation system turn only before an assistant turn or at the end, and langchain-anthropic
raises on one followed by a user turn. The declarations therefore have to be inserted after every reminder or nudge a
middleware appends: ``InlineToolDefinitionsMiddleware`` runs after every DAIV middleware that appends messages, and the
deepagents tail inside it (skills, prompt caching, memory, and ``ToolImageNoticeMiddleware`` in deepagents'
unsupported-content slot) appends none.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

from langchain_anthropic import ChatAnthropic, convert_to_anthropic_tool
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI

from automation.agent.chat_models import ChatOpenRouter
from automation.agent.claude_model import ChatClaude
from automation.agent.deferred.conf import settings as deferred_settings
from automation.agent.deferred.definitions import LoadResult

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from langchain_core.messages import AnyMessage

    from automation.agent.deferred.definitions import ToolDefinition
    from automation.agent.deferred.index import DeferredToolsIndex

_ANTHROPIC_ROOT_COMBINATORS = ("oneOf", "anyOf", "allOf")


def _anthropic_block(definition: ToolDefinition) -> dict[str, Any] | None:
    tool: dict[str, Any] = {**convert_to_anthropic_tool({"type": "function", "function": definition.function})}
    if any(key in tool["input_schema"] for key in _ANTHROPIC_ROOT_COMBINATORS):
        return None
    return {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": tool}}


def _openai_block(definition: ToolDefinition) -> dict[str, Any] | None:
    return {"type": "additional_tools", "role": "developer", "tools": [{"type": "function", **definition.function}]}


@dataclass(frozen=True)
class InlineFormat:
    """How a provider takes a tool definition mid-conversation."""

    block: Callable[[ToolDefinition], dict[str, Any] | None]
    """The content block that declares a tool, or ``None`` for one the provider would reject."""
    redefines: bool
    """Whether a later declaration may replace an earlier one of the same name. Without it only the latest is sent,
    which changes the history once, when the agent loads the changed tool again."""


ANTHROPIC_FORMAT = InlineFormat(block=_anthropic_block, redefines=True)
# OpenAI doesn't document what a second ``additional_tools`` item with the same name does.
OPENAI_FORMAT = InlineFormat(block=_openai_block, redefines=False)


def _supports_mid_conversation_system_messages(model: object) -> bool:
    """Whether ``model`` accepts a non-leading system message mid-conversation.

    langchain-anthropic 1.7.6 removed the string-based helper from ``chat_models`` and moved the
    gate onto the model's profile (``mid_conversation_system_messages``, default ``False``). Read
    the profile so the inline-tool optimization follows the provider's own gating instead of a
    hard-coded model-prefix list.
    """
    return bool((getattr(model, "profile", {}) or {}).get("mid_conversation_system_messages"))


def inline_format(model: object) -> InlineFormat | None:
    """How ``model`` takes a tool definition mid-conversation, or ``None`` when it doesn't.

    Also ``None`` when ``EMBED_SCHEMAS_IN_RESULTS`` is off: that valve sends every model back to the array append.
    """
    if not deferred_settings.EMBED_SCHEMAS_IN_RESULTS:
        return None
    prefixes = tuple(deferred_settings.INLINE_TOOLS_MODELS)
    if (
        isinstance(model, ChatAnthropic)
        and type(model) in (ChatAnthropic, ChatClaude)
        and model.model.startswith(prefixes)
        and _supports_mid_conversation_system_messages(model)
    ):
        return ANTHROPIC_FORMAT
    if (
        isinstance(model, ChatOpenAI)
        and not isinstance(model, ChatOpenRouter)
        and model.model_name.startswith(prefixes)
        and _routes_to_responses_api(model)
    ):
        return OPENAI_FORMAT
    return None


def _routes_to_responses_api(model: ChatOpenAI) -> bool:
    # langchain-openai's own routing, for a request with function tools bound (``tool_search`` at least): GPT 6
    # goes over the Responses API then even with ``use_responses_api`` unset.
    return model._use_responses_api({**model._default_params, "tools": [{"type": "function"}]})


def _insertion_point(messages: Sequence[AnyMessage], anchor: int) -> int:
    """The position after the anchor's batch of user-side messages, which is where a system turn may go.

    An empty reply is skipped too: Anthropic drops it, which would leave no assistant turn after the declaration.
    """
    position = anchor + 1
    while position < len(messages) and (
        isinstance(message := messages[position], ToolMessage | HumanMessage)
        or (isinstance(message, AIMessage) and not message.content and not message.tool_calls)
    ):
        position += 1
    return position


class _Declaration(NamedTuple):
    position: int
    name: str
    definition: ToolDefinition


def _declarations(
    messages: Sequence[AnyMessage],
    history: Sequence[AnyMessage],
    index: DeferredToolsIndex,
    loaded: Iterable[str],
    person: int | None,
) -> list[_Declaration]:
    """Where ``messages`` declares each tool: after each result that loaded it with a definition not yet in force."""
    shown, every = ([result.shown_to(person) for result in LoadResult.all_in(part)] for part in (messages, history))
    # Compaction hides the start of the history, so the results it hid come before the shown ones.
    hidden = every[: max(len(every) - len(shown), 0)]
    known = {name for result in (*shown, *every) for name in result.definitions}
    opening: dict[str, ToolDefinition | None] = {name: None for name in loaded if name not in known}
    for result in hidden:
        opening |= result.definitions
    first_human = next((i for i, message in enumerate(messages) if isinstance(message, HumanMessage)), None)
    results = shown if first_human is None else [LoadResult(first_human, opening), *shown]

    in_force: dict[str, str] = {}
    declarations = []
    for anchor, definitions, _ in results:
        for name, stored in definitions.items():
            definition = stored or (entry.definition if (entry := index.get(name)) is not None else None)
            if definition is None or in_force.get(name) == definition.canonical:
                continue
            in_force[name] = definition.canonical
            declarations.append(_Declaration(_insertion_point(messages, anchor), name, definition))
    return declarations


def with_inline_definitions(
    messages: Sequence[AnyMessage],
    index: DeferredToolsIndex,
    loaded: Iterable[str],
    inline: InlineFormat,
    history: Sequence[AnyMessage] = (),
    *,
    person: int | None = None,
) -> list[AnyMessage]:
    """``messages`` with each loaded tool ``inline`` can declare, in one ``SystemMessage`` per insertion point.

    ``history`` is the whole conversation, with the ``tool_search`` results compaction hid from ``messages``. ``person``
    is whom the run acts for: a tool from another person's own MCP server is not declared.
    """
    declarations = _declarations(messages, history, index, loaded, person)
    latest = {declaration.name: declaration for declaration in declarations}
    if not inline.redefines:
        declarations = list(latest.values())
    undeclarable = {name for name, declaration in latest.items() if inline.block(declaration.definition) is None}
    blocks_at: dict[int, list[str | dict]] = {}
    for position, name, definition in sorted(declarations, key=lambda d: (d.position, d.name)):
        if name not in undeclarable and (block := inline.block(definition)) is not None:
            blocks_at.setdefault(position, []).append(block)

    result = list(messages)
    for position in sorted(blocks_at, reverse=True):
        result.insert(position, SystemMessage(content=blocks_at[position]))
    return result
