import json
import os
import subprocess  # noqa: S404
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from langchain.messages import AIMessage
from langsmith import testing as t

from automation.agent.agent_settings import RunOverrides, resolve_agent_settings
from automation.agent.deferred.conf import settings as deferred_settings
from automation.agent.model_spec import _BARE_NAME_HEURISTICS
from automation.agent.session_links import SessionLinks
from automation.agent.usage_tracking import build_usage_summary, track_usage_metadata
from core.constants import ModelName
from core.site_settings import site_settings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator, Sequence

    from langchain_core.messages import BaseMessage
    from langchain_core.tools import BaseTool, ToolCall
    from plugins.runs import RunPlugin

    from automation.agent.agent_settings import AgentSettings
    from automation.agent.context import RuntimeCtx
    from automation.agent.delegation import JobDelegator
    from automation.agent.workspace.session import SandboxSession

INTERRUPT_ALL_TOOLS_CONFIG = {
    # SkillMiddleware
    "skill": True,
    # TodoListMiddleware
    "write_todos": True,
    # FilesystemMiddleware
    "grep": True,
    "glob": True,
    "ls": True,
    "read_file": True,
    "edit_file": True,
    "write_file": True,
    # SubAgentMiddleware
    "task": True,
    # SandboxMiddleware
    "bash": True,
    # WebFetchMiddleware
    "web_fetch": True,
    # WebSearchMiddleware
    "web_search": True,
    # GitPlatformMiddleware
    "github": True,
    "gitlab": True,
}
# bash runs uninterrupted, as in production: the eval sandbox is thrown away after each case.
WRITE_INTERRUPTS = {"edit_file": True, "write_file": True, "task": True}
EDIT_TOOL_NAMES = {"write_file", "edit_file"}
EDIT_INTERRUPTS = dict.fromkeys(EDIT_TOOL_NAMES, True)
MISSING_FACT_REQUEST = "Rename the product to its new name everywhere in the codebase."
EVAL_SANDBOX_IMAGE = "ghcr.io/astral-sh/uv:python3.14-bookworm"

CODING_MODEL_NAMES = [
    ModelName.CLAUDE_SONNET_5_5,
    ModelName.CLAUDE_OPUS_5_5,
    ModelName.GPT_6_1_SOL,
    ModelName.Z_AI_GLM_5_2,
    ModelName.Z_AI_GLM_5_3,
    ModelName.MINIMAX_M3,
    ModelName.MOONSHOTAI_KIMI_K3,
]

# What production runs for this task (`diff_to_metadata_model_name` and its fallback). The suite
# defaults to these two: at 12 cases each, the full candidate list is 84 paid runs and ~20 minutes.
_PRODUCTION_MODELS = [ModelName.GEMINI_3_8_FLASH, ModelName.DEEPSEEK_V4_1_FLASH]

_CANDIDATE_MODELS = [
    ModelName.GPT_6_LUNA,
    ModelName.CLAUDE_HAIKU_5_5,
    ModelName.Z_AI_GLM_5_3_FLASH,
    ModelName.MOONSHOTAI_KIMI_K2_7_CODE,
]

# Set DAIV_EVAL_ALL_MODELS=1 to score the candidates too, e.g. before changing the site default.
FAST_MODEL_NAMES = (
    _PRODUCTION_MODELS + _CANDIDATE_MODELS if os.environ.get("DAIV_EVAL_ALL_MODELS") else _PRODUCTION_MODELS
)

_PROVIDER_ENV_VAR = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google_genai": "GOOGLE_API_KEY",
    "google": "GOOGLE_API_KEY",  # alias parse_model_spec accepts
    "openrouter": "OPENROUTER_API_KEY",
}

# The [tool.pytest_env] defaults in pyproject.toml: set whenever no real key is exported.
_PLACEHOLDER_API_KEYS = frozenset({"anthropic-api-key", "openai-api-key"})


def _resolve_provider_slug(model_spec: str) -> str:
    if ":" in model_spec:
        return model_spec.split(":", 1)[0]
    for prefixes, slug in _BARE_NAME_HEURISTICS:
        if model_spec.startswith(prefixes):
            return slug
    return model_spec


def require_provider_for_model(model_spec: str) -> None:
    """Skip the current test if the provider for ``model_spec`` has no real API key.

    Built-in providers map to the canonical env vars (OPENROUTER_API_KEY, etc.).
    Custom providers use the DAIV_TEST_PROVIDER_<SLUG>_API_KEY convention from
    conftest._provision_providers; both must be set for the row to exist.
    """
    slug = _resolve_provider_slug(model_spec)
    env_var = _PROVIDER_ENV_VAR.get(slug)
    if env_var is None:
        env_var = f"DAIV_TEST_PROVIDER_{slug.upper()}_API_KEY"
    if os.environ.get(env_var, "") in {"", *_PLACEHOLDER_API_KEYS}:
        pytest.skip(f"{env_var} has no real key; cannot run against {model_spec!r}.")


