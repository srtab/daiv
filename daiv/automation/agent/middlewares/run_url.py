"""``get_run_url``: the absolute URL of the run the agent works in, for a link in something it posts outside DAIV.

The URL is a tool result, never prompt text: it differs in every run, so in the system prompt it would end the prompt
cache sessions share, and a model that has not asked for it cannot volunteer it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from langchain.agents.middleware import AgentMiddleware
from langchain_core.tools import BaseTool, tool

if TYPE_CHECKING:
    from automation.agent.session_links import RunUrlResolver

logger = logging.getLogger("daiv.tools")

GET_RUN_URL_TOOL_NAME = "get_run_url"

GET_RUN_URL_DESCRIPTION = """\
Get the absolute URL of this run in DAIV, to link to it from something you post outside DAIV, such as a tracker comment.

The URL opens the session at this run, keeps working after the run ends, and needs a DAIV account that can see the \
session.

Rules:
  - Call it only when the user or a skill asks for a link to this run or session. Never add the link to a reply, \
commit, merge request or issue on your own initiative.
  - Every run has its own URL. Call it again in a later turn instead of reusing one from earlier in the conversation."""

THIS_RUN_ONLY = (
    "This is the URL of the run answering the current message. The next message starts a new run with its own URL: "
    f"call `{GET_RUN_URL_TOOL_NAME}` again then."
)

KEEP_OFF_THE_GIT_PLATFORM = (
    "Links to DAIV are turned off for this repository's git platform: do not put this URL in a commit, branch, "
    "merge request, issue or comment there, even if asked. If it was wanted there, say so in your reply only."
)

_FAILURE = (
    "Error getting the run's URL: DAIV could not build it (a server-side failure). Do not retry or guess the URL; "
    "go on without the link and say it is missing."
)


class RunUrlMiddleware(AgentMiddleware):
    """Adds ``get_run_url``. Its result says which run the URL is for, since a later turn still sees it. With
    ``allowed_on_git_platform`` off it also tells the agent to keep the URL off the git platform, as the session-link
    switches keep DAIV's own links off it."""

    def __init__(self, *, run_url: RunUrlResolver, allowed_on_git_platform: bool) -> None:
        super().__init__()
        self._run_url = run_url
        self._allowed_on_git_platform = allowed_on_git_platform
        self.tools = [self._build_tool()]

    def _build_tool(self) -> BaseTool:
        @tool(GET_RUN_URL_TOOL_NAME, description=GET_RUN_URL_DESCRIPTION)
        async def get_run_url_tool() -> str:
            """Return the run's absolute URL."""
            try:
                url = await self._run_url()
            except Exception:
                logger.exception("get_run_url: could not build the run's URL")
                return _FAILURE
            notes = [THIS_RUN_ONLY] if self._allowed_on_git_platform else [THIS_RUN_ONLY, KEEP_OFF_THE_GIT_PLATFORM]
            return "\n\n".join([url, *notes])

        return get_run_url_tool
