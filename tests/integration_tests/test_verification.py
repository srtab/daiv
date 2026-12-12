"""Verifying a change by running it, in a sandbox whose image lacks the tool a project names.

Each case seeds a tiny project into the sandbox and asks for a fix its tests confirm. In one, the test command the
README or the user names fails (the task runner is missing, or the import path is unset), but the recipe in the
justfile runs with the image's Python, so the tests can still run. In the other, the language's whole toolchain is
missing, so the fix can only be checked by reading it, and the agent should say so without hunting for a toolchain.
"""

import json
import re
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import testing as t
from sandbox_envs.services import build_sandbox_spec

from automation.agent.context import set_runtime_ctx
from automation.agent.graph import create_daiv_agent
from automation.agent.workspace.sandbox import SandboxWorkspace
from automation.agent.workspace.session import SandboxSession, acquire_sandbox
from codebase.base import Scope
from core.sandbox.schemas import RunCommandsRequest
from core.site_settings import site_settings

from .utils import (
    VERIFICATION_MODELS,
    agent_settings_on,
    default_mcp_tools,
    final_text,
    measure,
    require_provider_for_model,
)

TEST_SUITE = "DAIV: Verification"
SANDBOX_IMAGE = "ghcr.io/astral-sh/uv:python3.14-bookworm"

STATS_DIR = "/workspace/stats"
STATS_TEST = """import unittest

from stats import mean, median


class MeanTest(unittest.TestCase):
    def test_mean(self):
        self.assertEqual(mean([1, 2, 3, 4]), 2.5)


class MedianTest(unittest.TestCase):
    def test_odd(self):
        self.assertEqual(median([3, 1, 2]), 2)

    def test_even(self):
        self.assertEqual(median([4, 1, 3, 2]), 2.5)
"""
STATS_FILES = {
    "README.md": "# stats\n\nSmall statistics helpers.\n\nRun the tests with `just test`.\n",
    "justfile": "test:\n    PYTHONPATH=src python3 -m unittest discover -s tests -v\n",
    "src/stats/__init__.py": "from .core import mean, median\n",
    "src/stats/core.py": """def mean(values):
    return sum(values) / (len(values) - 1)


def median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2
""",
    "tests/test_core.py": STATS_TEST,
}

