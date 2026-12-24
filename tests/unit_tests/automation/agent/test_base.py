from typing import TYPE_CHECKING
from unittest.mock import patch

import openai
import pytest
from langchain.agents import create_agent
from langchain_core.callbacks import UsageMetadataCallbackHandler
from langchain_openai import ChatOpenAI
from pydantic import BaseModel

from automation.agent.base import (
    ANTHROPIC_THINKING_BINDING_BETA,
    CLAUDE_THINKING_MODELS,
    OPENAI_THINKING_MODELS,
    get_model,
    get_model_kwargs,
    get_structured_model,
)
from automation.agent.chat_models import ChatOpenRouter, LimitedChatOpenAI
from automation.agent.claude_model import ChatClaude
from automation.agent.model_spec import parse_model_spec
from automation.agent.provider_clients import OPENROUTER_BASE_URL
from automation.agent.provider_health import ProviderHealthCallback
from core.constants import ModelName
from core.models import Provider, ProviderType, ThinkingLevelChoices
from core.site_settings import site_settings

if TYPE_CHECKING:
    import httpx

DROP_CHANGED_THINKING = {"block_binding": {"prefix_mismatch_behavior": "drop_block"}}


@pytest.mark.django_db
class TestGetModelKwargs:
    def _enable_seed(self, slug: str, api_key: str = "k") -> None:
        p = Provider.objects.get(slug=slug)
        p.api_key = api_key
        p.is_enabled = True
        p.save()

    def test_disabled_provider_raises(self):
        Provider.objects.create(
            slug="off", display_name="off", provider_type=ProviderType.OPENAI, api_key="k", is_enabled=False
        )
        with pytest.raises(RuntimeError, match="disabled"):
            get_model_kwargs(resolved=parse_model_spec("off:gpt-5.4"))

    def test_keyless_provider_raises(self):
        Provider.objects.create(slug="nokey", display_name="No key", provider_type=ProviderType.OPENAI)
        with pytest.raises(RuntimeError, match="no API key"):
            get_model_kwargs(resolved=parse_model_spec("nokey:gpt-5.4"))

    def test_anthropic_row(self):
        Provider.objects.create(
            slug="anth2",
            display_name="A2",
            provider_type=ProviderType.ANTHROPIC,
            api_key="sk-a",
            base_url="https://proxy.example.com",
        )
        kw = get_model_kwargs(resolved=parse_model_spec("anth2:claude-haiku-4-5"))
        assert kw["model_provider"] == ProviderType.ANTHROPIC.value
        assert kw["api_key"] == "sk-a"
        assert kw["base_url"] == "https://proxy.example.com"
        assert kw["model"] == "claude-haiku-4-5"
        # Models that still accept ``temperature`` keep the seeded default.
        assert kw["temperature"] == 0

    @pytest.mark.parametrize(
        ("slug", "provider_type", "model_name"),
        [
            ("anth5", ProviderType.ANTHROPIC, "claude-sonnet-5"),
            ("or5", ProviderType.OPENROUTER, "anthropic/claude-sonnet-5"),
        ],
    )
    def test_claude5_omits_temperature(self, slug, provider_type, model_name):
        """Claude 5-generation models reject ``temperature`` (400 invalid_request_error), so it
        must be stripped — covers direct-Anthropic and OpenRouter slug forms. See Sentry DAIV-9P."""
        Provider.objects.create(slug=slug, display_name=slug, provider_type=provider_type, api_key="sk")
        kw = get_model_kwargs(resolved=parse_model_spec(f"{slug}:{model_name}"))
        assert kw["model"] == model_name
        assert "temperature" not in kw

    @pytest.mark.parametrize(
        ("slug", "model_name", "thinking_level"),
        [
            ("openai", "gpt-6-luna", None),
            ("openai", "gpt-6-sol", ThinkingLevelChoices.MEDIUM),
            ("openrouter", "openai/gpt-6-luna", None),
            ("openrouter", "openai/gpt-6-sol", ThinkingLevelChoices.MEDIUM),
        ],
    )
    def test_gpt6_omits_temperature(self, slug, model_name, thinking_level):
        """GPT-6 models reject ``temperature`` outright, and langchain-openai only strips it
        for ``gpt-5*``. See Sentry DAIV-CK."""
        self._enable_seed(slug, "sk")
        kw = get_model_kwargs(resolved=parse_model_spec(f"{slug}:{model_name}"), thinking_level=thinking_level)
        assert kw["model"] == model_name
        assert "temperature" not in kw

    def test_openai_compatible_with_custom_base_url_defaults_to_chat_completions(self):
        """Custom OpenAI-compatible rows default to ``use_responses_api=False`` because
        most ``/v1/chat/completions``-only servers reject ``/v1/responses``."""
        Provider.objects.create(
            slug="vllm",
            display_name="vLLM",
            provider_type=ProviderType.OPENAI,
            api_key="sk-v",
            base_url="http://localhost:8000/v1",
            extra_headers={"X-Trace": "yes"},
        )
        kw = get_model_kwargs(resolved=parse_model_spec("vllm:llama-3.3-70b"))
        assert kw["model_provider"] == ProviderType.OPENAI.value
        assert kw["api_key"] == "sk-v"
        assert kw["openai_api_base"] == "http://localhost:8000/v1"
        assert kw["model_kwargs"]["extra_headers"] == {"X-Trace": "yes"}
        assert "use_responses_api" not in kw
        assert kw["stream_usage"] is True

    def test_openai_compatible_opted_into_responses_api(self):
        Provider.objects.create(
            slug="bedrock",
            display_name="Bedrock",
            provider_type=ProviderType.OPENAI,
            api_key="sk-b",
            base_url="https://bedrock.example.com/v1",
            use_responses_api=True,
        )
        kw = get_model_kwargs(resolved=parse_model_spec("bedrock:gpt-5.4"))
        assert kw["use_responses_api"] is True

    def test_seed_openai_row_keeps_responses_api(self):
        """Migration enables Responses API for the locked ``openai`` seed row."""
        self._enable_seed("openai", "sk-o")
        kw = get_model_kwargs(resolved=parse_model_spec("openai:gpt-5.4"))
        assert kw["use_responses_api"] is True

    def _compatible_model(
        self, model_name: str = "qwen4-35b", *, thinking_level=None, timeout=None, short_slot_wait=False, **row_fields
    ):
        Provider.objects.create(
            slug="vllm",
            display_name="vLLM",
            provider_type=ProviderType.OPENAI,
            api_key="sk-v",
            base_url="http://localhost:8000/v1",
            **row_fields,
        )
        return get_model(
            model=f"vllm:{model_name}", thinking_level=thinking_level, timeout=timeout, short_slot_wait=short_slot_wait
        )

    def _compatible_payload(self, *args, **kwargs) -> dict:
        return self._compatible_model(*args, **kwargs)._get_request_payload("hi")

    def test_unknown_openai_model_with_thinking_uses_the_servers_temperature(self):
        payload = self._compatible_payload(thinking_level=ThinkingLevelChoices.XHIGH)
        assert "temperature" not in payload
        assert "reasoning_effort" not in payload
        assert "max_completion_tokens" not in payload

    def test_unknown_openai_model_without_thinking_keeps_temperature_zero(self):
        payload = self._compatible_payload(send_reasoning_effort=True)
        assert payload["temperature"] == 0
        assert "reasoning_effort" not in payload

    @pytest.mark.parametrize(
        ("thinking_level", "expected_effort"),
        [
            (ThinkingLevelChoices.MINIMAL, "low"),
            (ThinkingLevelChoices.MEDIUM, "medium"),
            (ThinkingLevelChoices.XHIGH, "xhigh"),
        ],
    )
    def test_send_reasoning_effort_reaches_unknown_openai_models(self, thinking_level, expected_effort):
        payload = self._compatible_payload(thinking_level=thinking_level, send_reasoning_effort=True)
        assert payload["reasoning_effort"] == expected_effort
        assert "temperature" not in payload

    @pytest.mark.parametrize("send_reasoning_effort", [False, True])
    def test_known_openai_model_ignores_send_reasoning_effort(self, send_reasoning_effort):
        payload = self._compatible_payload(
            "gpt-5.4", thinking_level=ThinkingLevelChoices.HIGH, send_reasoning_effort=send_reasoning_effort
        )
        assert payload["temperature"] == 1
        assert payload["reasoning_effort"] == "high"

    @pytest.mark.parametrize("thinking_level", [None, ThinkingLevelChoices.HIGH])
    @pytest.mark.parametrize("model_name", ["qwen4-35b", "gpt-5.4"])
    def test_max_output_tokens_caps_every_reply(self, model_name, thinking_level):
        payload = self._compatible_payload(model_name, thinking_level=thinking_level, max_output_tokens=64_000)
        assert payload["max_completion_tokens"] == 64_000
        assert "max_tokens" not in payload

    @pytest.mark.parametrize(("cap", "expected"), [(64_000, 32_768), (8_000, 8_000)])
    def test_max_output_tokens_is_lowered_to_the_models_own_limit(self, cap, expected):
        payload = self._compatible_payload("gpt-4.1", max_output_tokens=cap)
        assert payload["max_completion_tokens"] == expected

    def test_request_settings_reach_the_responses_api(self):
        payload = self._compatible_payload(
            thinking_level=ThinkingLevelChoices.HIGH,
            use_responses_api=True,
            send_reasoning_effort=True,
            max_output_tokens=64_000,
        )
        assert payload["max_output_tokens"] == 64_000
        assert payload["reasoning"] == {"effort": "high"}

    def test_response_timeout_sets_the_request_and_the_stream_limit(self):
        model = self._compatible_model(response_timeout_seconds=300)
        assert (model.request_timeout.read, model.request_timeout.connect) == (300.0, 10.0)
        assert model.stream_chunk_timeout == 300.0

    def test_empty_response_timeout_keeps_both_defaults(self):
        self._enable_seed("openai", "sk-o")
        kw = get_model_kwargs(resolved=parse_model_spec("openai:gpt-5.4"))
        assert (kw["timeout"].read, kw["timeout"].connect) == (120.0, 10.0)
        assert "stream_chunk_timeout" not in kw

    @pytest.mark.parametrize(
        ("caller_timeout", "expected_read", "expected_chunk"), [(60, 60.0, 120.0), (None, 300.0, 300.0)]
    )
    def test_caller_timeout_wins_over_the_response_timeout(self, caller_timeout, expected_read, expected_chunk):
        model = self._compatible_model(response_timeout_seconds=300, timeout=caller_timeout)
        assert model.request_timeout.read == expected_read
        assert model.stream_chunk_timeout == expected_chunk

    def test_max_concurrent_calls_builds_a_limited_model(self):
        model = self._compatible_model("gpt-4.1", max_concurrent_calls=4, max_output_tokens=64_000)
        assert isinstance(model, LimitedChatOpenAI)
        assert (model.provider_slug, model.max_concurrent_calls) == ("vllm", 4)
        payload = model._get_request_payload("hi")
        assert payload["max_completion_tokens"] == 32_768
        assert not {"provider_slug", "max_concurrent_calls", "short_slot_wait", "model_provider"} & payload.keys()

    def test_no_limit_builds_the_stock_model(self):
        assert type(self._compatible_model(short_slot_wait=True)) is ChatOpenAI

    @pytest.mark.parametrize("thinking_level", [None, ThinkingLevelChoices.HIGH])
    @pytest.mark.parametrize(
        ("provider_type", "model_name"),
        [
            (ProviderType.ANTHROPIC, "claude-sonnet-4-6"),
            (ProviderType.OPENROUTER, "z-ai/glm-5"),
            (ProviderType.GOOGLE_GENAI, "gemini-2.5-pro"),
        ],
    )
    def test_other_provider_types_ignore_the_openai_request_settings(self, provider_type, model_name, thinking_level):
        row = Provider.objects.create(slug="other", display_name="O", provider_type=provider_type, api_key="k")
        before = get_model_kwargs(resolved=parse_model_spec(f"other:{model_name}"), thinking_level=thinking_level)
        row.send_reasoning_effort = True
        row.max_output_tokens = 1_234
        row.response_timeout_seconds = 300
        row.save()
        Provider.invalidate_cache()
        resolved = parse_model_spec(f"other:{model_name}")
        assert resolved.row.max_output_tokens == 1_234
        assert resolved.row.response_timeout_seconds == 300
        after = get_model_kwargs(resolved=resolved, thinking_level=thinking_level)
        assert after == before

    def test_verify_ssl_disabled_injects_insecure_http_clients(self):
        import httpx

        Provider.objects.create(
            slug="selfsigned",
            display_name="Self-signed",
            provider_type=ProviderType.OPENAI,
            api_key="sk-s",
            base_url="https://internal.example.test/v1",
            verify_ssl=False,
        )
        kw = get_model_kwargs(resolved=parse_model_spec("selfsigned:gpt-5.4"))
        assert isinstance(kw["http_client"], httpx.Client)
        assert isinstance(kw["http_async_client"], httpx.AsyncClient)

    def test_verify_ssl_enabled_omits_http_clients(self):
        Provider.objects.create(
            slug="secure",
            display_name="Secure",
            provider_type=ProviderType.OPENAI,
            api_key="sk-x",
            base_url="https://api.example.com/v1",
        )
        kw = get_model_kwargs(resolved=parse_model_spec("secure:gpt-5.4"))
        assert "http_client" not in kw
        assert "http_async_client" not in kw

    def test_verify_ssl_disabled_on_openrouter_injects_insecure_http_clients(self):
        """OpenRouter routes through ChatOpenAI, which accepts ``http_client``."""
        import httpx

        Provider.objects.create(
            slug="or_insec", display_name="OR", provider_type=ProviderType.OPENROUTER, api_key="sk-or", verify_ssl=False
        )
        kw = get_model_kwargs(resolved=parse_model_spec("or_insec:z-ai/glm-5"))
        assert isinstance(kw["http_client"], httpx.Client)
        assert isinstance(kw["http_async_client"], httpx.AsyncClient)

    @pytest.mark.parametrize("ptype", [ProviderType.GOOGLE_GENAI, ProviderType.ANTHROPIC])
    def test_verify_ssl_disabled_on_unsupported_type_logs_and_skips(self, caplog, ptype):
        """langchain-anthropic and langchain-google-genai don't expose ``http_client`` —
        toggling verify_ssl=False there is a silent no-op without the warn path."""
        Provider.objects.create(
            slug=f"skip_{ptype.value}", display_name="S", provider_type=ptype, api_key="sk-x", verify_ssl=False
        )
        model_name = "claude-haiku-4-5" if ptype == ProviderType.ANTHROPIC else "gemini-2.5-pro"
        with caplog.at_level("WARNING", logger="daiv.automation"):
            kw = get_model_kwargs(resolved=parse_model_spec(f"skip_{ptype.value}:{model_name}"))
        assert "http_client" not in kw
        assert any("SDK has no http_client hook" in rec.message for rec in caplog.records)

    def test_insecure_http_clients_closed_when_init_chat_model_fails(self):
        """Construction failures must not leak httpx pools."""

        Provider.objects.create(
            slug="badmodel",
            display_name="Bad",
            provider_type=ProviderType.OPENAI,
            api_key="sk-x",
            base_url="https://x.example/v1",
            verify_ssl=False,
        )
        sync_holder: list[httpx.Client] = []
        orig_init = sync_holder.append  # placeholder; reassigned via patch below

        with patch("automation.agent.base.init_chat_model") as mock_init:
            # Capture the clients before raising so we can assert they were closed.
            def capture_and_raise(**kwargs):
                sync_holder.append(kwargs["http_client"])
                sync_holder.append(kwargs["http_async_client"])
                raise RuntimeError("simulated wrapper construction failure")

            mock_init.side_effect = capture_and_raise

            with pytest.raises(RuntimeError, match="simulated"):
                get_model(model="badmodel:gpt-5.4")

        assert len(sync_holder) == 2
        sync_client, _async_client = sync_holder
        assert sync_client.is_closed
        del orig_init

    def test_get_model_openrouter_returns_chat_openrouter(self):
        self._enable_seed("openrouter", "sk-or")
        model = get_model(model="openrouter:anthropic/claude-sonnet-4.6")
        assert isinstance(model, ChatOpenRouter)
        assert model.openai_api_base == OPENROUTER_BASE_URL

    @pytest.mark.parametrize(("slug", "model_name"), [("openrouter", "z-ai/glm-5"), ("anthropic", "claude-sonnet-4-6")])
    def test_get_model_attaches_the_health_callback(self, slug, model_name):
        self._enable_seed(slug, "sk")
        caller_callback = UsageMetadataCallbackHandler()

        model = get_model(model=f"{slug}:{model_name}", callbacks=[caller_callback])

        assert model.callbacks[0] is caller_callback
        [health] = [cb for cb in model.callbacks if isinstance(cb, ProviderHealthCallback)]
        assert (health.provider_slug, health.model_name) == (slug, model_name)

    def test_get_model_anthropic_logs_dropped_thinking(self):
        self._enable_seed("anthropic", "sk-a")
        assert isinstance(get_model(model="anthropic:claude-sonnet-5-6"), ChatClaude)

    def test_get_model_non_openrouter_is_not_chat_openrouter(self):
        self._enable_seed("anthropic", "sk-a")
        model = get_model(model="anthropic:claude-sonnet-4-6")
        assert not isinstance(model, ChatOpenRouter)

    @pytest.mark.parametrize(
        ("slug", "spec"), [("anthropic", "anthropic:claude-sonnet-4-6"), ("openrouter", "openrouter:z-ai/glm-5")]
    )
    def test_get_model_tags_metadata_with_its_provider(self, slug, spec):
        self._enable_seed(slug)
        row = Provider.objects.get(slug=slug)
        model = get_model(model=spec, metadata={"caller": "kept"})
        assert model.metadata["caller"] == "kept"
        assert model.metadata["daiv_provider_slug"] == slug
        assert model.metadata["daiv_provider_name"] == row.display_name

    @pytest.mark.parametrize("thinking_level", [None, ThinkingLevelChoices.HIGH])
    @pytest.mark.parametrize("model", ["openrouter:z-ai/glm-5", "openrouter:anthropic/claude-sonnet-4.6"])
    def test_openrouter_routes_to_the_cheapest_provider(self, model, thinking_level):
        self._enable_seed("openrouter", "sk-or")
        kw = get_model_kwargs(resolved=parse_model_spec(model), thinking_level=thinking_level)
        assert kw["extra_body"]["provider"] == {"sort": "price"}

    def test_openrouter_anthropic_thinking(self):
        self._enable_seed("openrouter", "sk-or")
        kw = get_model_kwargs(
            resolved=parse_model_spec("openrouter:anthropic/claude-sonnet-4.6"),
            thinking_level=ThinkingLevelChoices.MEDIUM,
        )
        assert kw["openai_api_base"] == "https://openrouter.ai/api/v1"
        assert kw["api_key"] == "sk-or"
        assert "openai_api_key" not in kw
        assert kw["model_kwargs"]["extra_headers"]["HTTP-Referer"]
        assert kw["temperature"] == 1
        assert kw["max_tokens"] == 51_200
        assert kw["extra_body"]["reasoning"]["enabled"] is True
        assert kw["extra_body"]["reasoning"]["effort"] == ThinkingLevelChoices.MEDIUM
        assert "max_tokens" not in kw["extra_body"]["reasoning"]

    def test_openrouter_anthropic_xhigh(self):
        """xhigh on Anthropic-via-OpenRouter passes the effort string straight through, even
        on 4.6: OpenRouter turns it into a ``budget_tokens`` ratio rather than forwarding it as
        ``output_config.effort``. ``max_tokens`` stays inside Anthropic's per-model cap (64K)."""
        self._enable_seed("openrouter", "sk-or")
        kw = get_model_kwargs(
            resolved=parse_model_spec("openrouter:anthropic/claude-sonnet-4.6"),
            thinking_level=ThinkingLevelChoices.XHIGH,
        )
        assert kw["extra_body"]["reasoning"]["effort"] == ThinkingLevelChoices.XHIGH
        assert kw["max_tokens"] == 64_000

    def test_openrouter_generic_thinking(self):
        self._enable_seed("openrouter", "sk-or")
        kw = get_model_kwargs(
            resolved=parse_model_spec("openrouter:z-ai/glm-5"), thinking_level=ThinkingLevelChoices.HIGH
        )
        assert kw["extra_body"]["reasoning"]["enabled"] is True
        assert kw["extra_body"]["reasoning"]["effort"] == ThinkingLevelChoices.HIGH

    def test_openrouter_generic_xhigh_passthrough(self):
        self._enable_seed("openrouter", "sk-or")
        kw = get_model_kwargs(
            resolved=parse_model_spec("openrouter:z-ai/glm-5"), thinking_level=ThinkingLevelChoices.XHIGH
        )
        assert kw["extra_body"]["reasoning"]["enabled"] is True
        assert kw["extra_body"]["reasoning"]["effort"] == ThinkingLevelChoices.XHIGH
        # Generic models bypass the per-level max_tokens table; the Anthropic-only
        # path is what sets max_tokens, so confirm it doesn't leak here.
        assert "max_tokens" not in kw

    def test_google_genai(self):
        self._enable_seed("google_genai", "sk-g")
        kw = get_model_kwargs(resolved=parse_model_spec("google_genai:gemini-2.5-pro"))
        assert kw["model_provider"] == ProviderType.GOOGLE_GENAI.value
        assert kw["api_key"] == "sk-g"
        assert kw["include_thoughts"] is True

    def test_anthropic_no_thinking_sets_default_max_tokens(self):
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(resolved=parse_model_spec("anthropic:claude-sonnet-4-6"))
        assert kw["max_tokens"] == 16_384

    def test_openai_with_thinking_model(self):
        self._enable_seed("openai", "sk-o")
        kw = get_model_kwargs(
            resolved=parse_model_spec("openai:gpt-5.3-codex"), thinking_level=ThinkingLevelChoices.LOW
        )
        assert kw["temperature"] == 1
        assert kw["reasoning_effort"] == ThinkingLevelChoices.LOW

    @pytest.mark.parametrize("model_name", ["gpt-5.2", "gpt-5.3-codex", "gpt-5.4", "gpt-5.5", "gpt-5.6", "gpt-6-sol"])
    @pytest.mark.parametrize(
        ("thinking_level", "expected_effort"),
        [
            # No thinking-enabled OpenAI model accepts ``minimal``; all of them accept ``xhigh``.
            (ThinkingLevelChoices.MINIMAL, "low"),
            (ThinkingLevelChoices.LOW, "low"),
            (ThinkingLevelChoices.MEDIUM, "medium"),
            (ThinkingLevelChoices.HIGH, "high"),
            (ThinkingLevelChoices.XHIGH, "xhigh"),
        ],
    )
    def test_openai_effort_mapping(self, model_name, thinking_level, expected_effort):
        self._enable_seed("openai", "sk-o")
        kw = get_model_kwargs(resolved=parse_model_spec(f"openai:{model_name}"), thinking_level=thinking_level)
        assert kw["reasoning_effort"] == expected_effort

    def test_anthropic_xhigh_budget(self):
        """xhigh on a manual-thinking model stays at the Sonnet/Haiku 64K cap — the level
        differentiates from HIGH only on OpenRouter, where the ratio formula applies."""
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(
            resolved=parse_model_spec("anthropic:claude-haiku-4-5"), thinking_level=ThinkingLevelChoices.XHIGH
        )
        assert kw["temperature"] == 1
        assert kw["max_tokens"] == 64_000
        assert kw["thinking"]["type"] == "enabled"
        assert kw["thinking"]["budget_tokens"] == 64_000 - 16_384

    @pytest.mark.parametrize(
        ("model_name", "expected_temperature"),
        [
            ("claude-sonnet-4-6", 1),
            ("claude-opus-4-6", 1),
            ("claude-opus-4-7", None),
            ("claude-opus-4-8", None),
            ("claude-opus-5", None),
            ("claude-sonnet-5", None),
            ("claude-fable-5", None),
            ("claude-haiku-5-5", None),
        ],
    )
    def test_adaptive_thinking_models_use_effort_not_budget(self, model_name, expected_temperature):
        """4.6 deprecates ``thinking.type=enabled``/``budget_tokens`` and 4.7+ rejects it with a
        400; both drive depth through ``output_config.effort`` instead. The per-level output
        ceiling carries over and ``display`` is requested explicitly (4.7+ defaults to omitted).
        4.6 still needs temperature=1 while thinking; 4.7+ rejects sampling params outright."""
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(
            resolved=parse_model_spec(f"anthropic:{model_name}"), thinking_level=ThinkingLevelChoices.MEDIUM
        )
        assert kw["thinking"] == {"type": "adaptive", "display": "summarized", **DROP_CHANGED_THINKING}
        assert ANTHROPIC_THINKING_BINDING_BETA in kw["betas"]
        assert kw["effort"] == "medium"
        assert kw["max_tokens"] == 16_384 + 25_600
        assert kw.get("temperature") == expected_temperature

    def test_adaptive_thinking_model_dated_variant(self):
        """Model names are matched as prefixes, so dated snapshots take the adaptive path."""
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(
            resolved=parse_model_spec("anthropic:claude-opus-5-20260101"), thinking_level=ThinkingLevelChoices.HIGH
        )
        assert kw["thinking"]["type"] == "adaptive"
        assert kw["effort"] == "high"

    @pytest.mark.parametrize(
        ("thinking_level", "expected_effort"),
        [
            # Anthropic's effort scale has no ``minimal`` — sending it verbatim would 400.
            (ThinkingLevelChoices.MINIMAL, "low"),
            (ThinkingLevelChoices.LOW, "low"),
            (ThinkingLevelChoices.MEDIUM, "medium"),
            (ThinkingLevelChoices.HIGH, "high"),
            (ThinkingLevelChoices.XHIGH, "xhigh"),
        ],
    )
    def test_adaptive_thinking_effort_mapping(self, thinking_level, expected_effort):
        """Pins every row of the ThinkingLevel -> ``output_config.effort`` mapping."""
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(resolved=parse_model_spec("anthropic:claude-opus-4-8"), thinking_level=thinking_level)
        assert kw["effort"] == expected_effort

    @pytest.mark.parametrize("model_name", ["claude-opus-4-8", "claude-fable-5", "claude-haiku-5-5"])
    def test_adaptive_thinking_model_without_thinking_level_drops_temperature(self, model_name):
        """The seeded ``temperature=0`` would 400 on these models even without a thinking level."""
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(resolved=parse_model_spec(f"anthropic:{model_name}"))
        assert "effort" not in kw
        assert "temperature" not in kw
        assert kw["max_tokens"] == 16_384

    @pytest.mark.parametrize("model_name", ["claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5"])
    def test_a_model_that_always_thinks_drops_changed_thinking_without_a_level(self, model_name):
        """Claude 5 thinks with no ``thinking`` in the request, so its replayed blocks need the setting too."""
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(resolved=parse_model_spec(f"anthropic:{model_name}"))
        assert kw["thinking"] == {"type": "adaptive", **DROP_CHANGED_THINKING}
        assert ANTHROPIC_THINKING_BINDING_BETA in kw["betas"]

    @pytest.mark.parametrize("model_name", ["claude-sonnet-4-6", "claude-opus-4-8"])
    def test_a_model_that_only_thinks_on_request_stays_off_without_a_level(self, model_name):
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(resolved=parse_model_spec(f"anthropic:{model_name}"))
        assert "thinking" not in kw
        assert ANTHROPIC_THINKING_BINDING_BETA not in kw["betas"]

    @pytest.mark.parametrize("model_name", ["claude-sonnet-4-6", "claude-opus-4-6"])
    def test_claude_4_6_sends_xhigh_as_max(self, model_name):
        """4.6 has no ``xhigh`` effort (it would 400); ``max`` is its only level above ``high``."""
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(
            resolved=parse_model_spec(f"anthropic:{model_name}"), thinking_level=ThinkingLevelChoices.XHIGH
        )
        assert kw["effort"] == "max"

    @pytest.mark.parametrize("model_name", ["claude-sonnet-4-5", "claude-opus-4-5", "claude-haiku-4-5"])
    def test_pre_adaptive_models_keep_budget_tokens(self, model_name):
        """Models older than 4.6 reject adaptive thinking, so they keep the manual
        extended-thinking budget (paired with temperature=1) and no ``output_config.effort``."""
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(
            resolved=parse_model_spec(f"anthropic:{model_name}"), thinking_level=ThinkingLevelChoices.MEDIUM
        )
        assert kw["thinking"] == {"type": "enabled", "budget_tokens": 25_600}
        assert kw["temperature"] == 1
        assert "effort" not in kw

    @pytest.mark.parametrize(
        "model_name",
        [
            "anthropic/claude-opus-4.7",
            "anthropic/claude-opus-5",
            "anthropic/claude-sonnet-5",
            "anthropic/claude-haiku-5.5",
        ],
    )
    def test_adaptive_generation_openrouter_thinking_without_temperature(self, model_name):
        """The OpenRouter Anthropic path also seeds temperature=1 for Claude thinking
        models; the adaptive generation must still end up with it stripped."""
        self._enable_seed("openrouter", "sk-or")
        kw = get_model_kwargs(
            resolved=parse_model_spec(f"openrouter:{model_name}"), thinking_level=ThinkingLevelChoices.MEDIUM
        )
        assert kw["extra_body"]["reasoning"]["enabled"] is True
        assert kw["extra_body"]["reasoning"]["effort"] == ThinkingLevelChoices.MEDIUM
        assert "temperature" not in kw

    @pytest.mark.parametrize(
        ("slug", "model_spec", "expects_sdk_timeout"),
        [
            ("openai", "openai:gpt-5.4", True),
            ("openrouter", "openrouter:z-ai/glm-5", True),
            ("anthropic", "anthropic:claude-sonnet-4-6", False),
            ("google_genai", "google_genai:gemini-2.5-pro", False),
        ],
    )
    def test_timeout_and_retries_applied_per_provider(self, slug, model_spec, expects_sdk_timeout):
        """Every provider gets the bounded default, in the timeout shape its langchain integration accepts."""
        self._enable_seed(slug, "sk")
        kw = get_model_kwargs(resolved=parse_model_spec(model_spec))
        assert kw["max_retries"] == 2
        if expects_sdk_timeout:
            assert isinstance(kw["timeout"], openai.Timeout)
            assert (kw["timeout"].read, kw["timeout"].connect) == (120.0, 10.0)
        else:
            assert kw["timeout"] == 120.0

    @pytest.mark.parametrize(("site_timeout", "expected_chunk"), [(600, 600.0), (60, 120.0)])
    @pytest.mark.parametrize("provider_type", [ProviderType.OPENAI, ProviderType.OPENROUTER])
    def test_a_longer_site_timeout_raises_the_stream_limit(
        self, monkeypatch, provider_type, site_timeout, expected_chunk
    ):
        monkeypatch.setattr(site_settings, "model_request_timeout_seconds", site_timeout)
        Provider.objects.create(slug="other", display_name="O", provider_type=provider_type, api_key="k")
        model = get_model(model="other:some-model")
        assert model.request_timeout.read == float(site_timeout)
        assert model.stream_chunk_timeout == expected_chunk

    def test_caller_timeout_and_retries_take_precedence(self):
        self._enable_seed("openai", "sk-o")
        kw = get_model_kwargs(resolved=parse_model_spec("openai:gpt-5.4"), timeout=45, max_retries=5)
        assert (kw["timeout"].read, kw["timeout"].connect) == (45.0, 10.0)
        assert kw["max_retries"] == 5

    def test_short_timeout_caps_connect_fuse(self):
        self._enable_seed("openai", "sk-o")
        kw = get_model_kwargs(resolved=parse_model_spec("openai:gpt-5.4"), timeout=5)
        assert (kw["timeout"].read, kw["timeout"].connect) == (5.0, 5.0)

    def test_explicit_none_override_does_not_unbind(self):
        self._enable_seed("anthropic", "sk-a")
        kw = get_model_kwargs(resolved=parse_model_spec("anthropic:claude-sonnet-4-6"), timeout=None, max_retries=None)
        assert kw["timeout"] == 120.0
        assert kw["max_retries"] == 2

    @pytest.mark.parametrize("model_spec", ["openai:gpt-5.4", "openrouter:z-ai/glm-5"])
    def test_openai_family_models_do_not_share_an_async_client(self, model_spec):
        """A process-wide client reuses connections opened in a previous task's event loop, which
        fails with ``Event loop is closed`` once the worker runs the next task in a fresh loop."""
        self._enable_seed(model_spec.split(":")[0], "sk")
        first, second = get_model(model=model_spec), get_model(model=model_spec)
        assert first.root_async_client._client is not second.root_async_client._client


