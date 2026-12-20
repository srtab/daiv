"""Resolve a ``slug:model_name`` spec against the ``Provider`` rows.

Forms, validators, the model picker and run admission import this at URL-load time, so it must stay free
of the LangChain and provider SDK stack: building the chat model lives in :mod:`automation.agent.base`.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.utils.translation import gettext

from core.models import Provider, ProviderType

# langchain-anthropic and langchain-google-genai don't expose ``http_client`` /
# ``http_async_client`` as model fields, so ``verify_ssl=False`` can't reach the
# underlying SDK there. Both fall back to the warn-and-skip branch.
HTTPX_CLIENT_PROVIDER_TYPES = frozenset({ProviderType.OPENAI, ProviderType.OPENROUTER})

_BARE_NAME_HEURISTICS = (
    (("gpt-4", "gpt-5", "gpt-6", "o4"), ProviderType.OPENAI.value),
    (("claude",), ProviderType.ANTHROPIC.value),
    (("gemini",), ProviderType.GOOGLE_GENAI.value),
)


@dataclass(frozen=True)
class ResolvedProvider:
    """Result of resolving a ``slug:model_name`` string against the Provider table."""

    row: Provider.Cached
    model_name: str


def parse_model_spec(model_spec: str) -> ResolvedProvider:
    """
    Parse ``slug:model_name`` against the current Provider rows.

    Order:
      1. Explicit ``slug:model`` where ``slug`` matches a Provider row.
      2. Explicit ``google:model`` alias → ``google_genai`` row.
      3. Bare ``model`` matched by prefix heuristic.

    Raises ``ValueError`` on unknown prefix, empty model name, or missing row.
    """
    rows_by_slug = Provider.get_cached_by_slug()

    if ":" in model_spec:
        prefix, model_name = model_spec.split(":", 1)
        if not model_name.strip():
            raise ValueError(gettext("Empty model name in spec '%(spec)s'") % {"spec": model_spec})
        if prefix == "google" and "google_genai" in rows_by_slug:
            return ResolvedProvider(row=rows_by_slug["google_genai"], model_name=model_name)
        if prefix in rows_by_slug:
            return ResolvedProvider(row=rows_by_slug[prefix], model_name=model_name)
        if not rows_by_slug:
            raise ValueError(
                gettext(
                    "Unknown provider prefix '%(prefix)s' in model spec '%(spec)s'. "
                    "Valid prefixes: (no providers configured)"
                )
                % {"prefix": prefix, "spec": model_spec}
            )
        raise ValueError(
            gettext("Unknown provider prefix '%(prefix)s' in model spec '%(spec)s'. Valid prefixes: %(prefixes)s")
            % {"prefix": prefix, "spec": model_spec, "prefixes": ", ".join(sorted(rows_by_slug))}
        )

    for prefixes, target_slug in _BARE_NAME_HEURISTICS:
        if model_spec.startswith(prefixes) and target_slug in rows_by_slug:
            return ResolvedProvider(row=rows_by_slug[target_slug], model_name=model_spec)

    raise ValueError(gettext("Unknown/Unsupported provider for model %(spec)s") % {"spec": model_spec})


def canonical_model_spec(model_spec: str) -> str:
    """``model_spec`` as ``slug:model``: a bare model name gains its provider's slug, which the model picker needs to
    seed a selection. Returned as is when empty, already prefixed, or served by no provider."""
    if not model_spec or ":" in model_spec:
        return model_spec
    try:
        resolved = parse_model_spec(model_spec)
    except ValueError:
        return model_spec
    return f"{resolved.row.slug}:{resolved.model_name}"
