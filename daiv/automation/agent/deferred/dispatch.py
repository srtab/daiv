"""Running loaded deferred tools through a bound ``call_tool`` proxy.

Some models never call a tool that is missing from the API ``tools`` array, even with its schema in a ``tool_search``
result: GLM-5.2 re-calls ``tool_search`` instead, so it can't go on ``FROZEN_TOOLS_MODELS``, and appending each loaded
tool to its array re-sends that schema on every later turn. On a ``DISPATCH_TOOLS_MODELS`` model the array stays
frozen with ``call_tool(name, arguments)`` bound next to ``tool_search``, and the model runs a loaded tool through it.

``record_dispatch`` rewrites each valid ``call_tool`` call in the model's reply into a call to the real tool, under the
same id, and records those ids in the message's ``response_metadata``. State, the tool node, approval rules, loop
detection and the transcript all see the real tool. ``dispatch_view`` turns the recorded calls and their results back
into ``call_tool`` calls on every request, so the model always reads the bytes it wrote and its cached prefix holds.

A ``call_tool`` call that can't run (unknown or always-loaded name, arguments that aren't an object, a missing
required argument) stays a ``call_tool`` call: the problem is recorded with it and the ``call_tool`` tool returns it
as a tool error the model can act on. Ported from ``loading="dispatch"`` of langchain's ``ToolSearchMiddleware``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from langchain.tools import ToolRuntime, tool
from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langchain_core.tools import ToolException

if TYPE_CHECKING:
    from collections.abc import Callable, Container, Sequence

    from langchain_core.messages import AnyMessage
    from langchain_core.tools import BaseTool

    from automation.agent.deferred.index import DeferredToolsIndex

CALL_TOOL_NAME = "call_tool"
DISPATCH_METADATA_KEY = "deferred_tools_dispatch"

CALL_TOOL_DESCRIPTION = """\
Run a deferred tool that `tool_search` loaded. Pass the tool's exact name and its arguments as a JSON object that \
matches the schema `tool_search` returned.

Example: name: "gitlab", arguments: {"project_id": "group/repo", "iid": 12}"""


def calling_message_metadata(runtime: ToolRuntime[Any, Any]) -> dict[str, Any]:
    """``response_metadata`` of the assistant message that made the call ``runtime`` is running."""
    for message in reversed(runtime.state.get("messages", ())):
        if isinstance(message, AIMessage) and any(call["id"] == runtime.tool_call_id for call in message.tool_calls):
            return message.response_metadata
    return {}


def make_call_tool() -> BaseTool:
    def call_tool(runtime: ToolRuntime, name: str, arguments: dict[str, Any] | None = None) -> str:
        errors = calling_message_metadata(runtime).get(DISPATCH_METADATA_KEY, {}).get("errors", {})
        raise ToolException(errors.get(runtime.tool_call_id) or "The call could not be dispatched.")

    proxy = tool(CALL_TOOL_NAME, description=CALL_TOOL_DESCRIPTION)(call_tool)
    proxy.handle_tool_error = True
    return proxy


def as_object(arguments: object) -> object:
    if isinstance(arguments, str):
        try:
            return json.loads(arguments)
        except ValueError:
            return arguments
    return arguments


def dispatch_problem(
    name: object, arguments: object, index: DeferredToolsIndex, always_loaded: Container[str]
) -> str | None:
    """Why ``call_tool(name, arguments)`` can't run, or ``None`` if it can.

    Any deferred tool runs, loaded or not: a schema the model doesn't have is caught by the required-argument check,
    whose error carries the schema.
    """
    if not isinstance(name, str) or not name.strip():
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
    """``message`` with each valid ``call_tool`` call turned into a call to the real tool.

    Every reply with tool calls gets the metadata key, so ``tool_search`` knows which result wording to use.
    """
    if not message.tool_calls:
        return message
    dispatched: list[str] = []
    errors: dict[str, str] = {}

    def direct(call: ToolCall) -> ToolCall:
        call_id = call["id"]
        if call["name"] != CALL_TOOL_NAME or not call_id:
            return call
        name = call["args"].get("name")
        arguments = as_object(call["args"].get("arguments") or {})
        if problem := dispatch_problem(name, arguments, index, always_loaded):
            errors[call_id] = problem
            return call
        dispatched.append(call_id)
        return ToolCall(name=str(name), args=cast("dict[str, Any]", arguments), id=call_id, type="tool_call")

    message = _with_calls(message, direct)
    metadata = {**message.response_metadata, DISPATCH_METADATA_KEY: {"calls": dispatched, "errors": errors}}
    return message.model_copy(update={"response_metadata": metadata})


def dispatch_view(messages: Sequence[AnyMessage]) -> list[AnyMessage]:
    """``messages`` with every recorded dispatch shown to the model as the ``call_tool`` call it made."""
    dispatched: set[str] = set()

    def as_call_tool(call: ToolCall) -> ToolCall:
        if call["id"] not in dispatched:
            return call
        args = {"name": call["name"], "arguments": call["args"]}
        return ToolCall(name=CALL_TOOL_NAME, args=args, id=call["id"], type="tool_call")

    view: list[AnyMessage] = []
    for message in messages:
        if isinstance(message, AIMessage):
            dispatched.update(message.response_metadata.get(DISPATCH_METADATA_KEY, {}).get("calls", ()))
            view.append(_with_calls(message, as_call_tool))
        elif isinstance(message, ToolMessage) and message.tool_call_id in dispatched:
            view.append(message.model_copy(update={"name": CALL_TOOL_NAME}))
        else:
            view.append(message)
    return view


def dispatched_ids(message: AIMessage) -> set[str]:
    return set(message.response_metadata.get(DISPATCH_METADATA_KEY, {}).get("calls", ()))


def _with_calls(message: AIMessage, change: Callable[[ToolCall], ToolCall]) -> AIMessage:
    """``message`` with ``change`` applied to its tool calls, their content blocks and raw OpenAI tool calls."""
    if not message.tool_calls:
        return message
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
