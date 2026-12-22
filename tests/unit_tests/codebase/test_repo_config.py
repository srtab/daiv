from unittest.mock import patch

import pytest
import yaml
from pydantic import ValidationError

from core.model_choice import ModelChoice
from core.site_settings import site_settings


def test_repo_config_ignores_legacy_sandbox_block():
    """A repo with a legacy `sandbox:` block in .daiv.yml still parses; the
    block is silently dropped after this redesign. Users are expected to
    recreate the configuration via the SandboxEnvironment UI."""
    from codebase.repo_config import RepositoryConfig

    yaml_data = {"default_branch": "main", "sandbox": {"base_image": "python:3.14", "memory_bytes": 2 * 2**30}}
    config = RepositoryConfig(**yaml_data)
    assert not hasattr(config, "sandbox"), "sandbox field should be removed"
    assert config.default_branch == "main"


def test_the_model_and_attempt_defaults_hold_nothing_from_the_site():
    """The resolver takes an unset value from the site snapshot, so a config that copied the site in at load time
    would pin a stale value into every run the cached entry serves."""
    from codebase.repo_config import RepositoryConfig

    site = {
        "agent_model_name": "site-model",
        "agent_fallback_model_name": "site-fallback",
        "agent_thinking_level": "high",
        "diff_to_metadata_model_name": "site-d2m",
        "diff_to_metadata_fallback_model_name": "site-d2m-fallback",
        "pipeline_watch_max_attempts": 1,
    }
    with patch.multiple(site_settings, **site):
        config = RepositoryConfig()

    assert config.models.model_dump() == {
        "agent": {"model": None, "fallback_model": None, "thinking_level": None},
        "diff_to_metadata": {"model": None, "fallback_model": None},
        "skills": {},
        "subagents": {},
    }
    assert config.pipeline_watch.max_attempts is None
    assert config.model_fields_set == set()


def test_memory_section_defaults_enabled():
    from codebase.repo_config import RepositoryConfig

    config = RepositoryConfig()
    assert config.memory.enabled is True


def test_memory_section_can_be_disabled():
    from codebase.repo_config import RepositoryConfig

    config = RepositoryConfig(**{"memory": {"enabled": False}})
    assert config.memory.enabled is False


def test_checkout_section_is_off_by_default():
    from codebase.repo_config import RepositoryConfig

    checkout = RepositoryConfig().checkout
    assert (checkout.submodules, checkout.lfs) == (False, False)


def test_checkout_section_turns_submodules_and_lfs_on_from_yaml():
    from io import StringIO

    import yaml

    from codebase.repo_config import RepositoryConfig

    loaded = yaml.safe_load(StringIO("checkout:\n  submodules: true\n  lfs: true\n"))

    checkout = RepositoryConfig(**loaded).checkout
    assert (checkout.submodules, checkout.lfs) == (True, True)


def test_review_status_is_on_unless_the_repository_turns_it_off():
    from codebase.repo_config import RepositoryConfig

    assert RepositoryConfig().pull_request_assistant.review_status is True
    off = RepositoryConfig(**yaml.safe_load("pull_request_assistant:\n  review_status: false\n"))
    assert off.pull_request_assistant.review_status is False


def test_pipeline_watch_defaults_leave_the_cap_to_the_site():
    from codebase.repo_config import RepositoryConfig

    config = RepositoryConfig()
    assert config.pipeline_watch.enabled is True
    assert config.pipeline_watch.max_attempts is None


def test_pipeline_watch_a_repo_can_disable_the_watch():
    from codebase.repo_config import RepositoryConfig

    config = RepositoryConfig(**{"pipeline_watch": {"enabled": False}})
    assert config.pipeline_watch.enabled is False
    assert config.pipeline_watch.max_attempts is None


def test_pipeline_watch_a_repo_can_tighten_the_attempt_cap():
    from codebase.repo_config import RepositoryConfig

    config = RepositoryConfig(**{"pipeline_watch": {"max_attempts": 1}})
    assert config.pipeline_watch.max_attempts == 1
    assert config.pipeline_watch.enabled is True


def test_hooks_before_publish_parses_list():
    from codebase.repo_config import RepositoryConfig

    config = RepositoryConfig.model_validate({"hooks": {"before_publish": ["make lint", " make test "]}})

    assert config.hooks.before_publish == ("make lint", "make test")


