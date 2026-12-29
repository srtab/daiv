from django.urls import reverse

import pytest
from skills.services import skill_subagents

from core.models import Provider, SiteConfiguration

MODELS_URL = reverse("skills:models", kwargs={"name": "code-review"})
SKILL_FIELD = "agent_skill_models__code-review"
SECURITY_FIELD = "agent_subagent_models__cr-security"


@pytest.fixture
def usable_openai(db):
    provider = Provider.objects.get(slug="openai")
    provider.api_key = "k"
    provider.is_enabled = True
    provider.save()
    return provider


def _post(client, **fields):
    data = {SKILL_FIELD: "", **{f"agent_subagent_models__{s.name}": "" for s in skill_subagents("code-review")}}
    return client.post(MODELS_URL, {**data, **fields})


@pytest.mark.django_db
def test_the_tab_lists_the_skill_and_each_detector(admin_client):
    content = admin_client.get(MODELS_URL).content.decode()

    assert f'name="{SKILL_FIELD}"' in content
    for detector in skill_subagents("code-review"):
        assert f'name="agent_subagent_models__{detector.name}"' in content
    assert "Save changes" in content


@pytest.mark.django_db
def test_the_tab_loads_the_scripts_it_calls(admin_client):
    content = admin_client.get(MODELS_URL).content.decode()

    for script in ("core/js/unsaved-edits.js", "automation/js/agent-picker.js", "configuration/js/skill-models.js"):
        assert f'{script}"' in content


def test_the_detectors_are_read_from_the_code_review_charters():
    names = [detector.name for detector in skill_subagents("code-review")]

    assert "cr-security" in names
    assert all(detector.summary and not detector.summary.endswith(".") for detector in skill_subagents("code-review"))
    assert skill_subagents("plan") == ()


@pytest.mark.django_db
def test_saving_writes_the_entries_beside_the_others(admin_client, usable_openai):
    config = SiteConfiguration.objects.get_instance()
    config.agent_skill_models = {"plan": "openai:gpt-5.4-mini"}
    config.agent_subagent_models = {"explore": "openai:gpt-5.4-mini"}
    config.save()

    response = _post(admin_client, **{SKILL_FIELD: "openai:gpt-5.4", SECURITY_FIELD: "openai:gpt-5.4"})

    assert response.status_code == 302
    assert response.url == MODELS_URL
    config = SiteConfiguration.objects.get_instance()
    assert config.agent_skill_models == {"plan": "openai:gpt-5.4-mini", "code-review": "openai:gpt-5.4"}
    assert config.agent_subagent_models == {"explore": "openai:gpt-5.4-mini", "cr-security": "openai:gpt-5.4"}


@pytest.mark.django_db
def test_saving_a_level_without_a_model_stores_it(admin_client):
    response = _post(admin_client, **{f"{SECURITY_FIELD}__thinking": "xhigh"})

    assert response.status_code == 302
    assert SiteConfiguration.objects.get_instance().agent_subagent_models == {
        "cr-security": {"thinking_level": "xhigh"}
    }


@pytest.mark.django_db
def test_saving_off_without_a_model_stores_off(admin_client):
    _post(admin_client, **{f"{SKILL_FIELD}__thinking": "off"})

    assert SiteConfiguration.objects.get_instance().agent_skill_models == {"code-review": {"thinking_level": "off"}}


@pytest.mark.django_db
def test_saving_a_model_and_level_stores_an_object(admin_client, usable_openai):
    _post(admin_client, **{SKILL_FIELD: "openai:gpt-5.4", f"{SKILL_FIELD}__thinking": "high"})

    assert SiteConfiguration.objects.get_instance().agent_skill_models == {
        "code-review": {"model": "openai:gpt-5.4", "thinking_level": "high"}
    }


@pytest.mark.django_db
def test_clearing_both_fields_removes_the_entry(admin_client):
    config = SiteConfiguration.objects.get_instance()
    config.agent_subagent_models = {"cr-security": {"thinking_level": "low"}}
    config.save()

    _post(admin_client)

    assert "cr-security" not in SiteConfiguration.objects.get_instance().agent_subagent_models


@pytest.mark.django_db
def test_an_unknown_level_is_rejected(admin_client):
    response = _post(admin_client, **{f"{SECURITY_FIELD}__thinking": "extreme"})

    assert response.status_code == 200
    assert response.context["form"].errors
    assert "Unknown thinking level: extreme." in response.content.decode()
    assert SiteConfiguration.objects.get_instance().agent_subagent_models == {}


@pytest.mark.django_db
def test_a_stored_level_seeds_the_row_s_picker(admin_client):
    config = SiteConfiguration.objects.get_instance()
    config.agent_subagent_models = {"cr-security": {"thinking_level": "high"}}
    config.save()

    form = admin_client.get(MODELS_URL).context["form"]

    picker = form.fields["agent_subagent_models__cr-security"].widget.get_context("x", "", {})["widget"]["picker"]
    assert picker.with_effort and picker.allow_off
    assert picker.thinking_level == "high"
    assert form.fields["agent_subagent_models__cr-security__thinking"].initial == "high"


@pytest.mark.django_db
def test_a_detector_row_shows_the_skills_level_as_its_default(admin_client):
    config = SiteConfiguration.objects.get_instance()
    config.agent_skill_models = {"code-review": {"thinking_level": "medium"}}
    config.save()

    form = admin_client.get(MODELS_URL).context["form"]

    assert form.fields["agent_subagent_models__cr-security"].widget.default_thinking == "medium"