def agent_settings_on(model_name: str, ctx: RuntimeCtx, **site_overrides: Any) -> AgentSettings:
    """A run's settings with ``model_name`` alone as its agent chain, at the site's thinking level, on a site that
    sets ``site_overrides``."""
    site = replace(site_settings.snapshot(), **site_overrides)
    run = RunOverrides(model_names=(model_name,), agent_thinking_level=site.agent_thinking_level)
    return resolve_agent_settings(site=site, repo=ctx.config, run=run)


async def default_mcp_tools() -> list[BaseTool]:
    """The MCP tools the executor lists for a run without an acting user: the site's active globals'."""
    from asgiref.sync import sync_to_async
    from mcp_connectors.services import build_runtime_servers

    from automation.agent.mcp.toolkits import list_mcp_tools

    return (await list_mcp_tools((await sync_to_async(build_runtime_servers)()).servers)).tools


def extract_tool_calls(messages: list[BaseMessage]) -> list[ToolCall]:
    return [tool_call for message in messages if isinstance(message, AIMessage) for tool_call in message.tool_calls]


def _models_from_env(env_var: str, default: Sequence[str]) -> list[str]:
    """``default``, or a comma-separated model-spec override from ``env_var``.

    Any spec ``parse_model_spec`` accepts, not only a ``ModelName``. DAIV_EVAL_ALL_MODELS
    deliberately does not widen the suites parametrized on these lists.
    """
    override = [spec.strip() for spec in os.environ.get(env_var, "").split(",") if spec.strip()]
    return override or list(default)


MEMORY_EXTRACTION_MODELS = _models_from_env(
    "DAIV_EVAL_MEMORY_EXTRACTION_MODELS", [ModelName.GPT_6_LUNA, ModelName.CLAUDE_HAIKU_5_5]
)
MEMORY_CONSOLIDATION_MODELS = _models_from_env(
    "DAIV_EVAL_MEMORY_CONSOLIDATION_MODELS", [ModelName.CLAUDE_SONNET_5_5, ModelName.GPT_6_1_SOL]
)

# In neither matrix above: GPT_6_1_SOL is a graded consolidation cell and would grade its own
# output. Same vendor as two graded cells, which is acceptable only because the primary gate —
# the decision check — is deterministic and never calls the judge.
MEMORY_JUDGE_MODEL = ModelName.CLAUDE_OPUS_5_5

# Keep in step with EVAL_MODEL in the Makefile.
EVAL_MODEL = "openrouter:z-ai/glm-5.2"

ASK_USER_MODELS = _models_from_env("DAIV_EVAL_ASK_USER_MODELS", CODING_MODEL_NAMES)
SKILLS_MODELS = _models_from_env("DAIV_EVAL_SKILLS_MODELS", CODING_MODEL_NAMES)
TODOS_MODELS = _models_from_env("DAIV_EVAL_TODOS_MODELS", [EVAL_MODEL])
WEB_SEARCH_MODELS = _models_from_env("DAIV_EVAL_WEB_SEARCH_MODELS", [EVAL_MODEL])
SUBAGENTS_MODELS = _models_from_env("DAIV_EVAL_SUBAGENTS_MODELS", [EVAL_MODEL])
CODE_REVIEW_MODELS = _models_from_env("DAIV_EVAL_CODE_REVIEW_MODELS", [EVAL_MODEL])
INBOX_MODELS = _models_from_env("DAIV_EVAL_INBOX_MODELS", [EVAL_MODEL])
DELEGATION_MODELS = _models_from_env("DAIV_EVAL_DELEGATION_MODELS", [EVAL_MODEL])
BROWSER_MODELS = _models_from_env("DAIV_EVAL_BROWSER_MODELS", [EVAL_MODEL])
VERIFICATION_MODELS = _models_from_env("DAIV_EVAL_VERIFICATION_MODELS", [EVAL_MODEL])
SESSION_URL_MODELS = _models_from_env("DAIV_EVAL_SESSION_URL_MODELS", [EVAL_MODEL])
FOLLOW_UP_MODELS = _models_from_env("DAIV_EVAL_FOLLOW_UP_MODELS", [EVAL_MODEL])
EVAL_SUITE_MODELS = [
    *ASK_USER_MODELS,
    *SKILLS_MODELS,
    *TODOS_MODELS,
    *WEB_SEARCH_MODELS,
    *SUBAGENTS_MODELS,
    *CODE_REVIEW_MODELS,
    *INBOX_MODELS,
    *DELEGATION_MODELS,
    *BROWSER_MODELS,
    *VERIFICATION_MODELS,
    *SESSION_URL_MODELS,
    *FOLLOW_UP_MODELS,
]


