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


def tool_name(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def called_tool(name: str, args: object) -> tuple[str, object]:
    """``(name, arguments)`` of the tool a ``call_tool`` call names; any other call, or one naming no tool, as is.

    The tool's arguments are ``arguments`` or, without it, the keys beside ``name``. A call with no ``name`` of its own
    is read from inside ``arguments``, where models also put it.
    """
    if name != CALL_TOOL_NAME:
        return name, args
    parsed = as_object(args)
    call = _read_call(parsed)
    if call is None and isinstance(parsed, dict):
        call = _read_call(as_object(parsed.get("arguments")))
    return call or (name, args)


def _read_call(call: object) -> tuple[str, object] | None:
    if not isinstance(call, dict) or (inner := tool_name(call.get("name"))) is None:
        return None
    if "arguments" not in call:
        return inner, {key: value for key, value in call.items() if key != "name"}
    arguments = call["arguments"]
    return inner, {} if arguments is None else as_object(arguments)
