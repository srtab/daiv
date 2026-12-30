import json
import logging
from ipaddress import ip_network
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from django.db import models

import pytest
from pydantic import SecretStr

from core.model_choice import ModelChoice
from core.models import SiteConfiguration
from core.site_settings import NETWORK_LIST_FIELDS, SiteSettings, _docker_secret_cache


@pytest.fixture
def ss():
    return SiteSettings()


class TestDefaults:
    def test_returns_default_when_no_env_or_db(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(agent_recursion_limit=None)):
            assert ss.agent_recursion_limit == 500

    def test_returns_default_for_boolean(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(web_search_enabled=None)):
            assert ss.web_search_enabled is True

    def test_searxng_is_opt_in_with_a_bounded_default_timeout(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert ss.web_search_engine == "duckduckgo"
            assert ss.web_search_searxng_url is None
            assert ss.web_search_searxng_timeout_seconds == 15

    def test_a_shared_session_holds_five_repositories_by_default(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(jobs_max_session_repositories=None)):
            assert ss.jobs_max_session_repositories == 5

    def test_a_hand_off_takes_twenty_repositories_by_default(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(jobs_max_handoff_repositories=None)):
            assert ss.jobs_max_handoff_repositories == 20

    def test_returns_default_for_string(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(web_search_engine=None)):
            assert ss.web_search_engine == "duckduckgo"


class TestDbOverride:
    def test_db_value_overrides_default(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(agent_recursion_limit=200)):
            assert ss.agent_recursion_limit == 200

    def test_db_none_falls_to_default(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(agent_recursion_limit=None)):
            assert ss.agent_recursion_limit == 500

    def test_db_empty_string_falls_to_default(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(agent_model_name="")):
            assert ss.agent_model_name == "openrouter:anthropic/claude-sonnet-5.5"


class TestEnvOverride:
    def test_env_overrides_db_and_default(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_RECURSION_LIMIT", "999")
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(agent_recursion_limit=200)):
            assert ss.agent_recursion_limit == 999

    def test_env_override_bool(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_WEB_SEARCH_ENABLED", "false")
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(web_search_enabled=True)):
            assert ss.web_search_enabled is False

    def test_env_override_float(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_SANDBOX_TIMEOUT", "30.5")
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(sandbox_timeout=600)):
            assert ss.sandbox_timeout == 30.5

    def test_env_override_session_repository_limit(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_JOBS_MAX_SESSION_REPOSITORIES", "7")
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(jobs_max_session_repositories=3)):
            assert ss.jobs_max_session_repositories == 7

    def test_env_override_hand_off_repository_limit(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "30")
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(jobs_max_handoff_repositories=3)):
            assert ss.jobs_max_handoff_repositories == 30

    def test_env_override_small_int(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_PIPELINE_WATCH_MAX_ATTEMPTS", "2")
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(pipeline_watch_max_attempts=5)):
            assert ss.pipeline_watch_max_attempts == 2

    def test_every_configurable_int_field_coerces_from_the_environment(self, ss, monkeypatch):
        """An uncoerced field yields a ``str``, and the arithmetic downstream raises ``TypeError``
        rather than misbehaving visibly, so pin the whole family rather than one member."""
        from django.db import models

        for name in ss.FIELD_DEFAULTS:
            field = SiteConfiguration._meta.get_field(name)
            if not isinstance(field, models.IntegerField) or isinstance(field, models.BooleanField):
                continue
            monkeypatch.setenv(ss.get_env_var_name(name), "7")
            with patch.object(SiteConfiguration, "get_cached", return_value=None):
                assert getattr(ss, name) == 7, f"{name} ({type(field).__name__}) was not coerced"

    def test_api_key_env_override_uses_custom_name(self, ss, monkeypatch):
        monkeypatch.setenv("ALLAUTH_CLIENT_SECRET", "sk-test-env")
        mock_config = MagicMock()
        mock_config.auth_client_secret = "sk-from-db"  # noqa: S105
        with patch.object(SiteConfiguration, "get_cached", return_value=mock_config):
            result = ss.auth_client_secret
            assert isinstance(result, SecretStr)
            assert result.get_secret_value() == "sk-test-env"


