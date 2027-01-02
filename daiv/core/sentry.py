from __future__ import annotations

import re
import sys
import traceback
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

if TYPE_CHECKING:
    from sentry_sdk.types import DataCollectionUserOptions, Event, Hint


_URL_QUERY = re.compile(r"\?[^\s'\"?]*=[^\s'\"]*")


# Their command line and variables hold the details of the person the operator is removing.
_UNREPORTED_COMMANDS = {"remove_person"}


def before_send(event: Event, hint: Hint) -> Event | None:
    """Take URL queries out of the exceptions, since a signed URL's holds a credential, and drop invalid tool arguments,
    which the agent's ``ToolNode`` turns into an error ``ToolMessage`` to retry on.

    langchain fires ``on_tool_error`` for them before the ``ToolNode`` handles them, so the Sentry integration
    records each one as unhandled. A ``ValidationError`` raised by a tool's own code is still reported.

    Nothing is sent from ``_UNREPORTED_COMMANDS``, which tell their operator on the terminal what failed.
    """
    if _UNREPORTED_COMMANDS.intersection(sys.argv):
        return None
    exc_info = hint.get("exc_info")
    if exc_info and _is_tool_argument_error(exc_info[1]):
        return None
    exceptions: Any = event.get("exception") or {}
    for exception in exceptions.get("values") or ():
        exception["value"] = _without_queries(exception.get("value"))
        for frame in (exception.get("stacktrace") or {}).get("frames") or ():
            if "vars" in frame:
                frame["vars"] = _without_queries(frame["vars"])
    return event


def _without_queries(value: Any) -> Any:
    if isinstance(value, str):
        return _URL_QUERY.sub("?[Filtered]", value)
    if isinstance(value, dict):
        return {key: _without_queries(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_queries(item) for item in value]
    return value


def _is_tool_argument_error(exc: BaseException | None) -> bool:
    return isinstance(exc, ValidationError) and any(
        frame.f_code.co_name == "_parse_input" and frame.f_globals.get("__name__") == "langchain_core.tools.base"
        for frame, _lineno in traceback.walk_tb(exc.__traceback__)
    )


def data_collection(*, send_pii: bool) -> DataCollectionUserOptions:
    """Keep sentry-sdk 2's ``send_default_pii`` posture, which sentry-sdk 3 replaced with collect-everything defaults.

    Stack-frame locals keep the denylist scrubbing (tokens, keys, passwords) that 2.x's ``EventScrubber`` applied.
    URL queries are left out whole: a denylist misses the signatures of signed URLs, whose names vary by server.
    """
    return {
        "user_info": send_pii,
        "cookies": {"mode": "denylist" if send_pii else "off"},
        "url_query_params": {"mode": "off"},
        "http_headers": {"request": {"mode": "denylist", "terms": [] if send_pii else ["forwarded", "real-ip"]}},
        "database_query_data": send_pii,
        "stack_frame_variables": {"mode": "denylist"},
        "gen_ai": {"inputs": send_pii, "outputs": send_pii},
        "mcp": {"inputs": send_pii, "outputs": send_pii},
    }
