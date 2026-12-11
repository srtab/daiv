"""The ``call_tool`` proxy's name, and the tool a call to it names (see ``automation.agent.deferred.dispatch``).

Kept free of chat-model imports: the live session stream reads it, and the URLconf must not load provider SDKs.
"""

from __future__ import annotations

from automation.agent.deferred.coercion import loads_finite

CALL_TOOL_NAME = "call_tool"


def as_object(arguments: object) -> object:
    if isinstance(arguments, str):
        try:
            return loads_finite(arguments)
        except ValueError, RecursionError:
            return arguments
    return arguments


def called_tool(name: str, args: object) -> tuple[str, object]:
    """``(name, arguments)`` of the tool a ``call_tool`` call names; any other call, or one naming no tool, as is.

    With no ``name`` of its own, a call is read from inside ``arguments``, where models also put it: the whole
    ``{name, arguments}`` call, or ``name`` among the tool's own arguments.
    """
    if name != CALL_TOOL_NAME:
        return name, args
    parsed = as_object(args)
    if isinstance(parsed, dict) and _tool_name(parsed) is None:
        parsed = _call_inside(as_object(parsed.get("arguments")))
    if not isinstance(parsed, dict) or (inner := _tool_name(parsed)) is None:
        return name, args
    arguments = parsed.get("arguments")
    return inner, {} if arguments is None else as_object(arguments)


def _tool_name(call: dict) -> str | None:
    inner = call.get("name")
    return inner if isinstance(inner, str) and inner.strip() else None


def _call_inside(arguments: object) -> object:
    if not isinstance(arguments, dict) or set(arguments) <= {"name", "arguments"}:
        return arguments
    return {"name": arguments.get("name"), "arguments": {key: arguments[key] for key in arguments if key != "name"}}
