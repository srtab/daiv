from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

from deepagents.middleware.memory import MemoryMiddleware
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import SystemMessage

from automation.agent.constants import AGENTS_MEMORY_PATH

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from deepagents.backends import BackendProtocol
    from langchain_core.messages.content import ContentBlock

logger = logging.getLogger("daiv.agent")


class AgentsMemoryMiddleware(MemoryMiddleware):
    """deepagents' memory, with ``session_prompt`` as the last block of the system prompt.

    ``session_prompt`` is the text that differs in every session. Nothing appends to the system prompt after this
    slot, so all that sessions on a repository share stays ahead of it, and it sits past the cache breakpoint the
    base class puts on the instruction files. Takes deepagents' own slot by name.
    """

    def __init__(self, *, session_prompt: str | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._session_prompt = session_prompt

    @property
    def name(self) -> str:
        return MemoryMiddleware.__name__

    def modify_request(self, request: ModelRequest) -> ModelRequest:
        request = super().modify_request(request)
        if self._session_prompt is None:
            return request
        shared = request.system_message.content_blocks if request.system_message else []
        block = cast("ContentBlock", {"type": "text", "text": f"\n\n{self._session_prompt}"})
        return request.override(system_message=SystemMessage(content_blocks=[*shared, block]))


def build_agents_memory_middleware(
    backend: BackendProtocol,
    repo_root: str,
    context_file_name: str | None,
    system_prompt: str,
    *,
    session_prompt: str | None = None,
) -> AgentsMemoryMiddleware:
    """Load the repository's agent instruction files into the system prompt, wrapped in ``system_prompt``, and end it
    with ``session_prompt``.

    Sources are the configured context file (skipped when ``.daiv.yml`` sets it to ``null``) and
    ``AGENTS_MEMORY_PATH``. The instance keeps deepagents' ``MemoryMiddleware`` name, so passing it to
    ``create_deep_agent`` alongside ``memory=`` replaces the default one in place.
    """
    return AgentsMemoryMiddleware(
        backend=backend,
        sources=[f"{repo_root}/{name}" for name in (context_file_name, AGENTS_MEMORY_PATH) if name],
        add_cache_control=True,
        system_prompt=system_prompt,
        session_prompt=session_prompt,
    )


MEMORY_SECTION_HEADER = (
    "# Learned repository memory (auto-generated from past runs; may be stale — verify before relying on it)"
)


class _Unloaded:
    """Sentinel: memory not fetched yet (distinguishes from '' = fetched, empty)."""


class RepositoryMemoryMiddleware(AgentMiddleware):
    """Append the consolidated repository memory document to the system prompt.

    Injection happens via the prompt — NOT a workdir file — because GitMiddleware
    auto-commits filesystem changes and a materialized memory file would pollute
    commits. The ``RepositoryMemory`` row is loaded once per middleware instance
    (one instance per agent run) and the middleware silently no-ops when the
    feature is disabled, no memory exists, or the lookup fails: memory must never
    block or fail a run. ``enabled`` is the run's resolved memory switch (per-repo
    and site-wide), fixed for the run.

    Registered after ``dynamic_daiv_system_prompt`` in ``create_daiv_agent`` so it
    sees (and appends to) the fully composed system prompt.
    """

    def __init__(self, *, enabled: bool) -> None:
        super().__init__()
        self.enabled = enabled
        self._content: str | type[_Unloaded] = _Unloaded

    async def _load_content(self, repo_id: str) -> str:
        from memory.models import RepositoryMemory

        if self._content is _Unloaded:
            try:
                memory = await RepositoryMemory.objects.filter(repo_id=repo_id).afirst()
                self._content = memory.content.strip() if memory else ""
            except Exception:
                logger.exception("RepositoryMemoryMiddleware: failed to load memory for repo %s", repo_id)
                self._content = ""
        return cast("str", self._content)

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        if not self.enabled:
            return await handler(request)

        content = await self._load_content(request.runtime.context.repository.slug)
        if not content:
            return await handler(request)

        request = request.override(system_prompt=f"{request.system_prompt}\n\n{MEMORY_SECTION_HEADER}\n{content}")
        return await handler(request)
