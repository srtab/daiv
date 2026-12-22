from __future__ import annotations

import pytest
from plugins.forms import PluginSourceForm
from plugins.reasons import PluginRefusedError


@pytest.mark.parametrize("url", ["", "not a url", "repo"])
def test_other_text_is_not_a_url(url):
    assert PluginSourceForm({"url": url}).errors == {"url": ["Enter an https, ssh or git@host:path URL."]}


@pytest.mark.parametrize("url", ["http://example.com/p", "ssh://git@example.com/p", "git@example.com:owner/p"])
def test_a_url_daiv_cannot_fetch_is_refused_and_not_an_error(url):
    form = PluginSourceForm({"url": url})
    assert form.is_valid()
    with pytest.raises(PluginRefusedError):
        form.source()


def test_gives_the_source():
    form = PluginSourceForm({"url": " https://example.com/p ", "ref": "main", "subdirectory": "plugins/x/"})
    assert form.is_valid()
    assert form.source().as_dict() == {"url": "https://example.com/p", "ref": "main", "subdirectory": "plugins/x"}
