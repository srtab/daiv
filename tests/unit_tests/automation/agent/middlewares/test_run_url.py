from __future__ import annotations

from unittest.mock import AsyncMock

from automation.agent.middlewares.run_url import (
    GET_RUN_URL_TOOL_NAME,
    KEEP_OFF_THE_GIT_PLATFORM,
    THIS_RUN_ONLY,
    RunUrlMiddleware,
)

RUN_URL = "https://daiv.test/dashboard/sessions/t-1/#run-r-1"


async def _call(resolver: AsyncMock, *, allowed_on_git_platform: bool = True) -> str:
    (run_url_tool,) = RunUrlMiddleware(run_url=resolver, allowed_on_git_platform=allowed_on_git_platform).tools
    assert run_url_tool.name == GET_RUN_URL_TOOL_NAME
    return await run_url_tool.ainvoke({})


async def test_the_tool_returns_the_runs_url_and_says_it_is_this_runs():
    resolver = AsyncMock(return_value=RUN_URL)

    assert (await _call(resolver)).split("\n\n") == [RUN_URL, THIS_RUN_ONLY]
    resolver.assert_awaited_once_with()


async def test_with_session_links_off_the_result_keeps_the_url_off_the_git_platform():
    result = await _call(AsyncMock(return_value=RUN_URL), allowed_on_git_platform=False)

    assert result.split("\n\n") == [RUN_URL, THIS_RUN_ONLY, KEEP_OFF_THE_GIT_PLATFORM]


async def test_a_url_that_cannot_be_built_is_logged_and_tells_the_agent_to_go_on_without_it(caplog):
    with caplog.at_level("ERROR", logger="daiv.tools"):
        result = await _call(AsyncMock(side_effect=RuntimeError("no Site row for db-host")))

    assert result.startswith("Error getting the run's URL")
    assert "db-host" not in result
    assert "could not build the run's URL" in caplog.text
