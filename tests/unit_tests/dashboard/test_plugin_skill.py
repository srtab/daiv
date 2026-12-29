"""The page of a plugin's skill or command: its Overview, its model's POST and its Usage tab."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

import pytest
from bs4 import BeautifulSoup
from plugins.services import PluginService

from core.model_choice import EMPTY_CHOICE, ModelChoice
from core.models import LoadStatus, SiteConfiguration
from tests.unit_tests.plugins.helpers import install, install_for_everyone, lose_files, plugin_json, skill, text, use

if TYPE_CHECKING:
    from skills.models import SkillInvocation

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("model_providers")]

MODEL = "openrouter:anthropic/claude-opus-5.5"
SITE_MODEL = "openrouter:z-ai/glm-5.4"
HOSTILE = """---
description: Cuts <b>it</b>
---
# Hi

<script>alert(1)</script> <img src="https://evil.example/a.png"> ![x](https://evil.example/b.png) ![logo](logo.svg)

[bad](javascript:alert(1))
"""
FILES = plugin_json(name="kit", version="1.4.0") | {
    "skills/cut/SKILL.md": HOSTILE,
    "skills/cut/scripts/next.py": "print(1)",
    "skills/cut/logo.svg": "<svg/>",
    "commands/tag.md": skill("Tags", disable_model_invocation="true"),
}


@pytest.fixture
def hers(marta):
    return install(marta, FILES, has_files=True)


@pytest.fixture
def shared(admin_user):
    return install_for_everyone(admin_user, FILES | plugin_json(name="shared", version="1.0"), has_files=True)


@pytest.fixture
def other_client(client, other_user):
    client.force_login(other_user)
    return client


def _url(plugin, tab="skill", name="cut") -> str:
    return reverse(f"plugins:{tab}", args=[plugin.pk, name])


def _page(client, plugin, name="cut", tab="skill", **query) -> BeautifulSoup:
    response = client.get(_url(plugin, tab, name), query)
    assert response.status_code == 200
    return BeautifulSoup(response.content, "html.parser")


def _facts(page) -> dict[str, str]:
    return {
        text(fact.dt): text(fact.dd.select_one("code, .agent-pill__name") or fact.dd)
        for fact in page.select("dl.key-facts > div")
    }


def _post(client, plugin, model=MODEL, thinking_level="", name="cut"):
    return client.post(_url(plugin, "skill_model", name), {"model": model, "thinking_level": thinking_level})


def _choice(plugin) -> ModelChoice:
    row = plugin.skill_models.first()
    return EMPTY_CHOICE if row is None else row.choice


def _use(plugin, name="kit:cut") -> SkillInvocation:
    return use(plugin and plugin.pk, name)


@pytest.fixture
def set_site_entry(django_capture_on_commit_callbacks):
    def set_entry(name: str, model: str) -> None:
        with django_capture_on_commit_callbacks(execute=True):
            site = SiteConfiguration.objects.get_instance()
            site.agent_skill_models = {name: model}
            site.save()

    return set_entry


class TestOverview:
    def test_a_name_with_quotes_stays_inside_the_script_strings(self, admin_client, marta):
        name = "x'+alert(1)+'"
        plugin = install(marta, plugin_json(name="kit") | {f"skills/{name}/SKILL.md": skill()}, has_files=True)

        page = _page(admin_client, plugin, name)

        assert re.fullmatch(r"skillModel\('[^']+'\)", page.select_one("#skill-model")["x-data"])

    def test_for_its_owner(self, member_client, hers):
        page = _page(member_client, hers)

        assert text(page.h1) == "kit:cut"
        assert _facts(page) == {
            "Run it": "/kit:cut",
            "Loads in": "Your runs",
            "Plugin": "kit 1.4.0",
            "Model": "The run’s model",
            "Used": "Never",
        }
        assert page.select(".segmented-nav") == []
        back = f"/dashboard/plugins/{hers.pk}/?parts=skill&at=cut"
        assert [(text(link), link["href"]) for link in page.select("[data-testid=app-breadcrumb] a")] == [
            ("Plugins", "/dashboard/plugins/"),
            ("kit", back),
        ]
        assert page.select_one("dl.key-facts a.link")["href"] == back
        assert text(page.select("[data-testid=app-breadcrumb] span")[-1]) == "cut"
        assert not page.select("[role=switch], .card__menu-btn")

    def test_for_an_admin(self, admin_client, hers, shared):
        page = _page(admin_client, hers)
        assert list(_facts(page)) == ["Loads in", "Plugin", "Model"]
        assert [text(tab) for tab in page.select(".segmented-nav a")] == ["Overview", "Usage"]
        assert text(page.select_one("main .notice")) == (
            "From Marta’s personal plugin. You can change this skill’s model, and nothing else."
        )

        assert list(_facts(_page(admin_client, shared))) == ["Run it", "Loads in", "Plugin", "Model"]

    def test_for_a_member_on_a_global_plugin(self, member_client, shared):
        page = _page(member_client, shared)

        assert list(_facts(page)) == ["Run it", "Loads in", "Plugin"]
        assert page.select(".notice, .segmented-nav") == []

    def test_of_a_command(self, member_client, hers):
        page = _page(member_client, hers, "tag")

        assert [text(pill) for pill in page.select(".page-header .meta-pill")] == ["Command"]
        assert "command-line" in page.select_one(".skill-head__tile span")["style"]
        assert page.select(".file-viewer__tree") == []
        assert text(page.select_one(".file-pane__path")) == "commands/tag.md"
        assert text(page.select_one(".skill-ask")) == (
            "Who can start it Hidden from the model The agent learns about it only when someone types /kit:tag ."
        )

    def test_opens_a_file_of_its_folder_and_no_other(self, member_client, hers):
        assert text(_page(member_client, hers, file="scripts/next.py").select_one(".file-pane__code")) == "print(1)"
        outside = _page(member_client, hers, file="../../commands/tag.md")
        assert "Couldn’t open this file." in text(outside.select_one("#open-file"))

        alone = member_client.get(_url(hers), {"file": "scripts/next.py"}, headers={"HX-Request": "true"})
        assert BeautifulSoup(alone.content, "html.parser").select("html, h1") == []

    def test_a_hostile_file_shows_as_text_and_loads_nothing_from_elsewhere(self, admin_client, hers):
        page = _page(admin_client, hers)

        pane = page.select_one("#open-file")
        assert "<script>alert(1)</script>" in text(pane)
        assert pane.select("script") == []
        assert [image["src"] for image in pane.select("img")] == [
            reverse("plugins:skill_raw", args=[hers.pk, "cut", "logo.svg"])
        ]
        assert not any(link.get("href", "").startswith("javascript") for link in pane.select("a"))
        assert text(page.select_one("#skill-description")) == "Cuts <b>it</b>"

    def test_without_its_files_keeps_the_rest(self, member_client, hers):
        lose_files(hers)

        page = _page(member_client, hers)

        assert page.select("#open-file") == []
        assert text(page.select_one("main .notice")) == (
            "kit’s files are missing, so no run loads this skill. Remove the plugin and install it again."
        )
        assert _facts(page)["Loads in"] == "No runs"
        assert member_client.get(_url(hers), headers={"HX-Request": "true"}).status_code == 404

    def test_with_files_that_can_t_be_read_still_opens(self, member_client, hers):
        with patch.object(default_storage, "open", side_effect=PermissionError("denied")):
            page = _page(member_client, hers)

        assert "Couldn’t open this file." in text(page.select_one("#open-file"))
        assert _facts(page)["Loads in"] == "Your runs"

    def test_disabled_offers_its_owner_the_way_to_change_it(self, member_client, marta):
        page = _page(member_client, install(marta, FILES, status=LoadStatus.DISABLED, has_files=True))

        assert text(page.select_one("main .notice")) == (
            "kit is disabled, so no run loads this skill. Change when it loads"
        )
        assert "Run it" not in _facts(page)


def test_what_a_person_can_t_open_is_not_found(other_client, hers):
    answers = [
        other_client.get(_url(hers)),
        other_client.get(_url(hers), {"file": "logo.svg"}, headers={"HX-Request": "true"}),
        other_client.get(_url(hers, "skill_usage")),
        _post(other_client, hers),
    ]

    assert [answer.status_code for answer in answers] == [404] * 4
    assert not any(b"kit:cut" in answer.content for answer in answers)
    assert _choice(hers) == EMPTY_CHOICE


@pytest.mark.parametrize("name", ["gone", "kit:cut"])
def test_a_skill_the_plugin_lacks_is_not_found(admin_client, hers, name):
    assert admin_client.get(_url(hers, name=name)).status_code == 404
    assert admin_client.get(_url(hers, "skill_usage", name)).status_code == 404
    assert _post(admin_client, hers, name=name).status_code == 404


@pytest.mark.parametrize("tab", ["skill", "skill_usage"])
def test_the_sidebar_keeps_plugins_marked(admin_client, hers, tab):
    assert admin_client.get(_url(hers, tab)).context["nav_active_section"] == "plugins"


def test_a_visitor_signs_in_first(client, hers):
    for tab in ("skill", "skill_usage"):
        assert client.get(_url(hers, tab)).status_code == 302
    assert _post(client, hers).status_code == 302


class TestModel:
    @pytest.mark.parametrize("who", ["member_client", "admin_client"])
    def test_its_owner_and_an_admin_set_and_clear_it(self, request, hers, who):
        client = request.getfixturevalue(who)

        answer = _post(client, hers, MODEL, "HIGH")

        assert answer.status_code == 200
        assert "claude-opus-5.5" in text(BeautifulSoup(answer.content, "html.parser").select_one("#skill-model"))
        assert _choice(hers) == ModelChoice(MODEL, "high")

        assert _post(client, hers, "", "").status_code == 200
        assert not hers.skill_models.exists()

    def test_an_admin_sets_a_global_ones_and_a_member_can_t(self, admin_client, member_client, shared):
        assert _post(member_client, shared).status_code == 403
        assert _choice(shared) == EMPTY_CHOICE

        assert _post(admin_client, shared).status_code == 200
        assert _choice(shared) == ModelChoice(MODEL)
        assert SiteConfiguration.objects.get_instance().agent_skill_models == {}

    @pytest.mark.parametrize(("model", "level"), [("nope:model", ""), ("off:model", ""), ("", "extreme")])
    def test_one_nobody_can_use_is_refused(self, member_client, hers, model, level):
        assert _post(member_client, hers, model, level).status_code == 400
        assert _choice(hers) == EMPTY_CHOICE

    def test_of_a_plugin_removed_meanwhile_is_not_found(self, member_client, hers):
        with patch("plugins.services.PluginService.set_skill_model", side_effect=type(hers).DoesNotExist):
            assert _post(member_client, hers).status_code == 404

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            (
                "cut",
                (
                    "This skill, in your runs",
                    "This skill, in Marta’s runs",
                    "This skill, in every run that loads shared",
                ),
            ),
            (
                "tag",
                (
                    "This command, in your runs",
                    "This command, in Marta’s runs",
                    "This command, in every run that loads shared",
                ),
            ),
        ],
    )
    def test_the_menu_says_whose_runs(self, member_client, admin_client, hers, shared, name, expected):
        reads = ((member_client, hers), (admin_client, hers), (admin_client, shared))

        assert expected == tuple(
            client.get(_url(plugin, name=name)).context["model_fact"].subtitle for client, plugin in reads
        )

    def test_unset_names_what_serves(self, member_client, hers, set_site_entry):
        def picker():
            fact = member_client.get(_url(hers)).context["model_fact"]
            return fact.picker.unset_label, fact.picker.name

        assert picker() == ("Use the run’s model", "The run’s model")

        set_site_entry("kit:cut", SITE_MODEL)
        assert picker() == ("Use the site’s model · glm-5.4", "glm-5.4")

        set_site_entry("kit:cut", "off:glm")
        assert picker()[0] == "Use the run’s model"

    def test_the_servers_settings_do_not_lock_it(self, member_client, hers, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_SKILL_MODELS", f'{{"kit:cut": "{SITE_MODEL}"}}')

        fact = member_client.get(_url(hers)).context["model_fact"]

        assert (fact.is_locked, fact.picker.unset_label) == (False, "Use the site’s model · glm-5.4")
        assert _post(member_client, hers).status_code == 200

    @pytest.mark.parametrize(
        ("name", "entry", "notice"),
        [
            ("cut", "", "old is no longer available. This skill uses the run’s model until you pick another."),
            ("cut", SITE_MODEL, "old is no longer available. This skill uses glm-5.4 until you pick another."),
            ("tag", "", "old is no longer available. This command uses the run’s model until you pick another."),
        ],
    )
    def test_one_that_is_gone_says_what_serves(self, member_client, marta, hers, set_site_entry, name, entry, notice):
        PluginService(marta).set_skill_model(hers, name, ModelChoice("off:old", "low"))
        if entry:
            set_site_entry(f"kit:{name}", entry)

        assert notice in text(_page(member_client, hers, name).select_one("#skill-model"))
        assert _post(member_client, hers, "off:old", "high", name).status_code == 200


class TestUsage:
    def test_of_a_personal_plugin_leaves_people_out(self, admin_client, hers):
        _use(hers)
        _use(hers, "kit:tag")
        page = _page(admin_client, hers, tab="skill_usage")

        assert "people" not in text(page.select_one(".usage-tiles"))
        assert [text(title) for title in page.select(".ranked-lists h2")] == ["Started from", "Repositories"]
        assert text(page.select(".stat-tile")[-1]) == "1 use since it was added"
        assert text(page.select_one("nav.segmented-nav [aria-current=page]")) == "Usage"

    def test_of_a_global_plugin_shows_people(self, admin_client, shared):
        _use(shared, "shared:cut")

        assert "People" in text(_page(admin_client, shared, tab="skill_usage").select_one(".ranked-lists"))

    def test_is_refused_to_a_member_who_can_open_the_plugin(self, member_client, hers, shared):
        for plugin in (hers, shared):
            assert member_client.get(_url(plugin, "skill_usage")).status_code == 403

    def test_without_a_use_says_so(self, admin_client, hers):
        for name, title in (("cut", "No run has used this skill yet"), ("tag", "No run has used this command yet")):
            assert text(_page(admin_client, hers, name, "skill_usage").select_one(".empty-state__title")) == title

    def test_with_only_uses_of_an_unknown_plugin_says_since_when(self, admin_client, hers):
        _use(None)
        page = _page(admin_client, hers, tab="skill_usage")

        today = date_format(timezone.localdate(), "DATE_FORMAT")
        assert text(page.select(".stat-tile")[-1]) == f"0 uses since {today}"
        assert page.select(".empty-state") == []
