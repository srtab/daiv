"""A session of the real agent on a scripted model, for tests of what its model calls send from one run to the next."""

from __future__ import annotations

import json
import shutil
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

from ag_ui.core import RunAgentInput
from deepagents.backends import CompositeBackend, FilesystemBackend
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.checkpoint.memory import InMemorySaver
from sessions.live.agui import RuntimeContextLangGraphAGUIAgent
from sessions.live.event_filter import SubagentEventFilter
from skills.bundle import SkillBundle
from skills.catalog import SkillCatalog

from automation.agent.context import RuntimeCtx
from automation.agent.deferred.conf import settings as deferred_settings
from automation.agent.graph import create_daiv_agent
from automation.agent.mcp.schemas import PERSONAL_SERVER_KEY
from automation.agent.session_links import SessionLinks
from automation.agent.synthetic import CHANGED_FACTS_KIND, request_message, synthetic_kind
from automation.agent.workspace.backends import PLUGIN_ROOTS_READ_ONLY
from codebase.base import GitPlatform, Scope
from core.sandbox.schemas import EgressConfigRequest
from tests.unit_tests.automation.agent.conftest import make_repo_handle
from tests.unit_tests.conftest import FakeArtifactStore, FakeWorkspace, agent_settings, sandbox_spec, site_snapshot

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from ag_ui.core.events import BaseEvent
    from langgraph.pregel import Pregel
    from plugins.runs import RunPlugin

    from automation.agent.deferred.inline import InlineFormat
    from codebase.base import Issue, MergeRequest

LINK = "https://daiv.example.com/s/1"


@dataclass
class ModelCall:
    messages: list[Any]
    tools: str
    """The bound tools as the provider would get them, as JSON."""

    @property
    def system(self) -> str:
        return self.messages[0].text

    @property
    def sent(self) -> str:
        """All the text of the request: every message and tool."""
        return "\n".join([*(message.text for message in self.messages), self.tools])

    @property
    def tool_names(self) -> list[str]:
        return [tool["function"]["name"] for tool in json.loads(self.tools)]

    @property
    def reminders(self) -> list[HumanMessage]:
        """The reminders about changed facts, oldest first."""
        return [message for message in self.messages if synthetic_kind(message) == CHANGED_FACTS_KIND]


def assert_same_prefix(before: ModelCall, after: ModelCall) -> None:
    """``after`` sends what ``before`` sent, byte for byte, and only adds messages."""
    assert after.messages[0].content == before.messages[0].content
    assert after.tools == before.tools
    assert [m.content for m in after.messages[: len(before.messages)]] == [m.content for m in before.messages]