@pytest.mark.parametrize("field", ["agent_thinking_level", "agent_max_thinking_level"])
class TestThinkingLevelOff:
    def test_an_empty_value_in_the_database_disables_thinking(self, ss, field):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(**{field: ""})):
            assert getattr(ss, field) == ""

    def test_a_null_value_in_the_database_uses_the_default(self, ss, field):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(**{field: None})):
            assert getattr(ss, field) == ss.FIELD_DEFAULTS[field]


@pytest.mark.parametrize("field", ["agent_thinking_level", "agent_fallback_thinking_level", "agent_max_thinking_level"])
@pytest.mark.parametrize(
    ("env_value", "level"), [("", ""), ("off", ""), ("OFF", ""), (" off ", ""), ("High", "high"), (" xhigh ", "xhigh")]
)
def test_an_environment_thinking_level_ignores_case_and_off_disables_thinking(ss, field, env_value, level, monkeypatch):
    monkeypatch.setenv(ss.get_env_var_name(field), env_value)
    with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(**{field: "low"})):
        assert getattr(ss, field) == level


def test_an_empty_fallback_thinking_level_still_uses_the_default(ss):
    with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(agent_fallback_thinking_level="")):
        assert ss.agent_fallback_thinking_level == ss.FIELD_DEFAULTS["agent_fallback_thinking_level"]