def _is_frozen_tools_model(model_spec: str) -> bool:
    """Whether ``model_spec`` already matches ``DEFERRED_TOOLS_FROZEN_TOOLS_MODELS``, which is matched against the
    model name without its provider slug."""
    return model_spec.split(":", 1)[-1].startswith(tuple(deferred_settings.FROZEN_TOOLS_MODELS))


DEFERRED_FROZEN_ALLOWLISTED = [
    ModelName.CLAUDE_OPUS_4_8,
    ModelName.CLAUDE_OPUS_5,
    ModelName.CLAUDE_OPUS_5_5,
    ModelName.CLAUDE_SONNET_5,
    ModelName.CLAUDE_SONNET_5_5,
    ModelName.CLAUDE_HAIKU_5_5,
    ModelName.CLAUDE_FABLE_5_1,
    "openrouter:qwen/qwen3.8-max",
    ModelName.MINIMAX_M3,
    "openrouter:google/gemini-3.7-flash",
]
DEFERRED_FROZEN_REJECTED = [
    ModelName.Z_AI_GLM_5_3_FLASH,
    ModelName.GPT_6_ASTRA,
    ModelName.GPT_6_LUNA,
    ModelName.GPT_6_SOL,
    ModelName.GPT_6_1_SOL,
    ModelName.MOONSHOTAI_KIMI_K2_7_CODE,
]
DEFERRED_FROZEN_CANDIDATES = _models_from_env(
    "DAIV_EVAL_DEFERRED_FROZEN_CANDIDATES",
    [name for name in ModelName if not _is_frozen_tools_model(name) and name not in DEFERRED_FROZEN_REJECTED],
)
DEFERRED_CACHE_INLINE_MODELS = _models_from_env(
    "DAIV_EVAL_DEFERRED_CACHE_INLINE_MODELS",
    [
        "anthropic:claude-sonnet-5-5",
        "anthropic:claude-opus-5-5",
        "anthropic:claude-fable-5-1",
        "anthropic:claude-opus-5",
        "anthropic:claude-opus-4-8",
        "anthropic:claude-sonnet-5",
        "anthropic:claude-haiku-5-5",
        "openai:gpt-5.6-luna",
        "openai:gpt-6.1-sol",
        "openai:gpt-6-sol",
        "openai:gpt-6-luna",
        "openai:gpt-6-astra",
    ],
)
DEFERRED_CACHE_FROZEN_MODELS = _models_from_env("DAIV_EVAL_DEFERRED_CACHE_FROZEN_MODELS", [ModelName.CLAUDE_SONNET_5_5])

# A case's result is the majority of its repetitions. 1 is for local iteration and is not a gate.
EVAL_REPEATS = int(os.environ.get("DAIV_EVAL_REPEATS", "3"))

EVAL_SESSION_URL = "https://daiv.example.com/dashboard/sessions/5b0c6f1e-9d41-4c7a-8f02-6e1d3ab7c254/"


def final_text(messages: Sequence[BaseMessage]) -> str:
    return messages[-1].text if messages and isinstance(messages[-1], AIMessage) else ""


@asynccontextmanager
async def eval_sandbox() -> AsyncGenerator[tuple[RuntimeCtx, SandboxSession]]:
    """A run context on srtab/daiv ``main`` and a container seeded from its clone, as a production sandbox run gets
    them; the container is released when the block exits."""
    from asgiref.sync import sync_to_async
    from sandbox_envs.services import build_sandbox_spec
    from skills.catalog import SkillCatalog

    from automation.agent.context import set_runtime_ctx
    from automation.agent.workspace.session import SandboxSession, acquire_sandbox
    from codebase.base import Scope

    spec = replace(await build_sandbox_spec(None), base_image=EVAL_SANDBOX_IMAGE)
    async with set_runtime_ctx(
        repo_id="srtab/daiv",
        scope=Scope.GLOBAL,
        ref="main",
        sandbox_spec=spec,
        skills=await sync_to_async(SkillCatalog.for_user)(None),
        plugins=eval_plugins(),
    ) as ctx:
        session = SandboxSession(ctx.sandbox_client, ctx.sandbox, credential_source=ctx.credential_source)
        try:
            await acquire_sandbox(session, ctx, {})
            yield ctx, session
        finally:
            await session.release(resumable=False)


