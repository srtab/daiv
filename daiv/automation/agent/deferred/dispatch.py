"""Running loaded deferred tools through a bound ``call_tool`` proxy.

Some models never call a tool that is missing from the API ``tools`` array, even with its schema in a ``tool_search``
result: GLM-5.2 re-calls ``tool_search`` instead, so it can't go on ``FROZEN_TOOLS_MODELS``, and appending each loaded
tool to its array re-sends that schema on every later turn. On a ``DISPATCH_TOOLS_MODELS`` model the array stays
frozen with ``call_tool(name, arguments)`` bound next to ``tool_search``, and the model runs a loaded tool through it.

``record_dispatch`` rewrites each valid ``call_tool`` call in the model's reply into a call to the real tool, under the
same id, and records those ids in the message's ``response_metadata``. State, the tool node, approval rules and the
transcript all see the real tool. ``dispatch_view`` turns the recorded calls and their results back
into ``call_tool`` calls on every request, always the same way, so the model reads its own calls back and its cached
prefix holds.

``dispatch_view`` also words ``tool_search`` results for ``call_tool``, so a run that switches model (a fallback, a
skill's model) shows each model the wording for its own strategy. A ``call_tool`` call that can't run (unknown or
always-loaded name, arguments that aren't an object, a missing required argument) stays a ``call_tool`` call, and the
``call_tool`` tool returns the problem as a tool error the model can act on. Any model's ``call_tool`` calls are
dispatched, not only a dispatch model's. Ported from ``loading="dispatch"`` of langchain's ``ToolSearchMiddleware``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langchain_core.tools import StructuredTool, ToolException

from automation.agent.deferred.call_tool import CALL_TOOL_NAME, called_tool, tool_name
from automation.agent.deferred.definitions import LOADED_TOOLS_ARTIFACT_KEY
from automation.agent.deferred.search_tool import DIRECT_CALL_HINT

if TYPE_CHECKING:
    from collections.abc import Callable, Container, Sequence

    from langchain_core.messages import AnyMessage
    from langchain_core.tools import BaseTool

    from automation.agent.deferred.index import DeferredToolsIndex

DISPATCH_METADATA_KEY = "deferred_tools_dispatch"
DISPATCH_CALL_HINT = f"run them with {CALL_TOOL_NAME}(name, arguments)"

CALL_TOOL_DESCRIPTION = """\
Run a deferred tool that `tool_search` loaded. Pass the tool's exact name and its arguments as a JSON object that \
matches the schema `tool_search` returned.

