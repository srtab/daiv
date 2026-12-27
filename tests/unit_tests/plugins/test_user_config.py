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


def test_the_owners_value_replaces_the_default():
    config = UserConfig({"region": {"default": "eu"}, "tags": {}}, {"region": "us", "tags": ["a", "b"]})
    assert (config.text("region"), config.text("tags")) == ("us", "a,b")


@pytest.mark.parametrize(
    ("option", "values", "missing"),
    [
        ({"required": True}, {}, ["key"]),
        ({"required": True}, {"key": "x"}, []),
        ({"required": True, "default": "x"}, {}, []),
        ({"required": True, "default": ""}, {}, []),
        ({}, {}, []),
    ],
)
def test_a_required_option_without_a_value_or_a_default_is_missing(option, values, missing):
    assert UserConfig({"key": option}, values).missing == missing


@pytest.mark.parametrize(("title", "shown"), [("API key", "API key"), (" ", "key"), ("", "key")])
def test_an_option_is_called_by_its_title_else_by_its_key(title, shown):
    assert UserConfig({"key": {"title": title}}).title("key") == shown