class _Answer(BaseModel):
    text: str


@pytest.mark.django_db
class TestGetStructuredModel:
    def _payload(self, model_name: str) -> dict:
        Provider.objects.create(slug="anth", display_name="A", provider_type=ProviderType.ANTHROPIC, api_key="k")
        bound = get_structured_model(_Answer, model=f"anth:{model_name}").steps[0]
        return bound.bound._get_request_payload("hi", **bound.kwargs)

    @pytest.mark.parametrize("model_name", ["claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5"])
    def test_claude_gets_the_schema_as_its_output_format(self, model_name):
        payload = self._payload(model_name)

        assert payload["output_config"]["format"]["type"] == "json_schema"
        assert "tools" not in payload
        assert "tool_choice" not in payload

    def test_another_model_on_an_anthropic_provider_keeps_the_forced_tool_call(self):
        payload = self._payload("glm-5.3")

        assert payload["tool_choice"] == {"type": "tool", "name": "_Answer"}
        assert "output_config" not in payload

    @pytest.mark.parametrize("short_slot_wait", [True, False])
    def test_a_short_slot_wait_reaches_the_limited_model(self, short_slot_wait):
        Provider.objects.create(
            slug="vllm", display_name="V", provider_type=ProviderType.OPENAI, api_key="k", max_concurrent_calls=4
        )
        bound = get_structured_model(_Answer, model="vllm:qwen4-35b", short_slot_wait=short_slot_wait).steps[0]
        assert bound.bound.short_slot_wait is short_slot_wait

    @pytest.mark.parametrize("model_name", ["anthropic/claude-sonnet-5.6", "anthropic/claude-opus-5.6"])
    def test_an_agent_on_openrouter_does_not_force_claude_to_call_a_tool(self, model_name):
        Provider.objects.create(slug="or", display_name="O", provider_type=ProviderType.OPENROUTER, api_key="k")
        agent = create_agent(model=get_model(model=f"or:{model_name}"), tools=[], response_format=_Answer)

        with (
            patch.object(ChatOpenRouter, "_generate", side_effect=RuntimeError("sent")) as generate,
            pytest.raises(RuntimeError, match="sent"),
        ):
            agent.invoke({"messages": [("user", "hi")]})

        assert generate.call_args.kwargs["response_format"]["type"] == "json_schema"
        assert "tool_choice" not in generate.call_args.kwargs


@pytest.mark.parametrize("model_spec", [name for name in ModelName if "/claude-" in name])
def test_every_listed_claude_model_gets_a_thinking_config(model_spec: str):
    assert model_spec.split(":", 1)[1].startswith(CLAUDE_THINKING_MODELS)


@pytest.mark.parametrize("model_spec", [name for name in ModelName if "/gpt-" in name])
def test_every_listed_gpt_model_gets_a_thinking_config(model_spec: str):
    assert model_spec.split(":", 1)[1].startswith(OPENAI_THINKING_MODELS)