def test_hooks_before_publish_defaults_to_none():
    from codebase.repo_config import RepositoryConfig

    assert RepositoryConfig.model_validate({}).hooks.before_publish is None


def test_hooks_before_publish_keeps_empty_list():
    from codebase.repo_config import RepositoryConfig

    assert RepositoryConfig.model_validate({"hooks": {"before_publish": []}}).hooks.before_publish == ()


def test_hooks_before_publish_rejects_blank_command():
    from codebase.repo_config import RepositoryConfig

    with pytest.raises(ValidationError):
        RepositoryConfig.model_validate({"hooks": {"before_publish": ["make test", "  "]}})


def test_hooks_before_publish_rejects_more_than_ten_commands():
    from codebase.repo_config import RepositoryConfig

    with pytest.raises(ValidationError):
        RepositoryConfig.model_validate({"hooks": {"before_publish": [f"make check-{n}" for n in range(11)]}})


def test_skill_and_subagent_models_load_as_name_to_spec_maps_without_unset_entries():
    from codebase.repo_config import RepositoryConfig

    config = RepositoryConfig(
        models={
            "skills": {"code-review": "openrouter:anthropic/claude-sonnet-5.5", "plan": None},
            "subagents": {"cr-security": "openrouter:anthropic/claude-opus-5.5", "cr-tests": ""},
        }
    )

    assert config.models.skills == {"code-review": ModelChoice(model="openrouter:anthropic/claude-sonnet-5.5")}
    assert config.models.subagents == {"cr-security": ModelChoice(model="openrouter:anthropic/claude-opus-5.5")}


def test_model_entries_accept_a_string_or_a_model_and_level():
    from codebase.repo_config import RepositoryConfig

    config = RepositoryConfig.model_validate({
        "models": {
            "subagents": {
                "cr-security": {"thinking_level": "HIGH"},
                "cr-tests": "openrouter:z-ai/glm-5.2",
                "cr-correctness": {"model": "openrouter:anthropic/claude-opus-5.5", "thinking_level": "xhigh"},
            }
        }
    })

    assert config.models.subagents == {
        "cr-security": ModelChoice(thinking_level="high"),
        "cr-tests": ModelChoice(model="openrouter:z-ai/glm-5.2"),
        "cr-correctness": ModelChoice("openrouter:anthropic/claude-opus-5.5", "xhigh"),
    }


def test_an_unknown_level_drops_only_that_field_and_keeps_the_file():
    from codebase.repo_config import RepositoryConfig

    config = RepositoryConfig.model_validate({
        "models": {"skills": {"code-review": {"model": "x:y", "thinking_level": "extreme"}}},
        "memory": {"enabled": False},
    })

    assert config.models.skills == {"code-review": ModelChoice(model="x:y")}
    assert config.memory.enabled is False


def test_an_unusable_model_spec_does_not_drop_the_rest_of_the_file(mock_repo_client):
    from codebase.repo_config import RepositoryConfig

    mock_repo_client.get_repository_file.return_value = (
        "default_branch: develop\n"
        "suggest_context_file: false\n"
        "models:\n"
        "  skills:\n"
        "    code-review: nosuchprovider:model\n"
        "  subagents:\n"
        "    cr-tests: nosuchprovider:model\n"
    )
    repo_id = "group/bad-model-spec"
    try:
        config = RepositoryConfig.get_config(repo_id)
    finally:
        RepositoryConfig.invalidate_cache(repo_id)

    assert (config.default_branch, config.suggest_context_file) == ("develop", False)
    assert config.models.skills == {"code-review": ModelChoice(model="nosuchprovider:model")}
    assert config.models.subagents == {"cr-tests": ModelChoice(model="nosuchprovider:model")}


