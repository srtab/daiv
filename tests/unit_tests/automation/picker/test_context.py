import json

from django import forms
from django.template.loader import render_to_string

import pytest
from bs4 import BeautifulSoup

from automation.picker.context import AgentPicker
from automation.picker.defaults import AgentDefault
from core.models import Provider

MODEL = "openrouter:anthropic/claude-sonnet-5.5"
SITE = AgentDefault("site", "openrouter:z-ai/glm-5.4", "medium")
UNSET = AgentDefault("use", "", "")

pytestmark = pytest.mark.usefixtures("model_providers")


def config(**kwargs) -> dict:
    return json.loads(AgentPicker(**{"default": SITE, **kwargs}).config)


def render(picker: AgentPicker, **context) -> BeautifulSoup:
    html = render_to_string("automation/_agent_picker.html", {"picker": picker, "subtitle": "Why", **context})
    return BeautifulSoup(html, "html.parser")


def words(element) -> str:
    return " ".join(element.get_text(" ", strip=True).split())


class _RunForm(forms.Form):
    agent_model = forms.CharField()
    agent_thinking_level = forms.CharField()


@pytest.mark.parametrize(
    ("form", "expected"),
    [
        (_RunForm(), ("", "")),
        (_RunForm(initial={"agent_model": MODEL, "agent_thinking_level": "low"}), (MODEL, "low")),
        (
            _RunForm({"agent_model": "nope:x", "agent_thinking_level": ""}, initial={"agent_model": MODEL}),
            ("nope:x", ""),
        ),
    ],
    ids=["nothing-set", "stored", "posted"],
)
def test_a_form_s_picker_holds_what_was_posted_else_what_is_stored(form, expected):
    picker = AgentPicker.for_form(form, default=SITE)

    assert (picker.model, picker.thinking_level) == expected


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, False),
        ({"model": MODEL}, False),
        ({"model": "off:some-model"}, True),
        ({"model": "removed:some-model"}, True),
        ({"model": MODEL, "stale": True}, True),
        ({"model": "off:some-model", "stale": False}, False),
        ({"model": "off", "allow_model_off": True}, False),
        ({"model": "off"}, True),
    ],
    ids=[
        "no-model",
        "served",
        "a-disabled-provider",
        "a-removed-provider",
        "the-page-says-so",
        "the-page-denies-it",
        "off",
        "off-where-it-is-no-option",
    ],
)
def test_a_stored_model_is_stale_when_no_enabled_provider_serves_it(kwargs, expected):
    assert AgentPicker(default=SITE, **kwargs).is_stale is expected


@pytest.mark.parametrize(
    ("kwargs", "name", "level"),
    [
        ({"model": MODEL, "thinking_level": "xhigh"}, "claude-sonnet-5.5", "Extra high"),
        ({"default": SITE}, "glm-5.4", "Medium"),
        ({"default": AgentDefault("", "", "")}, "Pick a model", ""),
        ({"default": AgentDefault("each", "", "")}, "Per repository", ""),
        ({"default": UNSET, "default_name": "Run's model"}, "Run's model", ""),
        (
            {"default": UNSET, "default_name": "Repository or site", "default_label": "Either default"},
            "Either default",
            "",
        ),
        ({"model": "off", "allow_model_off": True}, "Off", "Medium"),
    ],
    ids=["a-pick", "a-default", "no-default", "each-repository", "a-named-default", "a-labelled-default", "off"],
)
def test_the_trigger_names_the_pick_else_the_default(kwargs, name, level):
    picker = AgentPicker(**{"default": SITE, **kwargs})

    assert (picker.name, picker.level_name) == (name, level)


def test_only_enabled_providers_are_offered_under_their_display_name():
    Provider.objects.filter(slug="openrouter").update(display_name="Open Router")
    Provider.invalidate_cache()

    offered = {provider["slug"]: provider["label"] for provider in config()["providers"]}

    assert offered["openrouter"] == "Open Router"
    assert "off" not in offered


def test_recent_models_are_the_last_five_an_enabled_provider_serves():
    recent = ["off:gone", "openrouter:org/m1", "removed:gone", *[f"openrouter:org/m{i}" for i in range(1, 8)]]

    assert config(recent_models=recent)["recent"] == [f"openrouter:org/m{i}" for i in range(1, 6)]


