from __future__ import annotations

import pytest
from plugins.forms import PluginSourceForm
from plugins.models import PluginScope
from plugins.reasons import PluginRefusedError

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
