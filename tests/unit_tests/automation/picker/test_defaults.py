from unittest.mock import patch

import pytest

from automation.picker.defaults import AgentDefault
from codebase.repo_config import RepositoryConfig
from core.site_settings import site_settings
from tests.unit_tests.conftest import site_snapshot

SITE_MODEL = "openrouter:anthropic/claude-sonnet-5.5"
REPO_MODEL = "openrouter:z-ai/glm-5.2"

pytestmark = pytest.mark.usefixtures("model_providers")


@pytest.fixture
def site(monkeypatch):
    def _set(model=SITE_MODEL, level="medium"):
        snapshot = site_snapshot(agent_model_name=model, agent_thinking_level=level)
        monkeypatch.setattr(type(site_settings), "snapshot", lambda self: snapshot)

    return _set


def for_repository(**agent) -> AgentDefault:
    with patch.object(RepositoryConfig, "get_config", return_value=RepositoryConfig(models={"agent": agent})):
        return AgentDefault.for_repository("acme/shop")


@pytest.mark.parametrize(
    ("repo_agent", "expected"),
    [
        ({}, AgentDefault("site", SITE_MODEL, "medium")),
        ({"model": REPO_MODEL}, AgentDefault("repository", REPO_MODEL, "medium")),
        ({"model": REPO_MODEL, "thinking_level": "high"}, AgentDefault("repository", REPO_MODEL, "high")),
        ({"thinking_level": "high"}, AgentDefault("site", SITE_MODEL, "high")),
        ({"model": REPO_MODEL, "thinking_level": None}, AgentDefault("repository", REPO_MODEL, "")),
        ({"model": "off:some-model"}, AgentDefault("repository", "off:some-model", "medium", usable=False)),
        ({"model": "nokey:some-model"}, AgentDefault("repository", "nokey:some-model", "medium", usable=False)),
    ],
    ids=[
        "nothing-set",
        "a-model",
        "a-model-and-a-level",
        "a-level-alone",
        "a-null-level-turns-thinking-off",
        "a-disabled-provider",
        "a-provider-without-a-key",
    ],
)
def test_a_repositorys_default_names_who_sets_the_model(site, repo_agent, expected):
    site()

    assert for_repository(**repo_agent) == expected


@pytest.mark.parametrize("model", ["", "off:some-model", "nokey:some-model", "unknown:some-model"])
def test_a_site_model_no_run_can_use_is_no_default(site, model):
    site(model=model)

    assert AgentDefault.for_site() == AgentDefault("", "", "medium")


def test_a_repository_model_stands_without_a_site_default(site):
    site(model="", level="")

    assert for_repository(model=REPO_MODEL) == AgentDefault("repository", REPO_MODEL, "")


@pytest.mark.parametrize(
    ("model", "level", "expected"),
    [
        ("", "", AgentDefault("", "", "")),
        ("", "high", AgentDefault("", "", "high")),
        (REPO_MODEL, "", AgentDefault("account", REPO_MODEL, "")),
        ("off:some-model", "high", AgentDefault("account", "off:some-model", "high", usable=False)),
    ],
)
def test_a_service_accounts_default(service_account, model, level, expected):
    service_account.default_agent_model = model
    service_account.default_agent_thinking_level = level

    assert AgentDefault.for_account(service_account) == expected
