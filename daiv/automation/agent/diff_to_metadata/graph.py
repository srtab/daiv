from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from django.utils import timezone

from deepagents.graph import create_agent
from langchain.agents.middleware import ModelFallbackMiddleware, dynamic_prompt
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableLambda, RunnableParallel

from automation.agent.agent_settings import ModelChain
from automation.agent.base import get_model
from automation.agent.configured_models import ConfiguredModels
from automation.agent.constants import REPO_PATH
from automation.agent.context import RuntimeCtx
from automation.agent.middlewares.memory import AgentsMemoryMiddleware
from automation.agent.middlewares.prompt_cache import AnthropicPromptCachingMiddleware

from .prompts import human_commit_message, human_pr_metadata, memory_section, neutralize_report_tag, system
from .schemas import CommitMetadata, PullRequestMetadata

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deepagents.backends.protocol import BackendProtocol
    from langchain.agents.middleware.types import ModelRequest
    from langchain_core.runnables import Runnable

    from core.constants import ModelName


@dynamic_prompt
def dynamic_system_prompt(request: ModelRequest) -> str:
    """
    Dynamic system prompt for the changes metadata agent.
    """
    system_prompt = ""
    if request.system_prompt:
        system_prompt = request.system_prompt + "\n\n"
    return system_prompt + cast("str", system.format(current_date=timezone.localdate().strftime("%d %B, %Y")).content)


def create_diff_to_metadata_graph(
    model_names: Sequence[ModelName | str],
    *,
    ctx: RuntimeCtx,
    backend: BackendProtocol,
    include_pr_metadata: bool = True,
    include_commit_message: bool = True,
    repo_path: str = REPO_PATH,
) -> Runnable:
    """
    Create a graph to describe changes to feed into a pull request and optionally a commit message.

    Args:
        model_names: The model chain: the model to use for the agent, then its fallbacks.
        ctx: The runtime context.
        backend: The run's workspace backend, which serves the repository at ``repo_path``. The repository's
            context files are read through it, so a sandbox run's edits to them are what the metadata follows.
        repo_path: Where in ``/workspace`` the repository whose changes are described sits.

    Returns:
        The PR metadata graph.
    """
    assert include_pr_metadata or include_commit_message, (
        "At least one of include_pr_metadata or include_commit_message must be True"
    )

    model = get_model(model=model_names[0])
    fallback_models = ConfiguredModels("fallback", chain=ModelChain(names=tuple(model_names))).fallbacks()

    middleware = [
        AgentsMemoryMiddleware(backend, repo_path, ctx.config.context_file_name, memory_section),
        # Wraps caching so a fallback attempt is cached (or not) for its own model, not the primary's.
        *([ModelFallbackMiddleware(fallback_models[0], *fallback_models[1:])] if fallback_models else []),
        AnthropicPromptCachingMiddleware(),
        dynamic_system_prompt,
    ]

    graphs: dict[str, Runnable] = {}

    if include_pr_metadata:
        graphs["pr_metadata"] = (
            ChatPromptTemplate.from_messages([human_pr_metadata]).partial(extra_context="", agent_report="")
            | create_agent(
                model=model,
                tools=[],  # No tools are needed for this agent, it only uses the memory and the system prompt
                middleware=middleware,
                response_format=PullRequestMetadata,
                context_schema=RuntimeCtx,
            )  # ty: ignore[no-matching-overload]
        ).with_config(run_name="PRMetadata")

    if include_commit_message:
        graphs["commit_message"] = (
            ChatPromptTemplate.from_messages([human_commit_message]).partial(extra_context="")
            | create_agent(
                model=model,
                tools=[],  # No tools are needed for this agent, it only uses the memory and the system prompt
                middleware=middleware,
                response_format=CommitMetadata,
                context_schema=RuntimeCtx,
            )  # ty: ignore[no-matching-overload]
        ).with_config(run_name="CommitMessage")

    def _input_selector(x: dict[str, Any]) -> dict[str, str]:
        input_data: dict[str, str] = {}
        if include_pr_metadata:
            input_data["pr_metadata_diff"] = x.get("pr_metadata_diff", x.get("diff", ""))
        if include_commit_message:
            input_data["commit_message_diff"] = x.get("commit_message_diff", x.get("diff", ""))
        if extra_context := x.get("extra_context", ""):
            input_data["extra_context"] = extra_context
        input_data = {name: neutralize_report_tag(text) for name, text in input_data.items()}
        # Only the PR-metadata template declares this, but both sub-agents are handed this one
        # dict, so a runtime key overrides that template's `partial` for whichever consumes it.
        if include_pr_metadata and (agent_report := x.get("agent_report", "")):
            input_data["agent_report"] = agent_report
        return input_data

    def _output_selector(x: dict[str, Any]) -> dict[str, PullRequestMetadata | CommitMetadata]:
        output: dict[str, PullRequestMetadata | CommitMetadata] = {}
        if include_pr_metadata and "pr_metadata" in x:
            output["pr_metadata"] = x["pr_metadata"]["structured_response"]
        if include_commit_message and "commit_message" in x:
            output["commit_message"] = x["commit_message"]["structured_response"]
        return output

    run_name = "DiffToMetadata"
    return (RunnableLambda(_input_selector) | RunnableParallel(graphs) | RunnableLambda(_output_selector)).with_config(
        run_name=run_name,
        tags=[run_name],
        # `emit-messages: False` silences the subagents' text frames so partial JSON
        # from the structured response never bleeds into the chat. ag_ui_langgraph
        # honors it for text only — its reasoning branch returns before the gate —
        # so `sessions.live.event_filter` applies the same flag to REASONING_* events.
        # TOOL_CALL_* still streams: the chat names its working line's step after the
        # `PullRequestMetadata` / `CommitMetadata` calls instead of rendering tool cards.
        metadata={
            "include_pr_metadata": include_pr_metadata,
            "include_commit_message": include_commit_message,
            "emit-messages": False,
        },
    )
