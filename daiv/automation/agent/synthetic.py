"""Messages DAIV adds to a thread on its own, as opposed to ones a person wrote.

They reach the model like any other message of their type. The mark in ``additional_kwargs`` lets transcripts hide
them and lets turn-boundary checks look past them. Kept free of ``langchain`` imports beyond
``langchain_core.messages`` so ``sessions`` and the webhook managers can import it cheaply.
"""

from __future__ import annotations

import uuid
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

SYNTHETIC_KWARG = "daiv_synthetic"
UNSIGNED_KWARG = "daiv_unsigned"
ISSUE_CONTEXT_KIND = "issue_context"
PUBLISH_FAILURES_KIND = "publish_failures"
TOOL_MEDIA_KIND = "tool_media"
CHANGED_FACTS_KIND = "changed_facts"


def synthetic_message(content: str, *, kind: str, message_id: str | None = None) -> HumanMessage:
    """A ``HumanMessage`` marked as DAIV's own.

    Its id is set here, not by the ``add_messages`` reducer, so the copy sent on a model call and the copy
    saved into the thread are the same message. Pass ``message_id`` to make a re-sent message replace its
    earlier copy instead of adding a second one.
    """
    return HumanMessage(content=content, **_synthetic_fields(kind, message_id))


def synthetic_ai_message(content: str, *, kind: str) -> AIMessage:
    """An ``AIMessage`` marked as DAIV's own: it stays in the thread and the run's reply but never streams."""
    return AIMessage(content=content, **_synthetic_fields(kind))


def _synthetic_fields(kind: str, message_id: str | None = None) -> dict[str, Any]:
    return {"id": message_id or str(uuid.uuid4()), "additional_kwargs": {SYNTHETIC_KWARG: kind}}


def synthetic_kind(message: Any) -> str | None:
    """The kind ``message`` was marked with, or ``None`` when it carries no mark."""
    additional_kwargs = getattr(message, "additional_kwargs", None) or {}
    return additional_kwargs.get(SYNTHETIC_KWARG) or None


def is_synthetic(message: Any) -> bool:
    """Whether ``message`` carries the synthetic mark. Dict-shaped checkpoint messages never do."""
    return synthetic_kind(message) is not None


def is_person_message(message: Any) -> bool:
    """Whether ``message`` is a human message a person wrote, rather than one DAIV added."""
    return getattr(message, "type", None) == "human" and not is_synthetic(message)


def request_message(content: str, *, unsigned: str, message_id: str | None = None) -> HumanMessage:
    """A run's request, which holds its words without who sent them, ``unsigned``, when ``content`` says more."""
    kwargs = {UNSIGNED_KWARG: unsigned} if unsigned != content else {}
    return HumanMessage(content=content, id=message_id, additional_kwargs=kwargs)


def unsigned_words(message: HumanMessage) -> str:
    """What ``message`` says, without the lines in which DAIV names who sent it."""
    return message.additional_kwargs.get(UNSIGNED_KWARG, message.text)
