from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic import BaseModel


def build_structured_llm(schema: type[BaseModel], model_names: Sequence[str]):
    """Structured-output chain with model fallbacks.

    No ``max_tokens`` cap: reasoning models count reasoning tokens toward the budget,
    so a tight cap starves the structured-output JSON.

    Deliberately no ``with_retry``: the dominant failure is a ``None`` result rather than an
    exception, so a retry layer never fired on it.
    The fallback *model* is the only escape that can change the outcome — see AGENTS.md
    §"Repository memory". ``notifications.classification.llm`` keeps its retry on purpose.
    """
    from automation.agent.base import get_structured_model

    chain = get_structured_model(schema, model=model_names[0])
    if fallbacks := [get_structured_model(schema, model=name) for name in model_names[1:]]:
        chain = chain.with_fallbacks(fallbacks)
    return chain
