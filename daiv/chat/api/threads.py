from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.db import transaction

from asgiref.sync import sync_to_async
from sessions.models import Session, SessionOrigin
from sessions.multi_repo import create_extra_repos
from sessions.tasks import generate_title_task
from sessions.titling import heuristic_title

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ag_ui.core import RunAgentInput
    from sandbox_envs.models import SandboxEnvironment
    from sessions.services import RepoTarget

    from accounts.models import User

logger = logging.getLogger("daiv.chat")


def _is_user_message(m) -> bool:
    """Whether ``m`` is a human/user message. ag_ui messages carry ``role`` ("user");
    LangChain checkpoint messages carry ``type`` ("human") — accept either."""
    return (getattr(m, "role", None) or getattr(m, "type", "") or "").lower() in ("user", "human")


def _extract_first_user_message(input_data: RunAgentInput) -> str:
    """Return the first non-empty content from a human/user role message."""
    for m in input_data.messages:
        content = getattr(m, "content", "")
        if _is_user_message(m) and isinstance(content, str) and content.strip():
            return content
    return ""


def _last_user_message(input_data: RunAgentInput):
    """Return the most recent human/user message object — the turn this run starts — or None."""
    for m in reversed(input_data.messages):
        if _is_user_message(m):
            return m
    return None


def _extract_last_user_message_id(input_data: RunAgentInput) -> str:
    """Return the id of the most recent human/user message — the turn this run starts.

    Preserved through ag_ui into the checkpoint HumanMessage.id, so it correlates a
    Run with its transcript turn (see ``sessions.transcript.annotate_transcript``).
    """
    m = _last_user_message(input_data)
    return str(getattr(m, "id", "") or "") if m is not None else ""


def _extract_last_user_message(input_data: RunAgentInput) -> str:
    """Return the content of the most recent human/user message — the prompt that started
    *this* run.

    Distinct from ``_extract_first_user_message`` (the thread opener, used for the session
    title): on a follow-up turn the two differ, and ``Run.prompt`` must be this run's own
    message so ``sessions.transcript`` recovers the right text for a pre-checkpoint failure.
    Pairs with ``_extract_last_user_message_id`` — both resolve the same message.
    """
    m = _last_user_message(input_data)
    content = getattr(m, "content", "") if m is not None else ""
    return content if isinstance(content, str) else ""


class ChatSessionService:
    @staticmethod
    async def get_or_create_for_user(
        *,
        user: User,
        thread_id: str,
        repo_id: str,
        ref: str,
        input_data: RunAgentInput,
        sandbox_environment: SandboxEnvironment | None = None,
        agent_model: str = "",
        agent_thinking_level: str = "",
        mcp_overrides: dict | None = None,
        plugin_overrides: dict | None = None,
        extra_repos: Sequence[RepoTarget] = (),
    ) -> tuple[Session, bool]:
        """First sight of ``thread_id`` creates a chat-origin ``Session`` under ``user``;
        later calls return the existing row regardless of owner. Caller must enforce
        ownership.

        ``agent_model`` and ``agent_thinking_level`` are pinned at session creation: they're
        written to ``defaults`` so the first turn fixes the override and subsequent turns
        ignore client-supplied values (same lock semantics as ``sandbox_environment``).
        ``mcp_overrides`` and ``plugin_overrides`` are written there too, but later turns may
        change them (:meth:`set_tools_selection`). The boolean return flag lets callers detect the
        existing-session case and reject a client that tries to change the override
        after the first turn — see ``chat.api.views.create_chat_completion``.

        ``extra_repos`` are the session's repositories after the main one, each with its resolved
        environment; they are stored only when the session is created, in the same transaction.
        """
        first_message = _extract_first_user_message(input_data)
        defaults = {
            "origin": SessionOrigin.CHAT,
            "user": user,
            "repo_id": repo_id,
            "ref": ref,
            "title": heuristic_title(first_message),
            "agent_model": agent_model,
            "agent_thinking_level": agent_thinking_level,
            "mcp_overrides": mcp_overrides or {},
            "plugin_overrides": plugin_overrides or {},
        }
        if sandbox_environment is not None:
            defaults["sandbox_environment"] = sandbox_environment

        def _create_with_extras() -> tuple[Session, bool]:
            with transaction.atomic():
                session, created = Session.objects.get_or_create(thread_id=thread_id, defaults=defaults)
                if created:
                    create_extra_repos(session, extra_repos)
            return session, created

        if extra_repos:
            session, created = await sync_to_async(_create_with_extras)()
        else:
            session, created = await Session.objects.aget_or_create(thread_id=thread_id, defaults=defaults)
        if created and first_message:
            try:
                await generate_title_task.aenqueue(pk=session.thread_id, prompt=first_message, repo_id=repo_id, ref=ref)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to enqueue title task for session %s", session.thread_id)
        return session, created

    @staticmethod
    async def set_tools_selection(thread_id: str, **overrides: dict) -> None:
        """Store the composer's Tools selection for ``thread_id``, overwriting any previous one: ``mcp_overrides``,
        ``plugin_overrides`` or both.

        Unlike the model and the env this is not pinned on the first turn: the composer can
        retune it per turn, so a reload shows what the last turn actually ran with. Callers
        must only reach this when the client actually sent a selection — an empty dict means
        "the pool defaults", not "no selection sent".
        """
        await Session.objects.filter(thread_id=thread_id).aupdate(**overrides)