@cache
def eval_plugins() -> tuple[RunPlugin, ...]:
    """The plugins every ``build_eval_agent`` run has: the comma-separated plugin directories of ``DAIV_EVAL_PLUGINS``.

    Unset for the side a plugin is compared against."""
    from plugins.manifest import ManifestReader
    from plugins.runs import RunPlugin
    from plugins.sources import PluginFile
    from plugins.storage import PluginArchive

    loaded = []
    for directory in filter(None, os.environ.get("DAIV_EVAL_PLUGINS", "").split(",")):
        root = Path(directory.strip()).expanduser().resolve(strict=True)
        files = {
            str(path.relative_to(root)): PluginFile(path.read_bytes(), executable=os.access(path, os.X_OK))
            for path in root.rglob("*")
            if path.is_file()
        }
        archive = PluginArchive.build(files)
        archive.store()
        manifest = ManifestReader(files, folder_name=root.name).read()
        loaded.append(RunPlugin(manifest.name, archive.digest, manifest, plugin_id=len(loaded) + 1))
    return tuple(loaded)


async def run_in_sandbox(session: SandboxSession, *commands: str) -> list[tuple[int, str]]:
    """Each command's exit code and output, run in order until one fails."""
    from core.sandbox.schemas import RunCommandsRequest

    response = await session.client.run_commands(
        session.session_id, RunCommandsRequest(commands=list(commands), fail_fast=True)
    )
    return [(result.exit_code, result.output) for result in response.results]


async def build_eval_agent(
    model_name: str,
    ctx: RuntimeCtx,
    session: SandboxSession,
    *,
    site_overrides: dict[str, Any] | None = None,
    **agent_kwargs: Any,
) -> Any:
    """The agent of one run in an ``eval_sandbox``, on ``model_name`` alone; ``agent_kwargs`` are
    ``create_daiv_agent``'s."""
    from automation.agent.graph import create_daiv_agent
    from automation.agent.workspace.sandbox import SandboxWorkspace

    workspace = SandboxWorkspace(session)
    await workspace.aplace_plugins(eval_plugins())
    assert not workspace.plugins.unplaced, "A plugin of DAIV_EVAL_PLUGINS did not reach the sandbox"
    return await create_daiv_agent(
        settings=agent_settings_on(model_name, ctx, **(site_overrides or {})),
        ctx=ctx,
        auto_commit_changes=False,
        workspace=workspace,
        mcp_tools=await default_mcp_tools(),
        session_links=SessionLinks(detail=EVAL_SESSION_URL, merge_request=f"{EVAL_SESSION_URL}merge-request/"),
        **agent_kwargs,
    )


async def run_agent_once(
    model_name: str,
    prompt: str | Sequence[BaseMessage],
    *,
    interrupt_on: dict[str, bool] | None = None,
    ask_user_enabled: bool = True,
    delegator: JobDelegator | None = None,
    site_overrides: dict[str, Any] | None = None,
) -> dict:
    """One fresh agent run in an ``eval_sandbox``; returns the run's final state, with ``changed_paths``: the
    clone's ``git status --porcelain`` lines after the run. ``prompt`` is the user's message, or the run's whole
    input; ``delegator`` binds the ``delegate_jobs`` tools, and ``site_overrides`` sets site settings for the run."""
    from langgraph.checkpoint.memory import InMemorySaver

    from automation.agent.constants import REPO_PATH

    async with eval_sandbox() as (ctx, session):
        agent = await build_eval_agent(
            model_name,
            ctx,
            session,
            site_overrides=site_overrides,
            checkpointer=InMemorySaver(),
            interrupt_on=interrupt_on,
            ask_user_enabled=ask_user_enabled,
            delegator=delegator,
        )
        messages = [{"role": "user", "content": prompt}] if isinstance(prompt, str) else list(prompt)
        result = await agent.ainvoke({"messages": messages}, context=ctx, config={"configurable": {"thread_id": "1"}})
        [(_, status)] = await run_in_sandbox(session, f"git -C {REPO_PATH} status --porcelain")
        return {**result, "changed_paths": status.splitlines()}


@dataclass
class RunMetrics:
    """One measured agent call. ``measure`` fills ``usage``; the test sets ``messages`` and any suite ``extra``."""

    messages: Sequence[BaseMessage] = ()
    extra: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)

    def as_row(self) -> dict[str, Any]:
        return {**self.usage, "turns": sum(isinstance(message, AIMessage) for message in self.messages), **self.extra}


