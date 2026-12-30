"""The agent → chat signalling channel: events the agent emits for the transport to translate.

Each event's wire shape is defined here alone, so the two ends cannot drift: every consumer
degrades a payload it cannot read to "no frames" (or "no update") rather than raising, so a key
renamed on one side alone fails silently — empty turns for the assistant message, a frozen meter
for context usage. The consumer half lives with each event: Python (``sessions.live.agui``,
parsing through this module) for the assistant message, JS (``chat-stream.js``, whose node test
drives the handler with payloads built here) for the context meter and the publish result, which
is also kept per run, for every repository, by :func:`record_publish_result`.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, NamedTuple

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tracers.context import register_configure_hook

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from uuid import UUID

    from automation.agent.git_state import RepoPublish
    from automation.agent.publishers import PublishOutcome
    from automation.agent.usage_tracking import ResolvedWindow
    from codebase.base import MergeRequest, MergeRequestDiffStats

# Custom LangGraph event carrying an assistant message the agent produced *without* a model call
# (a slash command reply, a loop-breaker stop). Ignored by the webhook and MCP transports.
ASSISTANT_MESSAGE_EVENT = "daiv_assistant_message"


class AssistantMessage(NamedTuple):
    """The payload of an :data:`ASSISTANT_MESSAGE_EVENT`, parsed."""

    message_id: str
    content: str


def assistant_message_payload(message_id: str, content: str) -> dict[str, str]:
    """Build the wire payload for :data:`ASSISTANT_MESSAGE_EVENT`."""
    return {"message_id": message_id, "message": content}


def parse_assistant_message(data: Any) -> AssistantMessage | None:
    """Read an :data:`ASSISTANT_MESSAGE_EVENT` payload, or ``None`` if it is not well-formed.

    Anything malformed is a bug on the producing side, never user input, so the caller drops the
    event instead of emitting frames a client could not close.
    """
    if not isinstance(data, dict):
        return None
    message_id, content = data.get("message_id"), data.get("message")
    if not isinstance(message_id, str) or not isinstance(content, str):
        return None
    return AssistantMessage(message_id=message_id, content=content)


# Custom LangGraph event carrying the last main-model call's usage, for the chat's context
# meter. Ignored by the webhook and MCP transports, like ASSISTANT_MESSAGE_EVENT.
CONTEXT_USAGE_EVENT = "daiv_context_usage"


_SERVICE_TIERS = ("priority", "flex")


def _tiered(key: str) -> tuple[str, ...]:
    return (key, *(f"{tier}_{key}" for tier in _SERVICE_TIERS))


def input_detail_tokens(usage_metadata: Mapping[str, Any], key: str) -> int:
    """``input_token_details[key]``, plus the ``priority_``/``flex_`` variants langchain-openai writes instead
    when the response reports that ``service_tier`` (OpenRouter does for its "fast" endpoints)."""
    details = usage_metadata.get("input_token_details") or {}
    return sum(details.get(name) or 0 for name in _tiered(key))


def output_detail_tokens(usage_metadata: Mapping[str, Any], key: str) -> int:
    """``output_token_details[key]`` with its service-tier variants, as :func:`input_detail_tokens` reads input."""
    details = usage_metadata.get("output_token_details") or {}
    return sum(details.get(name) or 0 for name in _tiered(key))


def reports_input_detail(usage_metadata: Mapping[str, Any], key: str) -> bool:
    """Whether the response reported ``input_token_details[key]`` in any service tier, zero included."""
    details = usage_metadata.get("input_token_details") or {}
    return any(name in details for name in _tiered(key))


def context_usage_payload(*, model: str, usage: Mapping[str, Any], window: ResolvedWindow | None) -> dict[str, Any]:
    """Build the wire payload for :data:`CONTEXT_USAGE_EVENT` from a message's ``usage_metadata``.

    Takes the raw mapping so the token-key knowledge — including where providers bury the
    cache-read count — lives here once, shared by the live middleware and the hydration seed.

    Deliberately no parse half: this payload has no Python consumer — ``ag_ui_langgraph``
    forwards it to the browser as an untranslated ``CustomEvent``, so the other half of the
    contract is JavaScript (``chat-stream.js``), whose node test drives the handler with a
    payload built here rather than a hand-written fixture.
    """
    input_tokens = usage.get("input_tokens", 0)
    output_tokens = usage.get("output_tokens", 0)
    return {
        # Diagnostic only — the browser normalizes it away. Kept as the one observable that the
        # streamed-duplication repair ran before the window was resolved from this same name.
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": input_detail_tokens(usage, "cache_read"),
        "used_tokens": input_tokens + output_tokens,
        "window_tokens": window.tokens if window else None,
    }


HOLD_RESULT_EVENT = "daiv_hold_tool_result"


def hold_result_payload(tool_call_id: str) -> dict[str, str]:
    """Build the payload of a :data:`HOLD_RESULT_EVENT`."""
    return {"tool_call_id": tool_call_id}


def parse_hold_result(data: Any) -> str | None:
    """The call a :data:`HOLD_RESULT_EVENT` payload names, or ``None`` if it is not well-formed."""
    call_id = data.get("tool_call_id") if isinstance(data, dict) else None
    return call_id if isinstance(call_id, str) else None


PUBLISH_RESULT_EVENT = "daiv_publish_result"
TOOL_MEDIA_EVENT = "daiv_tool_media"


def publish_result_payload(
    *,
    status: str,
    repository: str = "",
    sibling: bool = False,
    merge_request: MergeRequest | None = None,
    diff_stats: MergeRequestDiffStats | None = None,
    error_kind: str | None = None,
    pushed_sha: str | None = None,
) -> dict[str, Any]:
    """Build the wire payload for :data:`PUBLISH_RESULT_EVENT`; values that do not apply are ``None``."""
    return {
        "status": status,
        "pushed_sha": pushed_sha or None,
        "repository": repository,
        "sibling": sibling,
        "merge_request_title": merge_request.title if merge_request else None,
        "merge_request_iid": merge_request.merge_request_id if merge_request else None,
        "merge_request_web_url": merge_request.web_url if merge_request else None,
        "files_changed": diff_stats.files_changed if diff_stats else None,
        "lines_added": diff_stats.lines_added if diff_stats else None,
        "lines_removed": diff_stats.lines_removed if diff_stats else None,
        "error_kind": error_kind,
    }


def published_outcome_payload(
    outcome: PublishOutcome | RepoPublish, *, repository: str = "", sibling: bool = False
) -> dict[str, Any]:
    """The :func:`publish_result_payload` of a publish that pushed ``outcome``."""
    if outcome.merge_request is None:
        return publish_result_payload(
            status="pushed",
            repository=repository,
            sibling=sibling,
            diff_stats=outcome.diff_stats,
            error_kind="mr_pending",
            pushed_sha=outcome.pushed_sha,
        )
    return publish_result_payload(
        status="opened" if outcome.created_merge_request else "pushed",
        repository=repository,
        sibling=sibling,
        merge_request=outcome.merge_request,
        diff_stats=outcome.diff_stats,
        pushed_sha=outcome.pushed_sha,
    )


def repo_publish_payload(publish: RepoPublish) -> dict[str, Any] | None:
    """The sibling :func:`publish_result_payload` of an extra repository's publish, or ``None`` when it has nothing
    to report."""
    if publish.error:
        return publish_result_payload(
            status="not_published" if publish.error_kind == "conflicts" else "failed",
            repository=publish.repo_id,
            sibling=True,
            error_kind=publish.error_kind or "unknown",
        )
    if not publish.published:
        return None
    return published_outcome_payload(publish, repository=publish.repo_id, sibling=True)


class PublishResultRecorder(BaseCallbackHandler):
    """Keeps the last :data:`PUBLISH_RESULT_EVENT` payload of the main repository (``payload``) and of each extra
    repository (``siblings``, by repository) dispatched in the active recording block."""

    run_inline = True
    # Custom events only: an unhandled chat-model start makes langchain stringify the whole prompt per call.
    ignore_llm = ignore_chat_model = ignore_chain = ignore_agent = ignore_retriever = ignore_retry = True

    def __init__(self) -> None:
        self.payload: dict[str, Any] | None = None
        self.siblings: dict[str, dict[str, Any]] = {}

    def record(self, payload: dict[str, Any]) -> None:
        if payload.get("sibling"):
            self.siblings[payload.get("repository") or ""] = payload
        else:
            self.payload = payload

    def on_custom_event(
        self,
        name: str,
        data: Any,
        *,
        run_id: UUID,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if name == PUBLISH_RESULT_EVENT and isinstance(data, dict):
            self.record(data)


# Once, at import: a hook registered per block would pile up in langchain's module-level hook list.
_publish_result_recorder: ContextVar[PublishResultRecorder | None] = ContextVar(
    "daiv_publish_result_recorder", default=None
)
register_configure_hook(_publish_result_recorder, inheritable=True)


@contextmanager
def record_publish_result() -> Generator[PublishResultRecorder]:
    """Record the publish results dispatched by every runnable invoked inside the block, so a caller reads what this
    run published rather than a checkpoint that can still hold the previous run's."""
    recorder = PublishResultRecorder()
    token = _publish_result_recorder.set(recorder)
    try:
        yield recorder
    finally:
        _publish_result_recorder.reset(token)
