from __future__ import annotations

import pytest

from automation.picker.forms import AgentPickerWidget, model_spec_error


def test_the_widget_reads_the_whole_spec_and_offers_no_field_to_label():
    widget = AgentPickerWidget()

    assert widget.value_from_datadict({"model": "  openai:gpt-5.4 "}, {}, "model") == "openai:gpt-5.4"
    assert widget.id_for_label("id_model") == ""


@pytest.mark.django_db
@pytest.mark.usefixtures("model_providers")
def test_the_widget_shows_its_own_subtitle_and_unset_option():
    widget = AgentPickerWidget()
    widget.unset_label, widget.subtitle = "Use the skill’s model", "Only cr-tests, in every run"

    html = widget.render("model", "")

    assert "Only cr-tests, in every run" in html
    assert widget.get_context("model", "", None)["widget"]["picker"].unset_label == "Use the skill’s model"


@pytest.mark.django_db
@pytest.mark.usefixtures("model_providers")
@pytest.mark.parametrize(
    ("spec", "error"),
    [
        ("openrouter:z-ai/glm-5.4", None),
        ("nope:x", "Unsupported model: nope:x."),
        ("off:x", "Provider 'off' is disabled."),
        ("nokey:x", "Provider 'nokey' has no API key."),
    ],
)
def test_a_model_is_usable_when_an_enabled_provider_with_a_key_serves_it(spec, error):
    answer = model_spec_error(spec)

    assert answer is None if error is None else str(answer).startswith(error)