class _RecordingModel(GenericFakeChatModel):
    record: Any
    model_name: str = ""

    def _get_ls_params(self, stop: Any = None, **kwargs: Any) -> Any:
        params = super()._get_ls_params(stop=stop, **kwargs)
        return {**params, "ls_provider": "anthropic"} if self.model_name else params

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Any:
        return self.bind(bound_tools=tools)

    def _generate(self, messages: list, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
        tools = [convert_to_openai_tool(tool) for tool in kwargs.pop("bound_tools", [])]
        self.record(ModelCall(messages, json.dumps(tools)))
        return super()._generate(messages, stop=stop, run_manager=run_manager)


def mcp_tool(
    name: str, *, parameter: str = "query", description: str | None = None, personal: bool = False
) -> StructuredTool:
    """An MCP server's tool, which answers with the arguments it got."""

    async def call(**arguments: Any) -> tuple[list[dict[str, str]], None]:
        return [{"type": "text", "text": f"{name} got {json.dumps(arguments)}"}], None

    return StructuredTool(
        name=name,
        description=description or f"What {name} does.",
        args_schema={"type": "object", "properties": {parameter: {"type": "string"}}, "required": [parameter]},
        coroutine=call,
        response_format="content_and_artifact",
        metadata={PERSONAL_SERVER_KEY: personal},
    )


@dataclass
class AgentSession:
    """One thread. Each ``run`` builds the agent again, as each of DAIV's runs does, from what the run changed."""

    root: Path
    platform: GitPlatform = GitPlatform.GITLAB
    saver: InMemorySaver = field(default_factory=InMemorySaver)
    today: date = date(2026, 12, 24)
    inline: InlineFormat | None = None
    """How the model takes the definition of a loaded tool in the conversation, if it does."""
    state: dict[str, Any] = field(default_factory=dict)
    """The thread's state after the last run."""

    @property
    def config(self) -> dict[str, Any]:
        return {"configurable": {"thread_id": "t"}}

    def write_instructions(self, text: str) -> None:
        path = self.root / "workspace/repo/AGENTS.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    async def run(
        self,
        prompt: str = "hi",
        *,
        replies: Sequence[AIMessage | Callable[[], AIMessage]] = (AIMessage(content="ok"),),
        branch: str = "main",
        merge_request: MergeRequest | None = None,
        issue: Issue | None = None,
        memory: str | None = "- fact one",
        ask: bool = True,
        mcp: Sequence[str | StructuredTool] = ("mcp_a",),
        person: int | None = 1,
        run_id: str | None = None,
        own_mcp: Mapping[str, str] | None = None,
        skills: SkillCatalog | None = None,
        plugins: Sequence[RunPlugin] = (),
        unplaced_plugins: Sequence[RunPlugin] = (),
        hooks: Any = None,
        bash: Any = None,
        repository_subagents: bool = False,
        compact_over: int | None = None,
        deferred: bool = True,
        extra_repository: bool = False,
        networked: bool = False,
        docker: bool = False,
        claude: str = "",
        scope: Scope = Scope.GLOBAL,
        requests: tuple[str, ...] | None = None,
        unsigned: str | None = None,
        message_id: str | None = None,
        ahead: Sequence[HumanMessage] = (),
        before: Callable[[Pregel], Any] | None = None,
        live: list[BaseEvent] | None = None,
    ) -> list[ModelCall]:
        """Run one turn, on the direct Anthropic model ``claude`` if given, and return its model calls.

        ``skills`` are the ones in its workspace. ``person`` is whom it acts for, with the tools of their own MCP
        servers in ``own_mcp``, by description, and ``plugins``, whose hooks the runner ``hooks`` runs. ``bash`` runs
        the agent's commands, and ``repository_subagents`` loads those of the repository. More than
        ``compact_over`` messages make it compact all but the last. ``unsigned`` is ``prompt`` without its senders,
        and ``ahead`` what the run brings before it. ``live`` gets the events the page is sent while the run works.
        """
        skills = skills or SkillCatalog()
        bundle = SkillBundle(skills)
        shutil.rmtree(self.root / "workspace/skills", ignore_errors=True)
        bundle.extract(self.root / "workspace/skills")
        handle = make_repo_handle("group/repo", current_ref=branch, workspace_path="/workspace/repo")
        handle.client.git_platform = self.platform
        handle.repository.html_url = "https://git.example.com/group/repo"
        handle.config.context_file_name = "AGENTS.md"
        spec = sandbox_spec(egress=EgressConfigRequest() if networked else None, docker=docker)
        ctx = RuntimeCtx(
            bot_username="daiv",
            repos=(handle, make_repo_handle("group/lib")) if extra_repository else (handle,),
            sandbox=spec,
            scope=scope,
            issue=issue,
            acting_user_id=person,
            run_id=run_id,
            skills=skills,
            requests=requests,
            message_ids=frozenset([message_id] if message_id else ()),
            plugins=(*plugins, *unplaced_plugins),
        )
        workspace = FakeWorkspace(
            backend=CompositeBackend(
                default=FilesystemBackend(root_dir=self.root, virtual_mode=True), routes={}, artifacts_root="/workspace"
            ),
            bash=bash or MagicMock(),
            session=SimpleNamespace(session_id=None, spec=spec),
            hooks=hooks,
            fs_permissions=PLUGIN_ROOTS_READ_ONLY,
            skills=bundle,
            skills_provisioning_errors=bundle.warnings,
            plugins=SimpleNamespace(placed=tuple(plugins), unplaced=tuple(unplaced_plugins)),
        )
        calls: list[ModelCall] = []
        script = iter(replies)

        def said(reply: AIMessage | Callable[[], AIMessage]) -> AIMessage:
            # A copy, because the model gives its reply an id, and one used twice would replace the first in the thread.
            return reply() if callable(reply) else reply.model_copy()

        def model(**kwargs: Any) -> _RecordingModel:
            # Not a generator: a reply that raises would end it, and the calls after that would get none.
            return _RecordingModel(
                messages=map(said, script), record=calls.append, model_name=claude, disable_streaming=live is not None
            )

        summarization = "automation.agent.middlewares.summarization.compute_summarization_defaults"
        defaults = {"keep": ("messages", 1), "truncate_args_settings": None}
        with (
            patch("automation.agent.graph.get_model", side_effect=model),
            patch(summarization, return_value=defaults | {"trigger": ("messages", compact_over)})
            if compact_over
            else nullcontext(),
            patch("automation.agent.configured_models.get_model", side_effect=model),
            nullcontext()
            if repository_subagents
            else patch("automation.agent.graph.load_custom_subagents", AsyncMock(return_value=[])),
            patch("automation.agent.middlewares.sandbox.site_settings", sandbox_api_key="key"),
            patch(
                "automation.agent.middlewares.memory.RepositoryMemoryMiddleware._load_content",
                AsyncMock(return_value=memory),
            ),
            patch("automation.agent.middlewares.git.aopen_branch_merge_request", AsyncMock(return_value=merge_request)),
            patch("django.utils.timezone.localdate", side_effect=lambda: self.today),
            patch.object(deferred_settings, "ENABLED", deferred),
            patch("automation.agent.middlewares.deferred_tools.inline_format", return_value=self.inline),
        ):
            agent = await create_daiv_agent(
                settings=agent_settings(site=site_snapshot(web_search_enabled=True, web_fetch_enabled=True)),
                ctx=ctx,
                workspace=workspace,
                artifact_store=FakeArtifactStore(),
                checkpointer=self.saver,
                mcp_tools=[
                    *(mcp_tool(tool) if isinstance(tool, str) else tool for tool in mcp),
                    *(
                        mcp_tool(name, description=description, personal=True)
                        for name, description in (own_mcp or {}).items()
                    ),
                ],
                ask_user_enabled=ask,
                auto_commit_changes=False,
                session_links=SessionLinks(detail=LINK, merge_request=LINK),
            )
            if before is not None:
                await before(agent)
            message = request_message(prompt, unsigned=prompt if unsigned is None else unsigned, message_id=message_id)
            try:
                if live is None:
                    await agent.ainvoke({"messages": [*ahead, message]}, self.config, context=ctx)
                else:
                    live += await self._events(agent, {"messages": [*ahead, message]}, ctx)
            finally:
                self.state = (await agent.aget_state(self.config)).values
        return calls

    async def _events(self, agent: Pregel, graph_input: dict[str, Any], ctx: RuntimeCtx) -> list[BaseEvent]:
        agui = RuntimeContextLangGraphAGUIAgent(
            name="DAIV",
            description="d",
            graph=cast("Any", agent),
            config=self.config,
            runtime_context=ctx,
            graph_input=graph_input,
        )
        fields: dict[str, Any] = {"state": {}, "messages": [], "tools": [], "context": [], "forwarded_props": {}}
        stream = agui.run(RunAgentInput(thread_id="t", run_id="r", **fields))
        return [event async for event in SubagentEventFilter().apply(stream) if event is not None]