def test_a_model_stored_without_its_provider_is_the_same_model_in_the_list():
    """Compared as stored, the list would tick no row and the next save would post the bare name back."""
    Provider.objects.filter(slug="openai").update(is_enabled=True)
    Provider.invalidate_cache()

    seeded = config(model="gpt-5.4", recent_models=["gpt-5.4", "openai:gpt-5.4"])

    assert (seeded["model"], seeded["modelProvider"], seeded["recent"]) == (
        "openai:gpt-5.4",
        "OpenAI",
        ["openai:gpt-5.4"],
    )


@pytest.mark.parametrize(
    ("default", "allow_off", "required", "first_level"),
    [(SITE, False, True, ["minimal", "Minimal"]), (UNSET, True, False, ["off", "Off"])],
    ids=["a-run", "a-setting"],
)
def test_a_run_needs_a_model_and_a_setting_can_turn_thinking_off(default, allow_off, required, first_level):
    seeded = config(default=default, allow_off=allow_off)

    assert (seeded["required"], seeded["levels"][0]) == (required, first_level)


def test_a_provider_s_name_cannot_break_out_of_the_picker_s_attribute():
    label = """O'Router "x" <b>bold</b>"""
    Provider.objects.filter(slug="openrouter").update(display_name=label)
    Provider.invalidate_cache()

    (picker,) = render(AgentPicker(default=SITE)).select("[x-data]")

    labels = {provider["slug"]: provider["label"] for provider in json.loads(picker["data-picker"])["providers"]}
    assert labels["openrouter"] == label


def test_the_stored_pick_is_submitted_under_the_field_s_names():
    picker = AgentPicker(
        model=MODEL,
        thinking_level="low",
        default=SITE,
        field_name_model="agent_model_name",
        field_name_thinking="agent_level",
    )

    inputs = {field["name"]: field["value"] for field in render(picker).select("input[type=hidden]")}

    assert inputs == {"agent_model_name": MODEL, "agent_level": "low"}


def test_a_picker_without_levels_submits_only_the_model():
    page = render(AgentPicker(default=SITE, with_effort=False))

    assert [field["name"] for field in page.select("input[type=hidden]")] == ["agent_model"]
    assert page.select_one("[role=radiogroup]") is None


@pytest.mark.parametrize("variant", ["pill", "label"])
def test_a_locked_picker_names_the_model_and_level_and_opens_nothing(variant):
    page = render(AgentPicker(model=MODEL, thinking_level="high", default=SITE), disabled=True, variant=variant)

    (trigger,) = page.select("[aria-disabled=true]")
    assert words(trigger) == "claude-sonnet-5.5 High"
    assert trigger["title"] == "Fixed for this session"
    assert page.select("button, input, [x-data]") == []


def test_a_locked_picker_says_when_its_model_is_gone():
    page = render(AgentPicker(model="off:some-model", default=SITE), disabled=True)

    (trigger,) = page.select("[aria-disabled=true]")
    assert words(trigger) == "some-model Medium !"
    assert trigger["title"] == "This model is no longer available. Start a new session to pick another."


@pytest.mark.parametrize(
    ("is_admin", "text", "links"),
    [
        (True, "No model provider is enabled. Open providers", ["/dashboard/configuration/providers/"]),
        (False, "No model provider is enabled. Ask an admin to enable one.", []),
    ],
    ids=["an-admin", "a-member"],
)
def test_with_no_enabled_provider_the_menu_says_who_can_enable_one(is_admin, text, links):
    Provider.objects.update(is_enabled=False)
    Provider.invalidate_cache()

    empty = render(AgentPicker(default=AgentDefault("", "", ""), is_admin=is_admin)).select_one(".model-menu__empty")

    assert words(empty) == text
    assert [link["href"] for link in empty.select("a")] == links


@pytest.mark.parametrize(("allowed", "off"), [(True, {"spec": "off", "name": "Off"}), (False, None)])
def test_the_script_offers_off_only_where_the_field_can_go_without_a_model(allowed, off):
    assert config(default=UNSET, allow_model_off=allowed)["off"] == off


@pytest.mark.parametrize("label", ["", "Use the run’s model"])
def test_the_unset_option_s_label_reaches_the_script(label):
    assert config(default=UNSET, unset_label=label)["default"]["option"] == label
