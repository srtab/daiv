from __future__ import annotations

from django.urls import reverse
from django.utils.html import escapejs

import pytest
from bs4 import BeautifulSoup
from skills.models import Skill
from skills.services import SkillService

from core.model_choice import EMPTY_CHOICE, ModelChoice
from core.models import Provider, SiteConfiguration
from tests.unit_tests.conftest import write_skill

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("model_providers", "skill_roots")]

MODEL = "openrouter:anthropic/claude-opus-5.5"
FILE_MODEL = "openrouter:z-ai/glm-5.4"


def _post(client, skill: Skill | str, model: str = MODEL, thinking_level: str = ""):
    address = {"name": skill} if isinstance(skill, str) else {"pk": skill.pk}
    return client.post(reverse("skills:model", kwargs=address), {"model": model, "thinking_level": thinking_level})


def _fact(client, skill: Skill):
    response = client.get(reverse("skills:detail", kwargs={"pk": skill.pk}))
    return response.context["model_fact"], BeautifulSoup(response.content, "html.parser").select_one("#skill-model")


def _site_entries() -> dict:
    return SiteConfiguration.objects.get_instance().agent_skill_models


class TestPersonal:
    @pytest.mark.parametrize("who", ["member_client", "admin_client"])
    def test_its_owner_and_an_admin_set_and_clear_it(self, request, personal, who):
        client = request.getfixturevalue(who)

        answer = _post(client, personal, MODEL, "HIGH")

        assert answer.status_code == 200
        fact = BeautifulSoup(answer.content, "html.parser").select_one("#skill-model")
        assert "claude-opus-5.5" in fact.get_text()
        personal.refresh_from_db()
        assert personal.choice == ModelChoice(MODEL, "high")
        assert _site_entries() == {}

        _post(client, personal, "", "")
        personal.refresh_from_db()
        assert personal.choice == EMPTY_CHOICE

    def test_closing_the_picker_saves(self, member_client, personal):
        html = _fact(member_client, personal)[1]

        assert html["@skill-model-closed"] == "save($event.detail)"
        picker = html.select_one("[x-data^=agentPicker]")
        assert f"closedEvent: '{escapejs('skill-model-closed')}'" in picker["x-data"]

    def test_a_level_alone_is_a_choice(self, member_client, personal):
        assert _post(member_client, personal, "", "off").status_code == 200

        personal.refresh_from_db()
        assert personal.choice == ModelChoice(thinking_level="off")

    @pytest.mark.parametrize(
        ("model", "level"), [("nope:model", ""), ("off:model", ""), ("", "extreme")], ids=["none", "off", "level"]
    )
    def test_one_nobody_can_use_is_refused(self, member_client, personal, model, level):
        response = _post(member_client, personal, model, level)

        assert (response.status_code, response["Content-Type"]) == (400, "text/plain; charset=utf-8")
        personal.refresh_from_db()
        assert personal.choice == EMPTY_CHOICE

    def test_another_member_finds_none(self, client, other_user, personal):
        client.force_login(other_user)

        assert _post(client, personal).status_code == 404
        personal.refresh_from_db()
        assert personal.choice == EMPTY_CHOICE

    def test_the_subtitle_says_whose_runs(self, member_client, admin_client, personal):
        assert _fact(member_client, personal)[0].subtitle == "This skill, in your runs"
        assert _fact(admin_client, personal)[0].subtitle == "This skill, in Marta Silva’s runs"

    def test_stays_editable_when_the_server_fixes_the_shared_ones(self, member_client, personal, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_SKILL_MODELS", f'{{"private": "{FILE_MODEL}"}}')

        fact, html = _fact(member_client, personal)

        assert (fact.is_locked, fact.lock_notice, fact.choice) == (False, "", EMPTY_CHOICE)
        assert html.has_attr("x-data")
        assert _post(member_client, personal).status_code == 200

    def test_one_that_is_gone_says_what_serves_and_its_level_can_still_change(
        self, member_client, member_user, personal
    ):
        SkillService(member_user).set_model(personal, ModelChoice("off:old-model", "low"))

        fact, html = _fact(member_client, personal)

        notice = "old-model is no longer available. This skill uses the run’s model until you pick another."
        assert fact.stale_notice == notice
        assert notice in html.get_text()
        assert _post(member_client, personal, "off:old-model", "high").status_code == 200


class TestShared:
    def test_an_admin_sets_the_entry_of_its_name(self, admin_client, upload, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            assert _post(admin_client, upload("demo"), MODEL, "low").status_code == 200

        assert _site_entries() == {"demo": {"model": MODEL, "thinking_level": "low"}}
        assert Skill.objects.get().choice == EMPTY_CHOICE
        assert _fact(admin_client, Skill.objects.get())[0].choice == ModelChoice(MODEL, "low")

    def test_a_built_in_one_is_set_by_an_admin_only(self, admin_client, member_client, skill_roots):
        write_skill(skill_roots[0], "init", "x")

        assert _post(member_client, "init").status_code == 403
        assert _site_entries() == {}

        assert _post(admin_client, "init").status_code == 200
        assert _site_entries() == {"init": MODEL}

    def test_a_member_is_refused_and_sees_no_picker(self, member_client, upload):
        skill = upload("demo")

        assert _post(member_client, skill).status_code == 403
        assert _site_entries() == {}
        assert _fact(member_client, skill)[1] is None

    def test_one_nobody_can_use_is_refused(self, admin_client, upload):
        assert _post(admin_client, upload("demo"), "nope:model").status_code == 400
        assert _site_entries() == {}

    def test_that_the_server_fixes_is_named_and_a_post_changes_nothing(self, admin_client, upload, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_SKILL_MODELS", f'{{"demo": "{FILE_MODEL}"}}')
        skill = upload("demo")

        fact, html = _fact(admin_client, skill)

        assert "unset DAIV_AGENT_SKILL_MODELS." in html.get_text()
        assert html.select_one("[aria-disabled=true]")
        assert not html.select("button, [data-picker]")
        assert _post(admin_client, skill).status_code == 403
        assert _site_entries() == {}

    def test_of_one_with_a_models_tab_is_read_here_and_changed_there(self, admin_client, member_client, upload):
        skill = upload("code-review")

        html = _fact(admin_client, skill)[1]

        assert html.select_one("a")["href"] == reverse("skills:models", kwargs={"pk": skill.pk})
        assert not html.select("[data-picker]")
        assert _post(admin_client, skill).status_code == 404
        assert _post(member_client, skill).status_code == 403


class TestUnset:
    @pytest.mark.parametrize(
        ("declared", "option", "label"),
        [
            (None, "Use the run’s model", "The run’s model"),
            (FILE_MODEL, "Use the file’s model · glm-5.4", "glm-5.4"),
            ("off:gone", "Use the run’s model", "The run’s model"),
        ],
        ids=["no-file-model", "the-files", "the-files-is-gone"],
    )
    def test_the_option_and_the_button_say_what_serves(
        self, member_client, member_user, upload, declared, option, label
    ):
        skill = upload("notes", owner=member_user, metadata={"model": declared} if declared else None)

        picker = _fact(member_client, skill)[0].picker

        assert (picker.unset_label, picker.name, picker.is_unset) == (option, label, True)

    def test_a_gone_choice_names_the_file_s_model(self, member_client, member_user, upload):
        skill = upload("notes", owner=member_user, metadata={"model": FILE_MODEL})
        SkillService(member_user).set_model(skill, ModelChoice("off:old-model"))

        assert "This skill uses glm-5.4 until" in _fact(member_client, skill)[0].stale_notice

    def test_one_becomes_stale_when_its_provider_is_switched_off(self, member_client, personal):
        _post(member_client, personal)
        assert _fact(member_client, personal)[0].stale_notice == ""

        Provider.objects.filter(slug="openrouter").update(is_enabled=False)
        Provider.invalidate_cache()

        assert _fact(member_client, personal)[0].stale_notice