@contextmanager
def measure(request: pytest.FixtureRequest) -> Generator[RunMetrics]:
    """Record the enclosed agent call's tokens and cost on ``request.node.eval_metrics``.

    Usage is recorded even when the block raises, so a failing case still reports what it spent. Keep judge calls
    outside the block: everything the block calls is counted.
    """
    metrics = RunMetrics()
    request.node.eval_metrics = metrics
    with track_usage_metadata() as handler:
        try:
            yield metrics
        finally:
            summary = build_usage_summary(handler)
            metrics.usage = {
                "input_tokens": summary.input_tokens,
                "output_tokens": summary.output_tokens,
                "cache_read_tokens": sum(
                    (usage.get("input_token_details") or {}).get("cache_read", 0)
                    for usage in handler.usage_metadata.values()
                ),
                "cost": float(summary.cost_usd) if summary.cost_usd is not None else None,
            }


async def run_eval_case(
    model_name: str,
    messages: Sequence[BaseMessage],
    request: pytest.FixtureRequest,
    *,
    interrupt_on: dict[str, bool] | None = None,
    **agent_kwargs: Any,
) -> tuple[list[ToolCall], str]:
    """One measured, LangSmith-logged run on ``messages`` with ``WRITE_INTERRUPTS``, plus ``interrupt_on``, and no
    ``ask_user``: the tool calls the agent made, without those already in ``messages``, and its final reply. The paths
    it changed, through any tool, are on the row as ``changed_paths``."""
    t.log_inputs({"model_name": model_name, "messages": [message.text for message in messages]})
    with measure(request) as metrics:
        result = await run_agent_once(
            model_name,
            messages,
            interrupt_on={**WRITE_INTERRUPTS, **(interrupt_on or {})},
            ask_user_enabled=False,
            **agent_kwargs,
        )
    metrics.messages = result["messages"]
    metrics.extra["changed_paths"] = result["changed_paths"]
    t.log_outputs(result)
    seeded = {call["id"] for call in extract_tool_calls(list(messages))}
    tool_calls = [call for call in extract_tool_calls(result["messages"]) if call["id"] not in seeded]
    return tool_calls, final_text(result["messages"])


@cache
def _git_sha() -> str:
    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], capture_output=True, text=True, check=False)  # noqa: S603, S607

    sha = git("rev-parse", "HEAD").stdout.strip() or "unknown"
    return sha if git("diff", "--quiet", "HEAD").returncode == 0 else f"{sha}+dirty"


def eval_metrics_row(item: pytest.Item, *, passed: bool | None, run: int, git_sha: str) -> dict[str, Any]:
    """One ``evals/compare_runs.py`` row: the test's identity and outcome plus what ``measure`` recorded."""
    callspec = getattr(item, "callspec", None)
    marker = item.get_closest_marker("langsmith")
    metrics: RunMetrics | None = getattr(item, "eval_metrics", None)
    return {
        "nodeid": item.nodeid,
        "suite": (marker.kwargs.get("test_suite_name") if marker else None) or item.module.__name__,
        "case": item.name,
        "model": callspec.params.get("model_name") if callspec else None,
        "run": run,
        "git_sha": git_sha,
        "passed": passed,
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "turns": None,
        "cost": None,
        **(metrics.as_row() if metrics else {}),
    }


def write_eval_metrics_row(item: pytest.Item, report: pytest.TestReport) -> None:
    """Append an eval case's row for this pass to ``$DAIV_EVAL_METRICS_OUT``; a no-op when the variable is unset.

    An eval case is a test taking ``eval_request``; other tests write nothing. Every eval case writes one row per pass,
    with ``passed: null`` when it cast no vote:
    - it skipped, or its setup failed;
    - it never entered ``measure``, so made no measured agent call;
    - it failed before the agent spent any tokens (a clone, GitLab or provider outage).
    """
    out = os.environ.get("DAIV_EVAL_METRICS_OUT")
    if not out or "eval_request" not in item.fixturenames:
        return
    if report.when == "teardown" or (report.when == "setup" and report.passed):
        return
    metrics: RunMetrics | None = getattr(item, "eval_metrics", None)
    voted = (
        report.when == "call"
        and not report.skipped
        and metrics is not None
        and (report.passed or metrics.usage.get("input_tokens"))
    )
    row = eval_metrics_row(
        item, passed=report.passed if voted else None, run=int(os.environ.get("DAIV_EVAL_RUN", "1")), git_sha=_git_sha()
    )
    with Path(out).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
