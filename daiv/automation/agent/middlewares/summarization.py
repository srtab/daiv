from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from deepagents.middleware import SummarizationMiddleware
from deepagents.middleware.summarization import (
    _cutoff_message_id,
    _resolve_cutoff_index,
    compute_summarization_defaults,
)
from langchain_core.messages.utils import count_tokens_approximately

from automation.agent.usage_tracking import chat_model_name, resolve_window_by_name

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from deepagents.backends import BackendProtocol
    from deepagents.middleware.summarization import SummarizationEvent
    from langchain.chat_models import BaseChatModel
    from langchain_core.messages import AnyMessage

COMPACTION_WINDOW_FRACTION = 0.85
MAX_IMAGES_BEFORE_COMPACTION = 90
SCREENSHOT_TOKENS = 1600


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

    The instance reports deepagents' own ``SummarizationMiddleware`` name, so passing it to
    ``create_deep_agent`` replaces the default one in place.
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

    return SummarizationMiddleware(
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
    event: SummarizationEvent, messages: Sequence[AnyMessage], removed: Collection[str | None]
) -> SummarizationEvent:
    """The compaction ``event`` of a thread of ``messages`` once those with an id in ``removed`` are deleted. Its
    positions would otherwise count them, and hide as many messages from the model when it cut at one of them."""
    cutoff = _resolve_cutoff_index(list(messages), event)
    left = [message for message in messages if message.id not in removed]

    def moved(index: int) -> int:
        return index - sum(message.id in removed for message in messages[:index])

    cut = event.copy()
    cut["cutoff_index"] = moved(cutoff)
    cut["cutoff_message_id"] = _cutoff_message_id(left, cut["cutoff_index"])
    if "created_at_index" in event:
        cut["created_at_index"] = moved(event["created_at_index"])
    return cut
