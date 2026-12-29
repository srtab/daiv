from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from deepagents.backends.utils import sanitize_tool_call_id
from deepagents.middleware import SummarizationMiddleware, _overflow_clip
from deepagents.middleware._message_eviction import _build_evicted_content
from deepagents.middleware.summarization import _resolve_cutoff_index, compute_summarization_defaults
from langchain_core.messages.utils import count_tokens_approximately

from automation.agent.constants import SKILL_RESULTS_PATH
from automation.agent.memory_marks import is_left_out_of_memory
from automation.agent.synthetic import CHANGED_FACTS_KIND, synthetic_kind
from automation.agent.tool_media import MEDIA_BLOCK_TYPES, ToolContent
from automation.agent.usage_tracking import chat_model_name, resolve_window_by_name

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from deepagents.backends import BackendProtocol
    from deepagents.middleware.summarization import SummarizationEvent
    from langchain.chat_models import BaseChatModel
    from langchain_core.messages import AnyMessage, ToolMessage

COMPACTION_WINDOW_FRACTION = 0.85
MAX_IMAGES_BEFORE_COMPACTION = 90
SCREENSHOT_TOKENS = 1600
SKILL_TEXT_LEFT_OUT = "[Not saved here: it may hold a skill's text.]"
SKILL_MEDIA_LEFT_OUT = "[Not saved here: it may be a skill's file.]"


_save_result = _overflow_clip._aoffload_tool_message_content


async def _save_result_by_mark(
    message: ToolMessage, content: str, backend: BackendProtocol, prefix: str
) -> ToolMessage | None:
    """Save a result of a call the model rejected as too long, one marked as holding a skill in the folder that
    ``DAIVFilesystemMiddleware`` saves those in. One saved there before keeps only the line that names its file.
    ``None`` keeps the message as it is."""
    if not is_left_out_of_memory(message):
        return await _save_result(message, content, backend, prefix)
    if (note := _saved_note(message, content)) is None:
        return await _save_result(message, content, backend, SKILL_RESULTS_PATH)
    # Never written again: on a disk run, the note would replace the full result.
    if len(note) >= len(content):
        return None
    return message.model_copy(update={"content": _build_evicted_content(message, note)})


def _saved_note(message: ToolMessage, content: str) -> str | None:
    """The line of ``content`` that says the result is saved in the skills' folder, or ``None`` when it is not."""
    path = f"{SKILL_RESULTS_PATH}/{sanitize_tool_call_id(message.tool_call_id)}"
    first = content.partition("\n")[0]
    return first if first.startswith("Tool result too large") and first.endswith(f" {path}") else None


# Upstream takes one folder for all the results of a call, and its middleware has no hook for a single one.
_overflow_clip._aoffload_tool_message_content = _save_result_by_mark  # ty: ignore[invalid-assignment]


class SharedHistoryMiddleware(SummarizationMiddleware):
    """deepagents' summarization, whose saved history is fit for whoever continues the session: it leaves out the
    reminders about changed facts, and the text and media of messages marked as holding a skill's (``memory_marks``).

    A later run of the session can read that file, and a reminder may name the skills and MCP tools of the person who
    ran the one before. ``StablePromptMiddleware`` announces again the facts that still differ. The summary call keeps
    the reminders: it repeats the agent's own request, and without them it would miss the prompt cache.
    """

    @property
    def name(self) -> str:
        """deepagents' own name, by which ``create_deep_agent`` replaces its default instance with this one."""
        return SummarizationMiddleware.serialized_name

    def _filter_summary_messages(self, messages: list[AnyMessage]) -> list[AnyMessage]:
        kept = super()._filter_summary_messages(messages)
        return [
            message.model_copy(update={"content": SKILL_TEXT_LEFT_OUT}) if is_left_out_of_memory(message) else message
            for message in kept
            if synthetic_kind(message) != CHANGED_FACTS_KIND
        ]

    async def _aoffload_inline_media(
        self, backend: BackendProtocol, messages: list[AnyMessage]
    ) -> tuple[list[AnyMessage], int]:
        return await super()._aoffload_inline_media(backend, [self._without_skill_media(m) for m in messages])

    @staticmethod
    def _without_skill_media(message: AnyMessage) -> AnyMessage:
        if not is_left_out_of_memory(message) or not ToolContent(message).media_blocks:
            return message
        left_out = {"type": "text", "text": SKILL_MEDIA_LEFT_OUT}
        blocks = [left_out if block["type"] in MEDIA_BLOCK_TYPES else block for block in message.content_blocks]
        return message.model_copy(update={"content": blocks})


