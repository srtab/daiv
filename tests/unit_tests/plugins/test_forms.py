from __future__ import annotations

import pytest
from plugins.forms import PluginOptionsForm, PluginSourceForm
from plugins.models import PluginScope
from plugins.reasons import PluginRefusedError
from plugins.user_config import UserConfig

pytestmark = pytest.mark.django_db
SHA256 = "AB" * 32


@pytest.mark.parametrize("url", ["", "not a url", "repo"])
def test_other_text_is_not_a_url(url):
    assert PluginSourceForm({"url": url}, for_admin=False).errors == {
        "url": ["Enter an https, ssh or git@host:path URL."]
    }


@pytest.mark.parametrize("url", ["http://example.com/p", "ssh://git@example.com/p", "git@example.com:owner/p"])
def test_a_url_daiv_cannot_fetch_is_refused_and_not_an_error(url):
    form = PluginSourceForm({"url": url}, for_admin=False)
    assert form.is_valid()
    with pytest.raises(PluginRefusedError):
        form.source()


def test_gives_the_source():
    form = PluginSourceForm(
        {"url": " https://example.com/p ", "ref": "main", "subdirectory": "plugins/x/"}, for_admin=False
    )
    assert form.is_valid()
    assert form.source().as_dict() == {"url": "https://example.com/p", "ref": "main", "subdirectory": "plugins/x"}


@pytest.mark.parametrize(
    ("url", "sha256", "wrong"),
    [
        ("", "", ["archive_url", "sha256"]),
        ("http://example.com/p.zip", SHA256, ["archive_url"]),
        ("git@example.com:p", SHA256, ["archive_url"]),
        ("https://example.com/p.zip", SHA256[1:], ["sha256"]),
        ("https://example.com/p.zip", "g" * 64, ["sha256"]),
    ],
)
def test_an_archive_needs_an_https_url_and_a_sha256(url, sha256, wrong):
    form = PluginSourceForm({"kind": "archive", "archive_url": url, "sha256": sha256}, for_admin=False)
    messages = {
        "archive_url": ["An archive URL starts with https://."],
        "sha256": ["A SHA-256 is 64 hexadecimal characters."],
    }
    assert form.errors == {name: messages[name] for name in wrong}


def test_gives_an_archive():
    form = PluginSourceForm(
        {"kind": "archive", "archive_url": "https://example.com/p.zip?v=1", "sha256": SHA256}, for_admin=False
    )
    assert form.is_valid()
    source = form.source()
    assert source.as_dict() == {"url": "https://example.com/p.zip?v=1", "sha256": SHA256.lower()}
    assert source.label == "example.com/p.zip"


def test_an_admin_says_who_it_is_for():
    source = {"url": "https://example.com/p"}
    for scope in ("", "somebody"):
        form = PluginSourceForm(source | {"scope": scope}, for_admin=True)
        assert form.errors == {"scope": ["Choose who it’s for."]}
    form = PluginSourceForm(source | {"scope": "global"}, for_admin=True)
    assert form.is_valid()
    assert form.chosen_scope() == PluginScope.GLOBAL


def test_a_members_is_theirs_whatever_they_ask_for():
    form = PluginSourceForm({"url": "https://example.com/p", "scope": "global"}, for_admin=False)
    assert form.is_valid()
    assert form.chosen_scope() == PluginScope.USER


class TestOptions:
    @staticmethod
    def form(options: dict, data: dict | None = None, values: dict | None = None, **kwargs) -> PluginOptionsForm:
        described = {
            key: {"type": "string", "title": "", "description": ""} | option for key, option in options.items()
        }
        posted = None if data is None else {f"option-{key}": value for key, value in data.items()}
        return PluginOptionsForm(posted, config=UserConfig(described, values), **kwargs)

    @pytest.mark.parametrize("kind", ["string", "directory", "file"])
    def test_text_and_paths_are_text_fields(self, kind):
        [row] = self.form({"where": {"type": kind}}).rows()
        assert row.field.field.widget.input_type == "text"

    @pytest.mark.parametrize(
        ("option", "typed", "stored"),
        [
            ({}, " eu ", "eu"),
            ({"type": "number", "min": 1, "max": 9}, "5", "5"),
            ({"type": "boolean"}, "false", "false"),
            ({"options": ["a", "b"]}, "b", "b"),
            ({"multiple": True}, "one\r\n\r\n two ", ["one", "two"]),
        ],
    )
    def test_gives_what_the_owner_entered(self, option, typed, stored):
        form = self.form({"key": option}, {"key": typed})
        assert form.is_valid()
        assert form.values() == {"key": stored}

    @pytest.mark.parametrize(
        ("option", "typed", "error"),
        [
            ({"type": "number"}, "many", "Enter a number."),
            ({"type": "number", "max": 9}, "10", "Ensure this value is less than or equal to 9."),
            ({}, "a\x07b", "Enter it on one line."),
            ({"options": ["a"]}, "c", "Select a valid choice. c is not one of the available choices."),
        ],
    )
    def test_refuses_a_value_of_another_kind(self, option, typed, error):
        assert self.form({"key": option}, {"key": typed}).field_errors() == {"option-key": error}

    def test_an_empty_option_takes_its_default_and_stores_nothing(self):
        form = self.form({"key": {"required": True, "default": "eu"}}, {"key": ""}, needs_values=True)
        assert form.is_valid()
        assert form.values() == {}

    def test_only_an_install_refuses_an_empty_required_option(self):
        options = {"a": {"required": True}, "b": {"required": True, "sensitive": True}, "c": {}}
        empty = dict.fromkeys(options, "")
        errors = self.form(options, empty, needs_values=True).field_errors()
        assert errors == {"option-a": "Enter a value.", "option-b": "Enter a value."}
        assert self.form(options, empty).is_valid()

    def test_an_option_the_page_did_not_send_keeps_its_value(self):
        form = self.form({"a": {}, "b": {}}, {"a": ""}, {"a": "1", "b": "2"})
        assert form.is_valid()
        assert form.values() == {"b": "2"}
