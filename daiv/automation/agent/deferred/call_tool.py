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
    """``(name, arguments)`` of the tool a ``call_tool`` call names; any other call, or one naming no tool, as is."""
    if name != CALL_TOOL_NAME:
        return name, args
    parsed = as_object(args)
    if not isinstance(parsed, dict) or not isinstance(inner := parsed.get("name"), str) or not inner.strip():
        return name, args
    arguments = parsed.get("arguments")
    return inner, {} if arguments is None else as_object(arguments)
