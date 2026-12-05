from __future__ import annotations

import dataclasses
import logging
import math
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from genai_prices import Usage, calc_price, data_snapshot
from genai_prices.types import ModelInfo, TieredPrices
from langchain_core.callbacks.usage import UsageMetadataCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.messages.ai import add_usage
from langchain_core.outputs import ChatGeneration
from langchain_core.tracers.context import register_configure_hook

from automation.agent.events import input_detail_tokens, output_detail_tokens, reports_input_detail
from core.models import ProviderType

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from uuid import UUID

    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.outputs import LLMResult

logger = logging.getLogger("daiv.usage")

REPORTED_COST_KEY = "provider_cost_usd"
PROVIDER_SLUG_METADATA_KEY = "daiv_provider_slug"
PROVIDER_NAME_METADATA_KEY = "daiv_provider_name"


def usd_amount(value: Any) -> float | None:
    """``value`` when it is a finite, non-negative number of dollars, else None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _resolve_mtok_rate(field_mtok: Decimal | TieredPrices | None, total_input_tokens: int) -> Decimal | None:
    """Resolve the per-million-token rate that applies at ``total_input_tokens``.

    Mirrors ``genai_prices.types.calc_mtok_price`` tier selection.
    """
    if field_mtok is None:
        return None
    if isinstance(field_mtok, TieredPrices):
        applicable = field_mtok.base
        for tier in reversed(field_mtok.tiers):
            if total_input_tokens > tier.start:
                applicable = tier.price
                break
        return applicable
    return field_mtok


_MIN_COLLAPSIBLE_UNIT = 4


@lru_cache(maxsize=512)
def collapse_repeated_model_name(model_name: str) -> str:
    """Collapse a model name that a streamed turn reported N times over — see the
    ``automation.agent.chat_models`` module docstring for how it gets that way.

    ``ChatOpenRouter`` prevents it at the source, so this covers what that class cannot: an
    OpenAI-compatible gateway configured as ``provider_type=OPENAI`` (a plain ``ChatOpenAI``),
    and rows and checkpoints written before that fix.

    Only a whole-string repeat of a unit at least ``_MIN_COLLAPSIBLE_UNIT`` long. Two
    *different* names concatenated is the same merge over a mid-stream model switch, and
    halving a short repeat like ``"1.5"`` invents a model nobody ran — which then misses every
    lookup exactly as the doubled name did.
    """
    period = (model_name * 2).find(model_name, 1)
    return model_name[:period] if _MIN_COLLAPSIBLE_UNIT <= period < len(model_name) else model_name


def message_model_name(message: Any) -> str | None:
    """The model that produced ``message``, repaired for streamed duplication.

    The one way DAIV reads a model name off a message: pricing, the context window and the
    hydration seed all key on this value, so a raw ``response_metadata`` read anywhere else is
    the bug coming back. Typed ``Any`` and read through ``getattr`` because the hydration seed
    walks whatever a checkpoint deserialized to.
    """
    name = (getattr(message, "response_metadata", None) or {}).get("model_name")
    return collapse_repeated_model_name(name) if isinstance(name, str) and name else None


def infer_provider_id(model_name: str) -> str | None:
    """OpenRouter model names contain a slash (e.g. "anthropic/claude-sonnet-4.6") and
    need an explicit provider_id to resolve. Shared by the price and window paths so the
    two can never resolve against different providers."""
    return "openrouter" if "/" in model_name else None


class ResolvedWindow(NamedTuple):
    """A resolved context-window size and the tier that produced it."""

    tokens: int
    source: Literal["profile", "genai_prices"]


@lru_cache(maxsize=512)
def resolve_window_by_name(model_name: str) -> ResolvedWindow | None:
    """Tier 2 of :func:`resolve_context_window`, alone, for callers with only a model *name*
    in hand (the hydration seed).

    Cached because it is a pure function of the name — unlike tier 1, which is
    configuration-aware and must never be cached (see the resolver's docstring). A zero
    snapshot window normalizes to ``None`` here, once, rather than at every caller.
    """
    model_info = _list_prices(model_name)
    window = model_info.context_window if model_info is not None else None
    return ResolvedWindow(int(window), "genai_prices") if window else None


def chat_model_name(model: object) -> str:
    """``model``'s name: ChatAnthropic exposes it on ``.model``, ChatOpenAI/ChatOpenRouter on ``.model_name``; "" when
    neither is a str."""
    name = getattr(model, "model_name", None) or getattr(model, "model", None)
    return name if isinstance(name, str) else ""


def resolve_context_window(model: BaseChatModel, model_name: str) -> ResolvedWindow | None:
    """The model's input ceiling, resolved in tiers: profile → genai-prices → None.

    Tier 1 reads the *instance* — ``langchain_anthropic`` raises ``max_input_tokens``
    to 1M when the context-1m beta is configured, which no by-name lookup can see.
    The check is on the value, not the profile: an empty profile (the Google shape)
    falls through rather than resolving.
    """
    profile = getattr(model, "profile", None) or {}
    if max_input := profile.get("max_input_tokens"):
        return ResolvedWindow(int(max_input), "profile")
    if resolved := resolve_window_by_name(model_name):
        return resolved
    logger.debug("No context window resolvable for model %r", model_name)
    return None


def _cache_write_tokens(usage_metadata: Mapping[str, Any]) -> int:
    # langchain-anthropic zeroes ``cache_creation`` whenever it has the per-TTL breakdown
    # and stores the actual counts under the ``ephemeral_*`` keys, so sum all three.
    input_details = usage_metadata.get("input_token_details") or {}
    return (
        input_detail_tokens(usage_metadata, "cache_creation")
        + (input_details.get("ephemeral_5m_input_tokens") or 0)
        + (input_details.get("ephemeral_1h_input_tokens") or 0)
    )


@lru_cache(maxsize=512)
def _list_prices(model_name: str) -> ModelInfo | None:
    try:
        _, model_info = data_snapshot.get_snapshot().find_provider_model(
            model_name, None, infer_provider_id(model_name), None
        )
    except LookupError:
        return None
    return model_info


def _cache_saving(model_name: str, usage_metadata: Mapping[str, Any]) -> tuple[Decimal, int]:
    """What the call's cache reads saved against its uncached input rate, from list prices, and the
    cache-read tokens that could not be priced."""
    cache_read = input_detail_tokens(usage_metadata, "cache_read")
    if not cache_read:
        return Decimal(0), 0
    try:
        model_info = _list_prices(model_name)
        if model_info is None:
            return Decimal(0), cache_read
        prices = model_info.get_prices(datetime.now(UTC))
        input_tokens = usage_metadata.get("input_tokens", 0)
        input_rate = _resolve_mtok_rate(prices.input_mtok, input_tokens)
        cache_read_rate = _resolve_mtok_rate(prices.cache_read_mtok, input_tokens)
        if input_rate is None or cache_read_rate is None:
            return Decimal(0), cache_read
        return Decimal(cache_read) * (input_rate - cache_read_rate) / Decimal(1_000_000), 0
    except ValueError, TypeError, ArithmeticError:
        logger.warning("Cache saving calculation failed for model %r", model_name, exc_info=True)
        return Decimal(0), cache_read


def _calc_model_cost(model_name: str, usage_metadata: Mapping[str, Any]) -> Decimal | None:
    """Return None if the model is not in the pricing database."""
    ephemeral_1h = (usage_metadata.get("input_token_details") or {}).get("ephemeral_1h_input_tokens") or 0
    cache_write_tokens = _cache_write_tokens(usage_metadata)

    input_tokens = usage_metadata.get("input_tokens", 0)
    genai_usage = Usage(
        input_tokens=input_tokens,
        output_tokens=usage_metadata.get("output_tokens", 0),
        cache_write_tokens=cache_write_tokens,
        cache_read_tokens=input_detail_tokens(usage_metadata, "cache_read"),
    )
    provider_id = infer_provider_id(model_name)
    try:
        result = calc_price(genai_usage, model_ref=model_name, provider_id=provider_id)
    except LookupError:
        logger.warning("No pricing found for model %r", model_name)
        return None
    except ValueError, TypeError, ArithmeticError:
        logger.warning("Cost calculation failed for model %r", model_name, exc_info=True)
        return None

    cost = result.total_price

    # Anthropic prices 1-hour ephemeral cache writes at 2x the base input rate, while
    # 5-minute writes are 1.25x. genai-prices' single ``cache_write_mtok`` reflects only
    # the 5-minute rate, so add the (1h − 5m) differential for the 1h portion.
    # OpenRouter-routed Anthropic models share the underlying rates and need the same surcharge.
    is_anthropic = result.provider.id == ProviderType.ANTHROPIC or model_name.startswith(
        f"{ProviderType.ANTHROPIC.value}/"
    )
    if ephemeral_1h and is_anthropic:
        input_rate = _resolve_mtok_rate(result.model_price.input_mtok, input_tokens)
        cache_write_rate = _resolve_mtok_rate(result.model_price.cache_write_mtok, input_tokens)
        if input_rate is not None and cache_write_rate is not None:
            surcharge_per_mtok = Decimal(2) * input_rate - cache_write_rate
            cost += Decimal(ephemeral_1h) * surcharge_per_mtok / Decimal(1_000_000)
        else:
            # Pricing entry is missing a rate (e.g. older Claude models with no cache pricing).
            # Surface the under-billing so it doesn't slip past silently.
            logger.warning(
                "1h cache-write surcharge skipped for %r: input_rate=%s cache_write_rate=%s; "
                "%d ephemeral_1h tokens billed at the 5m rate",
                model_name,
                input_rate,
                cache_write_rate,
                ephemeral_1h,
            )

    return cost


@dataclass
class LedgerEntry:
    """One provider and model's spend within a handler's scope.

    ``input_tokens`` includes the cache reads and writes, and ``output_tokens`` the reasoning, as
    LangChain reports them. A call is priced by its provider's report, else by list prices, else
    its tokens count as unpriced.
    """

    provider_name: str = ""
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    reported_cost: Decimal = field(default_factory=Decimal)
    cost_reported: bool = False
    estimated_cost: Decimal = field(default_factory=Decimal)
    unpriced_tokens: int = 0
    cache_reported: bool = False
    cache_saving: Decimal = field(default_factory=Decimal)
    cache_unpriced_tokens: int = 0

    @property
    def cost(self) -> Decimal:
        return self.reported_cost + self.estimated_cost

    def add_call(
        self,
        usage_metadata: Mapping[str, Any],
        *,
        reported: Decimal | None,
        estimated: Decimal | None,
        cache_saving: Decimal,
        cache_unpriced_tokens: int,
    ) -> None:
        total_tokens = usage_metadata.get("total_tokens", 0)
        self.input_tokens += usage_metadata.get("input_tokens", 0)
        self.cache_read_tokens += input_detail_tokens(usage_metadata, "cache_read")
        self.cache_write_tokens += _cache_write_tokens(usage_metadata)
        self.output_tokens += usage_metadata.get("output_tokens", 0)
        self.reasoning_tokens += output_detail_tokens(usage_metadata, "reasoning")
        self.total_tokens += total_tokens
        if reported is not None:
            self.reported_cost += reported
            self.cost_reported = True
        elif estimated is not None:
            self.estimated_cost += estimated
        else:
            self.unpriced_tokens += total_tokens
        self.cache_reported = self.cache_reported or reports_input_detail(usage_metadata, "cache_read")
        self.cache_saving += cache_saving
        self.cache_unpriced_tokens += cache_unpriced_tokens


class CostAwareUsageMetadataCallbackHandler(UsageMetadataCallbackHandler):
    """Token-usage callback that also accumulates cost **per LLM call**.

    The stock ``UsageMetadataCallbackHandler`` only retains aggregated usage per model.
    Pricing the aggregate is wrong for tier-priced models (e.g. gpt-5.4 doubles its
    rate above 272K input): individual API calls stay below the threshold and bill at
    base rate, but the aggregate crosses it and gets the tier rate applied to every
    token. We override ``on_llm_end`` to price each call individually and sum.

    It *replaces* rather than extends the base method: the base keys ``usage_metadata`` off a
    raw ``response_metadata`` read, so a streamed turn would land there under the duplicated
    model name while cost lands under the repaired one, leaving a public attribute knowingly
    wrong for every reader and the two dicts reconciling against nothing.

    ``ledger`` keeps the same calls apart by the provider that served them, read from the
    ``get_model`` metadata tag, with each call's cost split by how it was priced. ``on_update``
    is called after every accounted call, from whichever thread LangChain runs the handler on.

    Inline: a sync handler otherwise costs an executor hop per streamed token, and the stream waits on each one.
    """

    run_inline = True
    ignore_chain = True
    ignore_agent = True
    ignore_retriever = True
    ignore_retry = True
    ignore_custom_event = True

    def __init__(self) -> None:
        super().__init__()
        self.cost_by_model: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        # Sticky ``False`` once any call for the model yields no price (unknown model, etc.).
        self.priced_by_model: dict[str, bool] = {}
        self.ledger: dict[tuple[str, str], LedgerEntry] = {}
        self.on_update: Callable[[], None] | None = None
        self._providers: dict[UUID, tuple[str, str]] = {}

    def on_chat_model_start(self, serialized: Any, messages: Any, *, run_id: UUID, **kwargs: Any) -> None:
        metadata = kwargs.get("metadata") or {}
        provider = (metadata.get(PROVIDER_SLUG_METADATA_KEY) or "", metadata.get(PROVIDER_NAME_METADATA_KEY) or "")
        with self._lock:
            self._providers[run_id] = provider

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        with self._lock:
            self._providers.pop(run_id, None)

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        with self._lock:
            provider_slug, provider_name = self._providers.pop(kwargs.get("run_id"), ("", ""))

        try:
            generation = response.generations[0][0]
        except IndexError:
            return

        if not isinstance(generation, ChatGeneration) or not isinstance(generation.message, AIMessage):
            return

        message = generation.message
        usage_metadata = message.usage_metadata
        model_name = message_model_name(message)
        if not usage_metadata or not model_name:
            return

        reported = self._reported_cost(message)
        estimated = None
        # Skip the pricing lookup (and its per-call warning) for models we already know are unpriced.
        if reported is None and self.priced_by_model.get(model_name) is not False:
            estimated = _calc_model_cost(model_name, usage_metadata)
        cost = reported if reported is not None else estimated
        cache_saving, cache_unpriced_tokens = _cache_saving(model_name, usage_metadata)

        with self._lock:
            self.usage_metadata[model_name] = add_usage(self.usage_metadata.get(model_name), usage_metadata)
            if cost is None:
                self.priced_by_model[model_name] = False
            else:
                self.priced_by_model.setdefault(model_name, True)
                self.cost_by_model[model_name] += cost
            entry = self.ledger.setdefault((provider_slug, model_name), LedgerEntry(provider_name=provider_name))
            entry.add_call(
                usage_metadata,
                reported=reported,
                estimated=estimated,
                cache_saving=cache_saving,
                cache_unpriced_tokens=cache_unpriced_tokens,
            )

        if self.on_update is not None:
            try:
                self.on_update()
            except Exception:
                logger.exception("Spend update callback failed for model %r", model_name)

    def snapshot(self) -> tuple[dict[tuple[str, str], LedgerEntry], UsageSummary]:
        """A consistent copy of the ledger and the run summary, safe to read while calls still finish."""
        with self._lock:
            ledger = {key: dataclasses.replace(entry) for key, entry in self.ledger.items()}
            return ledger, _summarize(self)

    @staticmethod
    def _reported_cost(message: AIMessage) -> Decimal | None:
        """What the provider billed for this call, when it said (see ``ChatOpenRouter._reported_cost``)."""
        cost = usd_amount(message.response_metadata.get(REPORTED_COST_KEY))
        return None if cost is None else Decimal(str(cost))


# Registered once at import time. Upstream ``get_usage_metadata_callback`` creates a new
# ContextVar and hook registration on every call, leaking into the module-level hook list.
_usage_metadata_var: ContextVar[CostAwareUsageMetadataCallbackHandler | None] = ContextVar(
    "daiv_usage_metadata_callback", default=None
)
register_configure_hook(_usage_metadata_var, inheritable=True)


@contextmanager
def track_usage_metadata() -> Generator[CostAwareUsageMetadataCallbackHandler]:
    """Activate a ``CostAwareUsageMetadataCallbackHandler`` for the enclosed block.

    The handler is auto-propagated to every nested ``Runnable`` invocation (including
    subagents) via the registered ``ContextVar`` hook, so callers don't need to thread
    callbacks through ``RunnableConfig``.
    """
    handler = CostAwareUsageMetadataCallbackHandler()
    token = _usage_metadata_var.set(handler)
    try:
        yield handler
    finally:
        _usage_metadata_var.reset(token)


@dataclass
class UsageSummary:
    """Aggregated token usage and cost across an entire agent run."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: str | None = None
    by_model: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def build_usage_summary(handler: CostAwareUsageMetadataCallbackHandler) -> UsageSummary:
    """Build a UsageSummary from a ``CostAwareUsageMetadataCallbackHandler``."""
    if not handler.usage_metadata:
        logger.warning("Usage metadata is empty; callback hook may not have fired on any LLM call")
        return UsageSummary()
    summary = _summarize(handler)
    logger.info(
        "Usage summary: input=%d output=%d total=%d cost=%s",
        summary.input_tokens,
        summary.output_tokens,
        summary.total_tokens,
        summary.cost_usd,
    )
    return summary


def _summarize(handler: CostAwareUsageMetadataCallbackHandler) -> UsageSummary:
    handler_data = handler.usage_metadata
    total_input = 0
    total_output = 0
    total_total = 0
    total_cost = Decimal("0")
    all_priced = True
    by_model: dict[str, dict[str, Any]] = {}

    for model_name, usage in handler_data.items():
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        total_tokens = usage.get("total_tokens", 0)

        total_input += input_tokens
        total_output += output_tokens
        total_total += total_tokens

        model_entry: dict[str, Any] = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
        }

        if input_details := usage.get("input_token_details"):
            model_entry["input_token_details"] = dict(input_details)
        if output_details := usage.get("output_token_details"):
            model_entry["output_token_details"] = dict(output_details)

        if handler.priced_by_model.get(model_name):
            model_cost = handler.cost_by_model[model_name]
            model_entry["cost_usd"] = str(model_cost)
            total_cost += model_cost
        else:
            all_priced = False

        by_model[model_name] = model_entry

    cost_usd = str(total_cost) if all_priced and by_model else None

    return UsageSummary(
        input_tokens=total_input,
        output_tokens=total_output,
        total_tokens=total_total,
        cost_usd=cost_usd,
        by_model=by_model,
    )