def build_summarization_middleware(model: BaseChatModel, backend: BackendProtocol) -> SummarizationMiddleware:
    """deepagents' summarization, without tool-argument truncation whenever the model's context window is known.

    Truncation clips large tool-call arguments in messages already sent, one message at a time as each
    ages out of its keep window, so the request changes behind the newest turn on many calls: every
    change restarts the prompt cache from there, and Claude models that bind thinking blocks to the
    exact history reject or drop them. With the window known, compaction is set to fire before the
    window fills and truncation is turned off, so history only changes when compaction runs.

    deepagents reads the window from the model's profile only, which OpenRouter models lack; for those
    the window comes from DAIV's model catalog, and compaction moves from the fixed token trigger to
    ``COMPACTION_WINDOW_FRACTION`` of the window (deepagents' own point for profiled models) when that
    is lower. A model whose window is unknown keeps deepagents' defaults, truncation included, since
    truncation is then what holds off an overflow.

    Images are counted so that compaction runs before the conversation holds ``MAX_IMAGES_BEFORE_COMPACTION`` of
    them: Anthropic accepts at most 100 images in a request to a 200k-token model, and a 1M-token window would
    otherwise fill with hundreds of screenshots, past its 128 MB request limit, before the token trigger. An image
    counts at least ``SCREENSHOT_TOKENS``, near what a screenshot costs, rather than langchain's 85. The count decides
    only when compaction runs and how much it keeps, never what a request holds, so the prompt cache is unaffected.

    Passing the instance to ``create_deep_agent`` replaces the default one in place.
    """
    defaults = compute_summarization_defaults(model)
    trigger = defaults["trigger"]
    truncate_args_settings = defaults["truncate_args_settings"]
    if trigger[0] == "fraction":
        truncate_args_settings = None
    elif window := _window_by_name(model):
        trigger = ("tokens", min(trigger[1], int(window * COMPACTION_WINDOW_FRACTION)))
        truncate_args_settings = None

    profile_window = (model.profile or {}).get("max_input_tokens") or 0
    trigger_tokens = trigger[1] if trigger[0] == "tokens" else int(profile_window * trigger[1])
    tokens_per_image = max(SCREENSHOT_TOKENS, int(trigger_tokens // MAX_IMAGES_BEFORE_COMPACTION))

    return SharedHistoryMiddleware(
        model=model,
        backend=backend,
        trigger=trigger,
        keep=defaults["keep"],
        trim_tokens_to_summarize=None,
        truncate_args_settings=truncate_args_settings,
        token_counter=partial(count_tokens_approximately, tokens_per_image=tokens_per_image),
    )


def _window_by_name(model: BaseChatModel) -> int | None:
    """The context window DAIV's model catalog lists for ``model``, or ``None`` when it lists none."""
    if not (name := chat_model_name(model)):
        return None
    resolved = resolve_window_by_name(name)
    return resolved.tokens if resolved else None


def event_without(
    event: SummarizationEvent, messages: Sequence[AnyMessage], removed: Collection[str]
) -> SummarizationEvent:
    """The compaction ``event`` of a thread of ``messages`` once those with an id in ``removed`` are deleted. Its
    positions would otherwise count them, and hide as many messages from the model when it cut at one of them."""
    cutoff = _resolve_cutoff_index(list(messages), event)

    def moved(index: int) -> int:
        return index - sum(message.id in removed for message in messages[:index])

    cut = event.copy()
    cut["cutoff_index"] = moved(cutoff)
    cut["cutoff_message_id"] = next((m.id for m in messages[cutoff:] if m.id not in removed), None)
    if "created_at_index" in event:
        # The stored positions are off by as many messages as expired since, which the id lookup corrected.
        cut["created_at_index"] = moved(event["created_at_index"] + cutoff - event["cutoff_index"])
    return cut