Example: name: "gitlab", arguments: {"project_id": "group/repo", "iid": 12}"""


_NOT_DISPATCHED = (
    "The call could not be dispatched. Pass the exact name of a tool that tool_search loaded, and its arguments as "
    "a JSON object."
)


_CALL_TOOL_PARAMETERS = {
    "properties": {
        "name": {"type": "string"},
        "arguments": {"anyOf": [{"additionalProperties": True, "type": "object"}, {"type": "null"}], "default": None},
    },
    "required": ["name"],
    "type": "object",
}


def make_call_tool(get_index: Callable[[], DeferredToolsIndex], always_loaded: Container[str]) -> BaseTool:
    """The ``call_tool`` proxy. It only runs for a call ``record_dispatch`` left alone, so it reports why.

    Its schema is plain JSON, which langchain doesn't validate against, so a call of any shape reaches the body and
    gets the specific reason rather than a schema error.
    """

    def call_tool(**args: Any) -> str:
        name, arguments = called_tool(CALL_TOOL_NAME, args)
        problem = dispatch_problem(
            None if name == CALL_TOOL_NAME else name, {} if arguments is None else arguments, get_index(), always_loaded
        )
        raise ToolException(problem or _NOT_DISPATCHED)

    return StructuredTool.from_function(
        func=call_tool,
        name=CALL_TOOL_NAME,
        description=CALL_TOOL_DESCRIPTION,
        args_schema=_CALL_TOOL_PARAMETERS,
        handle_tool_error=True,
    )


def dispatch_problem(
    name: object, arguments: object, index: DeferredToolsIndex, always_loaded: Container[str]
) -> str | None:
    """Why ``call_tool(name, arguments)`` can't run, or ``None`` if it can.

    Any deferred tool runs, loaded or not: a schema the model doesn't have is caught by the required-argument check,
    whose error carries the schema.
    """
    if (name := tool_name(name)) is None:
        return "Pass the exact `name` of a tool that tool_search loaded."
    if name in always_loaded:
        return f"{name} is already in your tool list: call it directly, not through {CALL_TOOL_NAME}."
    entry = index.get(name)
    if entry is None:
        return f"No deferred tool named {name!r}. Use tool_search to find tools."
    if not isinstance(arguments, dict):
        return "`arguments` must be a JSON object of the tool's arguments."
    if entry.openai_schema is None:
        return None
    parameters = entry.openai_schema["function"].get("parameters") or {}
    if missing := [key for key in parameters.get("required", ()) if key not in arguments]:
        return (
            f"Missing required argument(s) for {name}: {', '.join(missing)}. "
            f"Its parameters: {json.dumps(parameters, separators=(',', ':'))}"
        )
    unknown = [key for key in arguments if key not in parameters.get("properties", {})]
    if unknown and parameters.get("additionalProperties") is False:
        return f"Unknown argument(s) for {name}: {', '.join(unknown)}."
    return None


def record_dispatch(message: AIMessage, index: DeferredToolsIndex, always_loaded: Container[str]) -> AIMessage:
    """``message`` with each valid ``call_tool`` call turned into a call to the real tool, their ids recorded."""
    dispatched: list[str] = []

    def direct(call: ToolCall) -> ToolCall:
        name, arguments = called_tool(call["name"], call["args"])
        if name == call["name"] or not call["id"] or dispatch_problem(name, arguments, index, always_loaded):
            return call
        dispatched.append(call["id"])
        return ToolCall(name=name, args=cast("dict[str, Any]", arguments), id=call["id"], type="tool_call")

    message = _with_calls(message, direct)
    if not dispatched:
        return message
    return message.model_copy(
        update={"response_metadata": {**message.response_metadata, DISPATCH_METADATA_KEY: dispatched}}
    )


def dispatch_view(messages: Sequence[AnyMessage]) -> list[AnyMessage]:
    """``messages`` as a dispatch model sees them: recorded dispatches as the ``call_tool`` calls it made, and
    ``tool_search`` results worded for ``call_tool``."""
    dispatched: set[str] = set()

    def as_call_tool(call: ToolCall) -> ToolCall:
        if call["id"] not in dispatched:
            return call
        args = {"name": call["name"], "arguments": call["args"]}
        return ToolCall(name=CALL_TOOL_NAME, args=args, id=call["id"], type="tool_call")

    view: list[AnyMessage] = []
    for message in messages:
        if isinstance(message, AIMessage) and (ids := message.response_metadata.get(DISPATCH_METADATA_KEY)):
            dispatched.update(ids)
            view.append(_with_calls(message, as_call_tool))
        elif isinstance(message, ToolMessage) and message.tool_call_id in dispatched:
            view.append(message.model_copy(update={"name": CALL_TOOL_NAME}))
        elif _is_loaded_tools_result(message):
            content = cast("str", message.content).replace(DIRECT_CALL_HINT, DISPATCH_CALL_HINT, 1)
            view.append(message.model_copy(update={"content": content}))
        else:
            view.append(message)
    return view


def _is_loaded_tools_result(message: AnyMessage) -> bool:
    return (
        isinstance(message, ToolMessage)
        and isinstance(message.content, str)
        and isinstance(message.artifact, dict)
        and LOADED_TOOLS_ARTIFACT_KEY in message.artifact
    )


def _with_calls(message: AIMessage, change: Callable[[ToolCall], ToolCall]) -> AIMessage:
    """``message`` with ``change`` applied to its tool calls, their content blocks and raw OpenAI tool calls."""
    calls = [change(call) for call in message.tool_calls]
    changed = {new["id"]: new for new, old in zip(calls, message.tool_calls, strict=True) if new is not old}
    if not changed:
        return message
    update: dict[str, Any] = {"tool_calls": calls}
    if isinstance(message.content, list):
        update["content"] = [_with_call_block(block, changed) for block in message.content]
    if raw_calls := message.additional_kwargs.get("tool_calls"):
        update["additional_kwargs"] = {
            **message.additional_kwargs,
            "tool_calls": [_with_raw_call(raw, changed) for raw in raw_calls],
        }
    return message.model_copy(update=update)


def _with_call_block(block: Any, changed: dict[str | None, ToolCall]) -> Any:
    if not isinstance(block, dict) or "name" not in block:
        return block
    call = changed.get(block.get("call_id")) or changed.get(block.get("id"))
    if call is None:
        return block
    updated = {**block, "name": call["name"]}
    for key in ("input", "args"):
        if key in block:
            updated[key] = call["args"]
    if "arguments" in block:
        updated["arguments"] = json.dumps(call["args"])
    return updated


def _with_raw_call(raw: Any, changed: dict[str | None, ToolCall]) -> Any:
    if not isinstance(raw, dict) or (call := changed.get(raw.get("id"))) is None:
        return raw
    function = {**raw.get("function", {}), "name": call["name"], "arguments": json.dumps(call["args"])}
    return {**raw, "function": function}