@pytest.mark.django_db
def test_a_model_no_provider_serves_saves_nothing(admin_client):
    response = _post(admin_client, **{SKILL_FIELD: "nosuch:model"})

    assert response.status_code == 200
    assert "Unsupported model" in response.content.decode()
    assert SiteConfiguration.objects.get_instance().agent_skill_models == {}


@pytest.mark.django_db
def test_an_entry_whose_provider_went_away_is_flagged(admin_client, usable_openai):
    config = SiteConfiguration.objects.get_instance()
    config.agent_skill_models = {"code-review": "openai:gpt-5.4"}
    config.save()
    usable_openai.is_enabled = False
    usable_openai.save()

    content = admin_client.get(MODELS_URL).content.decode()

    assert "agent-pill--stale" in content
    assert "gpt-5.4 is no longer available. This skill uses the run’s model until you pick another." in content


@pytest.mark.django_db
def test_a_detectors_entry_whose_provider_went_away_names_what_it_inherits(admin_client, usable_openai):
    Provider.objects.filter(slug="zai").update(is_enabled=False)
    Provider.invalidate_cache()
    config = SiteConfiguration.objects.get_instance()
    config.agent_skill_models = {"code-review": "openai:gpt-5.4"}
    config.agent_subagent_models = {"cr-security": "nosuch:old", "cr-tests": {"thinking_level": "low"}}
    config.save()

    content = admin_client.get(MODELS_URL).content.decode()

    assert "old is no longer available. This detector uses the skill’s model until you pick another." in content
    assert "Skill’s: gpt-5.4" in content
    assert content.count("no longer available. This") == 1


@pytest.mark.django_db
def test_an_entry_stored_without_its_provider_is_seeded_as_the_picker_posts_it(admin_client, usable_openai):
    """The picker posts an empty value for a seed with no ``provider:`` prefix, which would clear the entry."""
    config = SiteConfiguration.objects.get_instance()
    config.agent_subagent_models = {"cr-tests": "gpt-5.4"}
    config.save()

    seeded = admin_client.get(MODELS_URL).context["form"]["agent_subagent_models__cr-tests"].value()
    _post(admin_client, **{"agent_subagent_models__cr-tests": seeded, SECURITY_FIELD: "openai:gpt-5.4"})

    assert seeded == "openai:gpt-5.4"
    assert SiteConfiguration.objects.get_instance().agent_subagent_models == {
        "cr-tests": "gpt-5.4",
        "cr-security": "openai:gpt-5.4",
    }


@pytest.mark.django_db
def test_the_skill_s_map_locked_by_its_variable_leaves_the_detectors_editable(admin_client, usable_openai, monkeypatch):
    from core import site_settings as ss_module

    monkeypatch.setenv("DAIV_AGENT_SKILL_MODELS", '{"code-review": "openai:gpt-5.4-mini"}')
    ss_module._docker_secret_cache.clear()

    content = admin_client.get(MODELS_URL).content.decode()
    _post(admin_client, **{SKILL_FIELD: "openai:gpt-5.4", SECURITY_FIELD: "openai:gpt-5.4"})

    assert "fix the skill’s model. To edit it here, unset DAIV_AGENT_SKILL_MODELS." in content
    assert f'name="{SKILL_FIELD}"' not in content
    assert "Save changes" in content
    config = SiteConfiguration.objects.get_instance()
    assert config.agent_skill_models == {}
    assert config.agent_subagent_models == {"cr-security": "openai:gpt-5.4"}


@pytest.mark.django_db
def test_the_detectors_map_locked_by_its_variable_leaves_the_skill_editable(admin_client, monkeypatch):
    monkeypatch.setenv("DAIV_AGENT_SUBAGENT_MODELS", "{}")

    content = admin_client.get(MODELS_URL).content.decode()

    assert "fix the detectors’ models. To edit them here, unset DAIV_AGENT_SUBAGENT_MODELS." in content
    assert f'name="{SKILL_FIELD}"' in content
    assert f'name="{SECURITY_FIELD}"' not in content
    assert "Save changes" in content


@pytest.mark.django_db
def test_both_maps_locked_name_both_variables_and_leave_nothing_to_save(admin_client, monkeypatch):
    monkeypatch.setenv("DAIV_AGENT_SKILL_MODELS", "{}")
    monkeypatch.setenv("DAIV_AGENT_SUBAGENT_MODELS", "{}")

    content = admin_client.get(MODELS_URL).content.decode()

    assert "unset DAIV_AGENT_SKILL_MODELS, DAIV_AGENT_SUBAGENT_MODELS." in content
    assert "Save changes" not in content


@pytest.mark.django_db
def test_a_locked_row_keeps_its_level_when_the_form_comes_back_with_errors(admin_client, monkeypatch):
    from core import site_settings as ss_module

    monkeypatch.setenv("DAIV_AGENT_SUBAGENT_MODELS", '{"cr-security": {"thinking_level": "high"}}')
    ss_module._docker_secret_cache.clear()

    form = _post(admin_client, **{f"{SKILL_FIELD}__thinking": "extreme"}).context["form"]

    assert form.errors
    picker = form.fields[SECURITY_FIELD].widget.get_context("x", "", {})["widget"]["picker"]
    assert picker.thinking_level == "high"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("field", "subtitle"),
    [
        (SKILL_FIELD, "The skill, and every detector without a model of its own"),
        (SECURITY_FIELD, "Only cr-security, in every run"),
    ],
)
def test_each_picker_says_what_a_change_affects(admin_client, field, subtitle):
    form = admin_client.get(MODELS_URL).context["form"]

    assert form.fields[field].widget.subtitle == subtitle


@pytest.mark.django_db
def test_the_tab_is_for_admins_only(client, member_user):
    client.force_login(member_user)

    assert client.get(MODELS_URL).status_code == 403