class TestTimeZone:
    def test_the_default_is_lisbon(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert ss.time_zone == "Europe/Lisbon"
            assert ss.tzinfo == ZoneInfo("Europe/Lisbon")

    def test_a_saved_zone_is_the_instance_zone(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration(time_zone="Europe/Berlin")):
            assert ss.tzinfo == ZoneInfo("Europe/Berlin")

    def test_the_environment_wins_and_locks_the_field(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_TIME_ZONE", "America/New_York")
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration(time_zone="Europe/Berlin")):
            assert ss.tzinfo == ZoneInfo("America/New_York")
        assert ss.is_env_locked("time_zone")

    def test_resolve_reads_the_given_row_instead_of_the_cached_one(self, ss):
        with patch.object(SiteConfiguration, "get_cached") as get_cached:
            assert ss.resolve("time_zone", lambda: SiteConfiguration(time_zone="Asia/Tokyo")) == "Asia/Tokyo"
            assert ss.resolve("time_zone", lambda: None) == "Europe/Lisbon"
        get_cached.assert_not_called()


class TestReaderLanguage:
    @pytest.mark.parametrize(
        ("instance_default", "account_language", "expected"),
        [
            pytest.param(None, "", "en", id="nothing-chosen"),
            pytest.param("en", "pt", "pt", id="account-wins"),
            pytest.param("pt", "", "pt", id="instance-default"),
            pytest.param("pt", "xx", "pt", id="retired-account-language"),
            pytest.param("xx", "", "en", id="retired-instance-default"),
        ],
    )
    def test_reads_the_first_shipped_of_account_then_instance_then_english(
        self, ss, caplog, instance_default, account_language, expected
    ):
        config = SiteConfiguration(language=instance_default)
        with patch.object(SiteConfiguration, "get_cached", return_value=config):
            assert ss.reader_language(account_language) == expected

        assert not caplog.records

    def test_an_unreadable_configuration_reads_english_and_logs_an_error(self, ss, caplog):
        with patch.object(SiteConfiguration, "_fetch_from_cache_or_db", side_effect=ConnectionError("cache down")):
            assert ss.reader_language() == "en"

        assert [record.levelno for record in caplog.records] == [logging.ERROR]
        assert "Could not read the instance default" in caplog.text

    def test_an_unreadable_configuration_leaves_an_account_language_alone(self, ss):
        with patch.object(SiteConfiguration, "_fetch_from_cache_or_db", side_effect=ConnectionError("cache down")):
            assert ss.reader_language("pt") == "pt"

    def test_the_environment_sets_the_instance_default_and_locks_it(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_LANGUAGE", "pt")
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration(language="en")):
            assert ss.reader_language() == "pt"
        assert ss.is_env_locked("language")


class TestEnvLocked:
    def test_is_env_locked_true(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_MODEL_NAME", "x")
        assert ss.is_env_locked("agent_model_name") is True

    def test_is_env_locked_false(self, ss):
        assert ss.is_env_locked("agent_model_name") is False

    def test_is_env_locked_api_key_custom_name(self, ss, monkeypatch):
        monkeypatch.setenv("ALLAUTH_CLIENT_SECRET", "x")
        assert ss.is_env_locked("auth_client_secret") is True


class TestGetEnvVarName:
    def test_default_convention(self, ss):
        assert ss.get_env_var_name("agent_model_name") == "DAIV_AGENT_MODEL_NAME"

    def test_api_key_override(self, ss):
        assert ss.get_env_var_name("auth_client_secret") == "ALLAUTH_CLIENT_SECRET"


class TestGetDefaults:
    def test_returns_string_dict(self, ss):
        defaults = ss.get_defaults()
        assert isinstance(defaults, dict)
        assert defaults["agent_recursion_limit"] == "500"
        assert defaults["web_search_enabled"] == "True"


class TestDbUnavailable:
    def test_falls_back_to_default_when_db_unavailable(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=None):
            assert ss.agent_recursion_limit == 500

    def test_secret_returns_none_when_db_unavailable(self, ss, monkeypatch):
        monkeypatch.delenv("DAIV_WEB_SEARCH_API_KEY", raising=False)
        with patch.object(SiteConfiguration, "get_cached", return_value=None):
            assert ss.web_search_api_key is None


class TestDockerSecretOverride:
    def test_docker_secret_overrides_db_and_default(self, ss):
        mock_config = MagicMock()
        mock_config.auth_client_secret = "sk-from-db"  # noqa: S105
        mock_secret = patch("core.site_settings.get_docker_secret", return_value="sk-from-docker-secret")
        with mock_secret as mock_fn, patch.object(SiteConfiguration, "get_cached", return_value=mock_config):
            result = ss.auth_client_secret
            assert isinstance(result, SecretStr)
            assert result.get_secret_value() == "sk-from-docker-secret"
            mock_fn.assert_called_with("ALLAUTH_CLIENT_SECRET", default=None)

    def test_docker_secret_locks_field(self, ss):
        with patch("core.site_settings.get_docker_secret", return_value="sk-from-docker-secret") as mock_fn:
            assert ss.is_env_locked("auth_client_secret") is True
            mock_fn.assert_called_with("ALLAUTH_CLIENT_SECRET", default=None)

    def test_no_docker_secret_falls_through(self, ss):
        with (
            patch("core.site_settings.get_docker_secret", return_value=None),
            patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(agent_recursion_limit=200)),
        ):
            assert ss.agent_recursion_limit == 200


class TestEnvVarConventionForSecrets:
    def test_sandbox_api_key_uses_convention(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_SANDBOX_API_KEY", "sk-sandbox-test")
        mock_config = MagicMock()
        mock_config.sandbox_api_key = None
        with patch.object(SiteConfiguration, "get_cached", return_value=mock_config):
            result = ss.sandbox_api_key
            assert isinstance(result, SecretStr)
            assert result.get_secret_value() == "sk-sandbox-test"

    def test_web_search_api_key_uses_convention(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_WEB_SEARCH_API_KEY", "sk-search-test")
        mock_config = MagicMock()
        mock_config.web_search_api_key = None
        with patch.object(SiteConfiguration, "get_cached", return_value=mock_config):
            result = ss.web_search_api_key
            assert isinstance(result, SecretStr)
            assert result.get_secret_value() == "sk-search-test"


class TestParseEnvValueErrors:
    def test_invalid_int_raises_value_error(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_RECURSION_LIMIT", "abc")
        with (
            patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(agent_recursion_limit=None)),
            pytest.raises(ValueError, match="Cannot parse"),
        ):
            ss.agent_recursion_limit  # noqa: B018


class TestUnknownField:
    def test_raises_attribute_error(self, ss):
        with pytest.raises(AttributeError, match="no field"):
            ss.nonexistent_field  # noqa: B018


class TestWebFetchFallbackModel:
    @pytest.mark.parametrize("stored", [None, ""], ids=["nothing-set", "saved-empty"])
    def test_defaults_to_another_model_family_than_the_first_model(self, ss, stored):
        config = MagicMock(web_fetch_model_name=stored, web_fetch_fallback_model_name=stored)
        with patch.object(SiteConfiguration, "get_cached", return_value=config):
            assert ss.web_fetch_fallback_model_name == "openrouter:openai/gpt-6-luna"
            assert ss.web_fetch_model_name.startswith("openrouter:anthropic/")

    def test_the_variable_beats_the_saved_value(self, ss, monkeypatch):
        config = MagicMock(web_fetch_fallback_model_name="openai:saved")
        with patch.object(SiteConfiguration, "get_cached", return_value=config):
            assert ss.web_fetch_fallback_model_name == "openai:saved"

            monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", "openai:from-env")
            _docker_secret_cache.clear()

            assert ss.web_fetch_fallback_model_name == "openai:from-env"
            assert ss.is_env_locked("web_fetch_fallback_model_name")

    def test_a_variable_set_empty_turns_the_fallback_off(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", "")
        assert ss.web_fetch_fallback_model_name == ""


class TestMemoryDefaults:
    def test_memory_enabled_defaults_true(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(memory_enabled=None)):
            assert ss.memory_enabled is True

    def test_extraction_model_default(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(memory_extraction_model_name=None)):
            assert ss.memory_extraction_model_name == "openrouter:openai/gpt-6-luna"

    def test_extraction_fallback_model_default(self, ss):
        with patch.object(
            SiteConfiguration, "get_cached", return_value=MagicMock(memory_extraction_fallback_model_name=None)
        ):
            assert ss.memory_extraction_fallback_model_name == "openrouter:anthropic/claude-haiku-5.5"

    def test_consolidation_model_default_is_empty(self, ss):
        # Optional override: empty means "reuse the repository's agent model".
        with patch.object(
            SiteConfiguration, "get_cached", return_value=MagicMock(memory_consolidation_model_name=None)
        ):
            assert ss.memory_consolidation_model_name is None

    def test_threshold_and_budget_defaults(self, ss):
        cfg = MagicMock(
            memory_consolidation_min_pending=None,
            memory_consolidation_min_interval_hours=None,
            memory_max_lines=None,
            memory_max_bytes=None,
        )
        with patch.object(SiteConfiguration, "get_cached", return_value=cfg):
            assert ss.memory_consolidation_min_pending == 10
            assert ss.memory_consolidation_min_interval_hours == 24
            assert ss.memory_max_lines == 200
            assert ss.memory_max_bytes == 10_240

    def test_memory_enabled_env_override(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_MEMORY_ENABLED", "false")
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(memory_enabled=True)):
            assert ss.memory_enabled is False

    def test_max_lines_db_override(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=MagicMock(memory_max_lines=50)):
            assert ss.memory_max_lines == 50


def _value_from(source: str, name: str, default):
    """A value unlike ``name``'s default, as the database stores it or the environment spells it."""
    field = SiteConfiguration._meta.get_field(name)
    if name in NETWORK_LIST_FIELDS:
        return '["10.42.0.0/16"]' if source == "environment" else "10.42.0.0/16"
    if isinstance(field, models.JSONField):
        value = {"code-review": f"{source}-{name}"}
        return json.dumps(value) if source == "environment" else value
    if isinstance(field, models.BooleanField):
        value = not default
    elif isinstance(field, models.IntegerField):
        value = 4242
    elif isinstance(field, models.FloatField):
        value = 42.5
    else:
        value = f"{source}-{name}"
    if source == "environment":
        return str(value).lower()
    return value


class TestSnapshot:
    def test_searxng_environment_overrides_database_in_snapshot(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_WEB_SEARCH_ENGINE", "searxng")
        monkeypatch.setenv("DAIV_WEB_SEARCH_SEARXNG_URL", "http://searxng:8080/prefix/search")
        monkeypatch.setenv("DAIV_WEB_SEARCH_SEARXNG_TIMEOUT_SECONDS", "25")
        config = SiteConfiguration(
            web_search_engine="duckduckgo",
            web_search_searxng_url="https://old.example.com/search",
            web_search_searxng_timeout_seconds=10,
        )
        with patch.object(SiteConfiguration, "get_cached", return_value=config):
            snapshot = ss.snapshot()
        assert snapshot.web_search_engine == "searxng"
        assert snapshot.web_search_searxng_url == "http://searxng:8080/prefix/search"
        assert snapshot.web_search_searxng_timeout_seconds == 25
        assert ss.is_env_locked("web_search_searxng_url")
        assert ss.is_env_locked("web_search_searxng_timeout_seconds")

    @pytest.mark.parametrize("source", ["default", "database", "environment"])
    def test_agrees_with_attribute_access_from_one_configuration_read(self, ss, monkeypatch, source):
        db_values = {}
        for name, default in ss.FIELD_DEFAULTS.items():
            if source == "database":
                db_values[name] = _value_from(source, name, default)
            elif source == "environment":
                monkeypatch.setenv(ss.get_env_var_name(name), _value_from(source, name, default))

        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration(**db_values)) as get_cached:
            snapshot = ss.snapshot()
            assert get_cached.call_count == 1
            resolved = {name: getattr(ss, name) for name in ss.FIELD_DEFAULTS}

        assert {name: getattr(snapshot, name) for name in ss.FIELD_DEFAULTS} == resolved
        if source != "default":
            assert all(resolved[name] != default for name, default in ss.FIELD_DEFAULTS.items())

    def test_a_malformed_env_var_fails_only_reads_of_its_field(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_WEB_FETCH_TIMEOUT_SECONDS", "15s")

        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            snapshot = ss.snapshot()
            with pytest.raises(ValueError, match="Cannot parse") as from_attribute_access:
                ss.web_fetch_timeout_seconds  # noqa: B018

        errors = []
        for _ in range(2):
            with pytest.raises(ValueError, match="Cannot parse") as from_snapshot:
                snapshot.web_fetch_timeout_seconds  # noqa: B018
            assert type(from_snapshot.value) is type(from_attribute_access.value)
            errors.append(from_snapshot.value)
        assert errors[0] is not errors[1]
        assert errors[0].__cause__ is errors[1].__cause__
        others = {name: getattr(snapshot, name) for name in ss.FIELD_DEFAULTS if name != "web_fetch_timeout_seconds"}
        assert others == {name: value for name, value in ss.FIELD_DEFAULTS.items() if name in others}

    def test_the_repr_shows_a_malformed_field_instead_of_raising(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_WEB_FETCH_TIMEOUT_SECONDS", "15s")
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            snapshot = ss.snapshot()

        text = repr(snapshot)

        assert "web_fetch_timeout_seconds=_Unresolved(" in text
        assert f"agent_recursion_limit={ss.FIELD_DEFAULTS['agent_recursion_limit']!r}" in text


@pytest.mark.parametrize("field", ["agent_skill_models", "agent_subagent_models"])
class TestModelMaps:
    def test_defaults_to_an_empty_map(self, ss, field):
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert getattr(ss, field) == {}

    def test_a_json_object_in_the_environment_overrides_the_stored_map(self, ss, field, monkeypatch):
        monkeypatch.setenv(ss.get_env_var_name(field), '{"code-review": "openrouter:env/model"}')
        stored = SiteConfiguration(**{field: {"code-review": "openrouter:db/model", "plan": "openrouter:db/plan"}})
        with patch.object(SiteConfiguration, "get_cached", return_value=stored):
            assert getattr(ss, field) == {"code-review": ModelChoice(model="openrouter:env/model")}

    def test_a_null_or_empty_spec_in_the_environment_is_unset(self, ss, field, monkeypatch):
        monkeypatch.setenv(ss.get_env_var_name(field), '{"code-review": "openrouter:env/model", "plan": null, "x": ""}')
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert getattr(ss, field) == {"code-review": ModelChoice(model="openrouter:env/model")}

    def test_the_environment_takes_strings_and_objects(self, ss, field, monkeypatch):
        monkeypatch.setenv(ss.get_env_var_name(field), '{"explore": "a:b", "cr-tests": {"thinking_level": "low"}}')
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert dict(getattr(ss, field)) == {
                "explore": ModelChoice(model="a:b"),
                "cr-tests": ModelChoice(thinking_level="low"),
            }

    def test_a_stored_object_entry_resolves_to_a_choice(self, ss, field):
        stored = SiteConfiguration(**{field: {"code-review": {"thinking_level": "medium"}, "plan": "x:y"}})
        with patch.object(SiteConfiguration, "get_cached", return_value=stored):
            assert dict(getattr(ss, field)) == {
                "code-review": ModelChoice(thinking_level="medium"),
                "plan": ModelChoice(model="x:y"),
            }

    @pytest.mark.parametrize("raw", ["{not json", '["code-review"]', '{"code-review": 3}'])
    def test_a_malformed_environment_value_is_logged_and_treated_as_empty(self, ss, field, monkeypatch, caplog, raw):
        monkeypatch.setenv(ss.get_env_var_name(field), raw)
        stored = SiteConfiguration(**{field: {"code-review": "openrouter:db/model"}})
        with (
            patch.object(SiteConfiguration, "get_cached", return_value=stored),
            caplog.at_level(logging.ERROR, logger="daiv.core"),
        ):
            assert getattr(ss, field) == {}
        assert ss.get_env_var_name(field) in caplog.text

    def test_the_snapshot_map_is_read_only(self, ss, field):
        stored = SiteConfiguration(**{field: {"code-review": "openrouter:db/model"}})
        with patch.object(SiteConfiguration, "get_cached", return_value=stored):
            snapshot = ss.snapshot()

        with pytest.raises(TypeError):
            getattr(snapshot, field)["plan"] = ModelChoice(model="openrouter:other/model")
        assert getattr(stored, field) == {"code-review": "openrouter:db/model"}

    def test_the_default_map_cannot_be_mutated_through_the_snapshot(self, ss, field):
        with patch.object(SiteConfiguration, "get_cached", return_value=None):
            snapshot = ss.snapshot()

        with pytest.raises(TypeError):
            getattr(snapshot, field)["plan"] = ModelChoice(model="openrouter:other/model")
        assert ss.FIELD_DEFAULTS[field] == {}


class TestLegacyExploreModel:
    def test_the_old_explore_variable_is_read_as_the_explore_entry_and_logged_once(self, ss, monkeypatch, caplog):
        monkeypatch.setenv("DAIV_AGENT_EXPLORE_MODEL_NAME", "openrouter:legacy/explore")
        stored = SiteConfiguration(agent_subagent_models={"cr-tests": "openrouter:db/tests"})
        with (
            patch.object(SiteConfiguration, "get_cached", return_value=stored),
            caplog.at_level(logging.ERROR, logger="daiv.core"),
        ):
            models = ss.agent_subagent_models
            snapshot_models = ss.snapshot().agent_subagent_models

        assert (
            models
            == snapshot_models
            == {
                "cr-tests": ModelChoice(model="openrouter:db/tests"),
                "explore": ModelChoice(model="openrouter:legacy/explore"),
            }
        )
        assert [r.levelno for r in caplog.records if "DAIV_AGENT_EXPLORE_MODEL_NAME" in r.getMessage()] == [
            logging.ERROR
        ]

    def test_an_explore_entry_beats_the_old_variable(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_EXPLORE_MODEL_NAME", "openrouter:legacy/explore")
        monkeypatch.setenv("DAIV_AGENT_SUBAGENT_MODELS", '{"explore": "openrouter:env/explore"}')
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert ss.agent_subagent_models == {"explore": ModelChoice(model="openrouter:env/explore")}

    def test_a_level_only_explore_entry_still_gets_the_old_variables_model(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_EXPLORE_MODEL_NAME", "openrouter:legacy/explore")
        monkeypatch.setenv("DAIV_AGENT_SUBAGENT_MODELS", '{"explore": {"thinking_level": "low"}}')
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert ss.agent_subagent_models == {
                "explore": ModelChoice(model="openrouter:legacy/explore", thinking_level="low")
            }

    def test_the_skill_map_ignores_the_old_variable(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_EXPLORE_MODEL_NAME", "openrouter:legacy/explore")
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert ss.agent_skill_models == {}


class TestBrowserSettings:
    def test_the_browser_is_off_by_default_with_one_gib_and_one_cpu(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert ss.sandbox_browser_enabled is False
            assert ss.sandbox_browser_memory_bytes == 1_073_741_824
            assert ss.sandbox_browser_cpus == 1.0

    def test_environment_variables_override_the_browser_settings(self, ss, monkeypatch):
        monkeypatch.setenv("DAIV_SANDBOX_BROWSER_ENABLED", "true")
        monkeypatch.setenv("DAIV_SANDBOX_BROWSER_MEMORY_BYTES", "536870912")
        monkeypatch.setenv("DAIV_SANDBOX_BROWSER_CPUS", "0.5")
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            snapshot = ss.snapshot()
        assert snapshot.sandbox_browser_enabled is True
        assert snapshot.sandbox_browser_memory_bytes == 536_870_912
        assert snapshot.sandbox_browser_cpus == 0.5


class TestAllowedInternalNetworks:
    NETWORKS = (ip_network("10.20.0.0/16"), ip_network("fd00::/8"))

    def test_defaults_to_no_networks(self, ss):
        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration()):
            assert ss.allowed_internal_networks == ()

    def test_reads_one_stored_network_per_line(self, ss):
        stored = SiteConfiguration(allowed_internal_networks="10.20.0.0/16\nfd00::/8")
        with patch.object(SiteConfiguration, "get_cached", return_value=stored):
            assert ss.allowed_internal_networks == self.NETWORKS

    @pytest.mark.parametrize("raw", ['["10.20.0.0/16", "fd00::/8"]', '["::ffff:10.20.0.0/112", "fd00::/8"]'])
    def test_a_json_array_in_the_environment_overrides_the_stored_networks(self, ss, monkeypatch, raw):
        monkeypatch.setenv("DAIV_ALLOWED_INTERNAL_NETWORKS", raw)
        stored = SiteConfiguration(allowed_internal_networks="192.168.0.0/16")
        with patch.object(SiteConfiguration, "get_cached", return_value=stored):
            assert ss.allowed_internal_networks == self.NETWORKS

    def test_an_empty_environment_value_allows_no_networks(self, ss, monkeypatch, caplog):
        monkeypatch.setenv("DAIV_ALLOWED_INTERNAL_NETWORKS", "")
        stored = SiteConfiguration(allowed_internal_networks="192.168.0.0/16")
        with (
            patch.object(SiteConfiguration, "get_cached", return_value=stored),
            caplog.at_level(logging.ERROR, logger="daiv.core"),
        ):
            assert ss.allowed_internal_networks == ()
        assert caplog.records == []

    @pytest.mark.parametrize("raw", ["10.20.0.0/16", '"10.20.0.0/16"', '["10.0.0.1/8"]', '["intranet"]', "[8]"])
    def test_a_malformed_environment_value_is_logged_and_allows_no_networks(self, ss, monkeypatch, caplog, raw):
        monkeypatch.setenv("DAIV_ALLOWED_INTERNAL_NETWORKS", raw)
        stored = SiteConfiguration(allowed_internal_networks="192.168.0.0/16")
        with (
            patch.object(SiteConfiguration, "get_cached", return_value=stored),
            caplog.at_level(logging.ERROR, logger="daiv.core"),
        ):
            assert ss.allowed_internal_networks == ()
        assert "DAIV_ALLOWED_INTERNAL_NETWORKS" in caplog.text

    def test_a_malformed_stored_value_is_logged_and_allows_no_networks(self, ss, caplog):
        stored = SiteConfiguration(allowed_internal_networks="10.20.0.0/16\nintranet")
        with (
            patch.object(SiteConfiguration, "get_cached", return_value=stored),
            caplog.at_level(logging.ERROR, logger="daiv.core"),
        ):
            assert ss.allowed_internal_networks == ()
        assert "allowed_internal_networks" in caplog.text

    def test_the_snapshot_carries_the_networks(self, ss):
        stored = SiteConfiguration(allowed_internal_networks="10.20.0.0/16\nfd00::/8")
        with patch.object(SiteConfiguration, "get_cached", return_value=stored):
            assert ss.snapshot().allowed_internal_networks == self.NETWORKS
