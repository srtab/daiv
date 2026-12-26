from __future__ import annotations

import pytest
from plugins.user_config import UserConfig


@pytest.mark.parametrize(
    ("option", "text"),
    [
        ({"default": "eu"}, "eu"),
        ({}, ""),
        ({"default": None}, ""),
        ({"default": True}, "true"),
        ({"default": 3}, "3"),
        ({"default": 3.0}, "3"),
        ({"default": 0.5}, "0.5"),
        ({"default": ["a", "b"]}, "a,b"),
    ],
)
def test_an_option_reads_as_its_default(option, text):
    assert UserConfig({"region": option}).text("region") == text


@pytest.mark.parametrize("option", [{"default": "s3cret"}, {}])
def test_a_sensitive_option_is_named_and_never_given(option):
    text = UserConfig({"token": {"sensitive": True} | option}).text("token")

    assert "token" in text
    assert "s3cret" not in text


def test_an_option_the_plugin_does_not_declare_has_no_text():
    assert UserConfig({}).text("region") is None
