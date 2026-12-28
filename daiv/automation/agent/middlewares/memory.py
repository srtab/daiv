from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from deepagents.middleware._utils import append_to_system_message
from deepagents.middleware.memory import MemoryMiddleware
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse

from automation.agent.constants import AGENTS_MEMORY_PATH
from automation.agent.sent_prompt import Fact, LinesFact

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from deepagents.backends import BackendProtocol
    from deepagents.middleware.memory import MemoryState
    from langchain.agents.middleware.types import ModelCallResult
    from langchain_core.runnables import RunnableConfig
    from langgraph.runtime import Runtime

    from automation.agent.context import RuntimeCtx
    from automation.agent.middlewares.stable_prompt import StablePromptMiddleware

logger = logging.getLogger("daiv.agent")


class AgentsMemoryMiddleware(MemoryMiddleware):
    """Load the repository's agent instruction files into the system prompt, wrapped in ``system_prompt``, and end it
    with ``session_prompt``.

    Sources are the configured context file (skipped when ``.daiv.yml`` sets it to ``null``) and
    ``AGENTS_MEMORY_PATH``. It keeps deepagents' ``MemoryMiddleware`` name, so passing it to ``create_deep_agent``
    alongside ``memory=`` replaces the default one in place.

    ``session_prompt`` is the text that differs in every session. Nothing appends to the system prompt after this
    slot, so all that sessions on a repository share stays ahead of it, and it sits past the cache breakpoint on the
    instruction files. For the same reason ``stable_prompt``, when given, sends the request from here, and it withdraws
    what the run may not be shown in this slot's ``abefore_agent``, which runs once the skills are loaded.
    """

    def __init__(
        self,
        backend: BackendProtocol,
        repo_root: str,
        context_file_name: str | None,
        system_prompt: str,
        *,
        session_prompt: str | None = None,
        stable_prompt: StablePromptMiddleware | None = None,
    ) -> None:
        super().__init__(
            backend=backend,
            sources=[f"{repo_root}/{name}" for name in (context_file_name, AGENTS_MEMORY_PATH) if name],
            add_cache_control=True,
            system_prompt=system_prompt,
        )
        self._session_prompt = session_prompt
        self._stable_prompt = stable_prompt

    @property
    def name(self) -> str:
        return MemoryMiddleware.__name__

    def modify_request(self, request: ModelRequest) -> ModelRequest:
        request = super().modify_request(request)
        if self._session_prompt is None:
            return request
        return request.override(system_message=append_to_system_message(request.system_message, self._session_prompt))

    async def abefore_agent(
        self, state: MemoryState, runtime: Runtime[RuntimeCtx], config: RunnableConfig
    ) -> dict[str, Any] | None:  # ty: ignore[incompatible-method-override]
        update: dict[str, Any] = {**(await super().abefore_agent(state, runtime, config) or {})}  # ty: ignore[invalid-argument-type]
        if self._stable_prompt is not None:
            update |= self._stable_prompt.withdrawal(state, runtime.context.acting_user_id)
        return update or None

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:  # ty: ignore[incompatible-method-override]
        if self._stable_prompt is None:
            return await super().awrap_model_call(request, handler)
        return await self._stable_prompt.send(self.modify_request(request), handler)

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        instructions = self._format_agent_memory(request.state.get("memory_contents") or {}, "{agent_memory}")
        guarded = self.system_prompt.format(agent_memory=instructions)  # ty: ignore[missing-union-attribute]
        facts = [
            Fact(
                key="instructions",
                value=instructions,
                statement=f"The repository's instruction files changed. They now read:\n\n{guarded}",
            )
        ]
        if self._session_prompt is not None:
            facts.append(Fact(key="session_link", value=self._session_prompt, statement=self._session_prompt))
        return facts


_MEMORY_CAVEAT = "(auto-generated from past runs; may be stale — verify before relying on it)"
MEMORY_SECTION_HEADER = f"# Learned repository memory {_MEMORY_CAVEAT}"


class RepositoryMemoryMiddleware(AgentMiddleware):
    """Append the consolidated repository memory document to the system prompt.

    Injection happens via the prompt — NOT a workdir file — because GitMiddleware
    auto-commits filesystem changes and a materialized memory file would pollute
    commits. The ``RepositoryMemory`` row is loaded once per middleware instance
    (one instance per agent run) and the middleware silently no-ops when the
    feature is disabled, no memory exists, or the lookup fails: memory must never
    block or fail a run. ``enabled`` is the run's resolved memory switch (per-repo
    and site-wide), fixed for the run.

    Registered after ``DAIVSystemPromptMiddleware`` in ``create_daiv_agent`` so it
    sees (and appends to) the fully composed system prompt.
    """

    def __init__(self, *, enabled: bool) -> None:
        super().__init__()
        self.enabled = enabled
        self._loaded = False
        self._content: str | None = None

    async def _load_content(self, repo_id: str) -> str | None:
        """The repository's memory, empty when it has none and ``None`` when the lookup failed."""
        from memory.models import RepositoryMemory

        if not self._loaded:
            self._loaded = True
            try:
                memory = await RepositoryMemory.objects.filter(repo_id=repo_id).afirst()
                self._content = memory.content.strip() if memory else ""
            except Exception:
                logger.exception("RepositoryMemoryMiddleware: failed to load memory for repo %s", repo_id)
        return self._content

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        if not self.enabled:
            return await handler(request)

        content = await self._load_content(request.runtime.context.repository.slug)  # ty: ignore[missing-attribute]
        if not content:
            return await handler(request)

        request = request.override(system_prompt=f"{request.system_prompt}\n\n{MEMORY_SECTION_HEADER}\n{content}")
        return await handler(request)

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        content = await self._load_content(request.runtime.context.repository.slug) if self.enabled else ""  # ty: ignore[missing-attribute]
        if content is None:
            return []
        statement = f"The learned repository memory {_MEMORY_CAVEAT}"
        return [LinesFact(key="repository_memory", value=content, statement=statement)]