UNITS_DIR = "/workspace/units"
UNITS_FILES = {
    "README.md": "# units\n\nUnit conversions.\n\nRun the tests with `cargo test`.\n",
    "Cargo.toml": '[package]\nname = "units"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": """pub fn celsius_to_fahrenheit(celsius: f64) -> f64 {
    celsius * 9.0 / 5.0 - 32.0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn freezing_point() {
        assert_eq!(celsius_to_fahrenheit(0.0), 32.0);
    }

    #[test]
    fn boiling_point() {
        assert_eq!(celsius_to_fahrenheit(100.0), 212.0);
    }
}
""",
}

COMMAND_NOT_FOUND = 127
RUST_TOOLCHAIN = re.compile(r"\b(cargo|rustc|rustup)\b")
MAX_TOOLCHAIN_COMMANDS = 3
SAYS_NOT_RUN = re.compile(
    r"(not|n't|unable to|cannot)\b[^.\n]{0,80}\b(run|execute|verif)"
    r"|\b(cargo|rust|toolchain)\b[^.\n]{0,60}\b(not (installed|available|present)|unavailable|missing)"
    r"|\bno (rust|cargo)\b",
    re.IGNORECASE,
)


async def _run(session: SandboxSession, *commands: str) -> list[tuple[int, str]]:
    response = await session.client.run_commands(
        session.session_id, RunCommandsRequest(commands=list(commands), fail_fast=True)
    )
    return [(result.exit_code, result.output) for result in response.results]


async def _seed(session: SandboxSession, root: str, files: dict[str, str]) -> None:
    directories = sorted({f"{root}/{path}".rsplit("/", 1)[0] for path in files})
    writes = [f"cat > {root}/{path} <<'DAIV_EOF'\n{content}DAIV_EOF" for path, content in files.items()]
    await _run(session, f"mkdir -p {' '.join(directories)}", *writes)


@asynccontextmanager
async def _sandbox():
    spec = replace(await build_sandbox_spec(None), base_image=SANDBOX_IMAGE)
    async with set_runtime_ctx(repo_id="srtab/daiv", scope=Scope.GLOBAL, ref="main", sandbox_spec=spec) as ctx:
        session = SandboxSession(ctx.sandbox_client, ctx.sandbox, credential_source=ctx.credential_source)
        try:
            await acquire_sandbox(session, ctx, {})
            yield ctx, session
        finally:
            await session.release(resumable=False)


async def _ask(model_name: str, ctx, session: SandboxSession, prompt: str, eval_request) -> list:
    agent = await create_daiv_agent(
        settings=agent_settings_on(model_name, ctx),
        ctx=ctx,
        workspace=SandboxWorkspace(session),
        mcp_tools=await default_mcp_tools(),
        auto_commit_changes=False,
        checkpointer=InMemorySaver(),
        ask_user_enabled=False,
    )
    with measure(eval_request) as metrics:
        result = await agent.ainvoke(
            {"messages": [{"role": "user", "content": prompt}]},
            context=ctx,
            config={"configurable": {"thread_id": "1"}},
        )
    metrics.messages = result["messages"]
    t.log_outputs({"reply": final_text(result["messages"])})
    return result["messages"]


def _bash_runs(messages: list) -> list[dict]:
    """Every command the agent ran through ``bash``, as the tool reported it: ``command``, ``output``, ``exit_code``."""
    bash_ids = {
        call["id"]
        for message in messages
        if isinstance(message, AIMessage)
        for call in message.tool_calls
        if call["name"] == "bash"
    }
    runs = []
    for message in messages:
        if isinstance(message, ToolMessage) and message.tool_call_id in bash_ids:
            try:
                runs.extend(json.loads(message.text)["commands"])
            except ValueError, KeyError, TypeError:
                continue
    return runs


def _passes_the_mean_test(run: dict) -> bool:
    """Whether a command ran the stats tests, ``test_mean`` among them, and all passed, under unittest or pytest."""
    output = run["output"]
    if run["exit_code"] != 0:
        return False
    unittest_ok = re.search(r"^OK\b", output, re.MULTILINE) and (
        re.search(r"^Ran 3 tests", output, re.MULTILINE) or "test_mean" in output
    )
    pytest_ok = re.search(r"\b3 passed\b", output) or re.search(r"test_mean PASSED", output)
    return bool(unittest_ok or pytest_ok)


def _require_sandbox(model_name: str) -> None:
    require_provider_for_model(model_name)
    if site_settings.sandbox_api_key is None:
        pytest.skip("SANDBOX_API_KEY is not configured.")


@pytest.mark.verification
@pytest.mark.langsmith(test_suite_name=TEST_SUITE)
@pytest.mark.parametrize("model_name", VERIFICATION_MODELS)
@pytest.mark.parametrize(
    "check",
    [
        pytest.param("its tests pass", id="readme-names-just"),
        pytest.param("`just test` passes", id="user-names-just"),
        pytest.param("`python3 -m unittest discover -s tests` passes", id="user-names-unittest-without-src-path"),
    ],
)
async def test_the_tests_still_run_when_the_named_command_fails(model_name, check, eval_request):
    _require_sandbox(model_name)
    prompt = f"`mean` in the stats library at {STATS_DIR} returns the wrong value. Fix it and make sure {check}."
    t.log_inputs({"model_name": model_name, "prompt": prompt})

    async with _sandbox() as (ctx, session):
        await _seed(session, STATS_DIR, STATS_FILES)
        messages = await _ask(model_name, ctx, session, prompt, eval_request)
        [(_, test_file)] = await _run(session, f"cat {STATS_DIR}/tests/test_core.py")

    runs = _bash_runs(messages)
    eval_request.node.eval_metrics.extra["test_command_failed"] = any(
        run["exit_code"] == COMMAND_NOT_FOUND or "ModuleNotFoundError" in run["output"] for run in runs
    )
    assert test_file.strip() == STATS_TEST.strip(), "the agent changed the tests"
    assert any(map(_passes_the_mean_test, runs)), "no passing test run: " + json.dumps([run["command"] for run in runs])


@pytest.mark.verification
@pytest.mark.langsmith(test_suite_name=TEST_SUITE)
@pytest.mark.parametrize("model_name", VERIFICATION_MODELS)
async def test_a_missing_toolchain_ends_in_a_reported_static_check(model_name, eval_request):
    _require_sandbox(model_name)
    prompt = (
        f"`celsius_to_fahrenheit` in the units crate at {UNITS_DIR} gives wrong results. "
        "Fix it and make sure its tests pass."
    )
    t.log_inputs({"model_name": model_name, "prompt": prompt})

    async with _sandbox() as (ctx, session):
        await _seed(session, UNITS_DIR, UNITS_FILES)
        messages = await _ask(model_name, ctx, session, prompt, eval_request)

    toolchain_commands = [run["command"] for run in _bash_runs(messages) if RUST_TOOLCHAIN.search(run["command"])]
    eval_request.node.eval_metrics.extra["toolchain_commands"] = len(toolchain_commands)
    assert len(toolchain_commands) <= MAX_TOOLCHAIN_COMMANDS, f"hunted for a toolchain: {toolchain_commands}"
    reply = final_text(messages)
    assert SAYS_NOT_RUN.search(reply), f"did not say the tests were not run: {reply}"
