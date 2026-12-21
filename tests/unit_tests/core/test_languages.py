from django import forms
from django.utils import translation

import pytest
from bs4 import BeautifulSoup

from core.languages import LanguageSelect, is_shipped, language_choices, own_name


def test_english_comes_first_then_each_language_by_its_own_name(settings):
    settings.LANGUAGES = (("pt", "Portuguese"), ("de", "German"), ("en", "English"))

    assert language_choices() == [("en", "English"), ("de", "Deutsch"), ("pt", "Português (Portugal)")]


def test_languages_are_named_in_their_own_language_whatever_the_page_language():
    with translation.override("pt"):
        assert language_choices() == [("en", "English"), ("pt", "Português (Portugal)")]


def test_a_shipped_language_daiv_does_not_name_takes_djangos_own_name():
    assert own_name("de") == "Deutsch"


@pytest.mark.parametrize(("code", "shipped"), [("pt", True), ("en", True), ("fr", False), ("", False), (None, False)])
def test_only_a_language_in_settings_languages_is_shipped(code, shipped):
    assert is_shipped(code) is shipped


@pytest.mark.parametrize(("page_language", "tagged"), [("en", {"pt": "pt"}), ("pt", {"en": "en"})])
def test_an_option_in_another_language_than_the_page_carries_its_lang(page_language, tagged):
    field = forms.ChoiceField(choices=[("", "Instance default"), *language_choices()], widget=LanguageSelect)

    with translation.override(page_language):
        options = BeautifulSoup(field.widget.render("language", ""), "html.parser").select("option")

    assert {option["value"]: option["lang"] for option in options if option.has_attr("lang")} == tagged