@pytest.mark.parametrize(
    ("models_yaml", "skills"),
    [
        ("  skills:\n    # code-review: fake:review\n", {}),
        ("  skills:\n    code-review: 5\n    plan: fake:plan\n", {"plan": ModelChoice(model="fake:plan")}),
        ("  skills: [code-review]\n", {}),
    ],
    ids=["no-entries", "a-non-string-spec", "not-a-mapping"],
)
def test_a_malformed_models_map_does_not_drop_the_rest_of_the_file(mock_repo_client, models_yaml, skills):
    from codebase.repo_config import RepositoryConfig

    mock_repo_client.get_repository_file.return_value = "suggest_context_file: false\nmodels:\n" + models_yaml
    repo_id = "group/malformed-models-map"
    try:
        config = RepositoryConfig.get_config(repo_id)
    finally:
        RepositoryConfig.invalidate_cache(repo_id)

    assert (config.suggest_context_file, config.models.skills) == (False, skills)


def test_an_unquoted_off_level_in_yaml_is_the_off_level():
    from io import StringIO

    import yaml

    from codebase.repo_config import RepositoryConfig

    loaded = yaml.safe_load(StringIO("models:\n  skills:\n    code-review:\n      thinking_level: off\n"))

    assert RepositoryConfig(**loaded).models.skills == {"code-review": ModelChoice(thinking_level="off")}


@pytest.fixture
def repo_id():
    from codebase.repo_config import RepositoryConfig

    repo_id = "group/allowlist"
    RepositoryConfig.invalidate_cache(repo_id)
    yield repo_id
    RepositoryConfig.invalidate_cache(repo_id)


def _load(mock_repo_client, repo_id: str, content: str):
    from codebase.repo_config import RepositoryConfig

    mock_repo_client.get_repository_file.return_value = content
    return RepositoryConfig.get_config(repo_id)


def test_a_bad_value_elsewhere_in_the_file_keeps_the_allowlist(mock_repo_client, repo_id):
    config = _load(mock_repo_client, repo_id, "allowed_usernames: [alice]\nsuggest_context_file: [oops]\n")

    assert (config.is_user_allowed("Alice"), config.is_user_allowed("mallory")) == (True, False)


@pytest.mark.parametrize("allowlist", ["alice", "[{name: alice}]", ""], ids=["a-scalar", "a-mapping", "null"])
def test_an_allowlist_that_does_not_parse_allows_no_one(mock_repo_client, repo_id, allowlist):
    config = _load(mock_repo_client, repo_id, f"allowed_usernames: {allowlist}\n")

    assert config.is_user_allowed("alice") is False


def test_an_unquoted_numeric_username_is_a_username(mock_repo_client, repo_id):
    config = _load(mock_repo_client, repo_id, "allowed_usernames: [alice, 1234]\n")

    assert (config.is_user_allowed("1234"), config.is_user_allowed("alice"), config.is_user_allowed("bob")) == (
        True,
        True,
        False,
    )


@pytest.mark.parametrize(
    "content",
    ["allowed_usernames: [alice\n", "allowed_usernames:\n\t- alice\n", "- alice\n"],
    ids=["unclosed-list", "tab-indent", "not-a-mapping"],
)
def test_a_file_that_does_not_parse_allows_no_one(mock_repo_client, repo_id, content):
    config = _load(mock_repo_client, repo_id, content)

    assert config.is_user_allowed("alice") is False


def test_a_file_that_is_not_utf8_allows_no_one(mock_repo_client, repo_id):
    from codebase.repo_config import RepositoryConfig

    mock_repo_client.get_repository_file.side_effect = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    assert RepositoryConfig.get_config(repo_id).is_user_allowed("alice") is False


def test_a_file_holding_only_comments_is_the_defaults(mock_repo_client, repo_id):
    config = _load(mock_repo_client, repo_id, "# allowed_usernames: [alice]\n")

    assert config.is_user_allowed("anyone") is True


def test_a_cached_unreadable_allowlist_still_allows_no_one(mock_repo_client, repo_id):
    from codebase.repo_config import RepositoryConfig

    _load(mock_repo_client, repo_id, "allowed_usernames: alice\n")
    cached = RepositoryConfig.get_config(repo_id)

    assert mock_repo_client.get_repository_file.call_count == 1
    assert cached.is_user_allowed("alice") is False


def test_an_offline_read_caches_nothing(mock_repo_client, repo_id):
    from codebase.repo_config import RepositoryConfig

    RepositoryConfig.get_config(repo_id, offline=True)
    config = _load(mock_repo_client, repo_id, "allowed_usernames: [alice]\n")

    assert config.is_user_allowed("mallory") is False
