from unittest.mock import patch

import pytest

from automation.agent.validators import (
    AgentOverrideError,
    ensure_agent_model_available,
    is_usable_default,
    validate_agent_override,
)
from codebase.repo_config import RepositoryConfig
from core.models import Provider, ProviderType, ThinkingLevelChoices
from core.site_settings import site_settings
from tests.unit_tests.conftest import no_site_model


@pytest.fixture
def openrouter_provider(db):
    Provider.objects.filter(slug="openrouter").delete()
    return Provider.objects.create(
        slug="openrouter", provider_type=ProviderType.OPENROUTER, api_key="sk-test", is_enabled=True
    )


def test_returns_empty_strings_for_no_overrides(openrouter_provider):
    model, level = validate_agent_override("", "")
    assert model == ""
    assert level == ""


def test_normalises_none_inputs(openrouter_provider):
    model, level = validate_agent_override(None, None)
    assert model == ""
    assert level == ""


def test_accepts_valid_pair(openrouter_provider):
    model, level = validate_agent_override("openrouter:anthropic/claude-sonnet-4.6", ThinkingLevelChoices.HIGH)
    assert model == "openrouter:anthropic/claude-sonnet-4.6"
    assert level == ThinkingLevelChoices.HIGH


def test_rejects_unknown_provider_prefix(db):
    with pytest.raises(AgentOverrideError) as err:
        validate_agent_override("nopesuch:model-x", "")
    assert "Unknown provider prefix 'nopesuch'" in str(err.value)


def test_rejects_empty_model_after_prefix(openrouter_provider):
    with pytest.raises(AgentOverrideError) as err:
        validate_agent_override("openrouter:", "")
    assert "Empty model name" in str(err.value)


def test_rejects_invalid_thinking_level(openrouter_provider):
    with pytest.raises(AgentOverrideError) as err:
        validate_agent_override("openrouter:anthropic/claude-sonnet-4.6", "extreme")
    assert "thinking level" in str(err.value).lower()


def test_thinking_level_alone_is_allowed(openrouter_provider):
    model, level = validate_agent_override("", ThinkingLevelChoices.LOW)
    assert model == ""
    assert level == ThinkingLevelChoices.LOW


def test_rejects_disabled_provider(db):
    """A Provider row that exists but has ``is_enabled=False`` must be rejected at
    submit time, otherwise the deep ``RuntimeError`` inside ``get_model_kwargs``
    fires mid-run with no actionable signal at the boundary."""
    Provider.objects.filter(slug="openrouter").delete()
    Provider.objects.create(
        slug="openrouter", provider_type=ProviderType.OPENROUTER, api_key="sk-test", is_enabled=False
    )
    Provider.invalidate_cache()
    try:
        with pytest.raises(AgentOverrideError) as err:
            validate_agent_override("openrouter:anthropic/claude-haiku-4.5", "")
        assert "disabled" in str(err.value).lower()
    finally:
        Provider.invalidate_cache()


class TestEnsureAgentModelAvailable:
    """Submit-time gate that refuses calls when no model can be resolved at runtime.

    Catches the configuration gap at the boundary (MCP, API, form) instead of
    surfacing it as a deferred failure inside the async agent kickoff.
    """

    def test_passes_when_override_supplied(self):
        # No system default needed when the caller is explicit.
        ensure_agent_model_available("openrouter:anthropic/claude-haiku-4.5", [])

    def test_passes_when_system_default_configured(self, monkeypatch):
        monkeypatch.setattr(site_settings, "agent_model_name", "openrouter:anthropic/claude-sonnet-4.6")
        with patch.object(RepositoryConfig, "get_config") as get_config:
            ensure_agent_model_available("", ["a/b"])
        get_config.assert_not_called()

    def test_raises_when_both_unset(self):
        with no_site_model(), pytest.raises(AgentOverrideError, match="no system default is configured"):
            ensure_agent_model_available("", [])

    def test_passes_when_every_repository_sets_a_model(self):
        with no_site_model(**{"a/b": "openrouter:m", "c/d": "openrouter:n"}):
            ensure_agent_model_available("", ["a/b", "c/d"])

    def test_names_only_the_repositories_that_set_none(self):
        with no_site_model(**{"a/b": "openrouter:m"}), pytest.raises(AgentOverrideError) as err:
            ensure_agent_model_available("", ["a/b", "c/d"])
        assert "set none in .daiv.yml: c/d." in str(err.value)

    def test_leaves_a_repository_it_cannot_read_to_the_run(self, caplog):
        with no_site_model() as get_config:
            get_config.side_effect = RuntimeError("platform down")
            ensure_agent_model_available("", ["a/b"])
        assert "a/b" in caplog.text


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("openrouter:anthropic/claude-sonnet-5.5", True),
        ("off:anthropic/claude-sonnet-5.5", False),
        ("nokey:anthropic/claude-sonnet-5.5", False),
        ("nopesuch:model-x", False),
        ("openrouter:", False),
        ("", False),
    ],
)
@pytest.mark.usefixtures("model_providers")
def test_is_usable_default(model, expected):
    assert is_usable_default(model) is expected
