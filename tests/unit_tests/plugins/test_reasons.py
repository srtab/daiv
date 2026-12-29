from __future__ import annotations

import json

import pytest
from plugins.reasons import _TEXTS, Code, PluginRefusedError, Reason

from tests.unit_tests.translation_stub import catalog, shipped


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        (
            Reason.of(Code.TOO_LARGE, size=20 * 1024 * 1024, files=2000),
            "It’s larger than 20.0\xa0MB or 2,000 files, the most a plugin may hold.",
        ),
        (
            Reason.of(Code.TIME_LIMIT, seconds=120),
            "The fetch took longer than 120 seconds. Try again, or ask an admin to raise the limit.",
        ),
        (Reason.of(Code.LIMIT_REACHED, max=50), "You have 50 plugins, the most allowed. Remove one first."),
        (Reason.of(Code.NAME_TAKEN, name="hookify"), "You already have a plugin named hookify."),
        (Reason.of(Code.FRONTMATTER_SIZE, size=64 * 1024), "Its frontmatter is larger than 64.0\xa0KB"),
        (Reason.of(Code.NAME_CLASH, name="100%"), "Another part is already named 100%"),
    ],
)
def test_reads_as_the_approved_copy(reason, text):
    assert str(reason) == text


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        (Reason.of(Code.REVIEW_EXPIRED), "This review expired. Select Review again."),
        (Reason.of(Code.ENTRY_NPM), "It’s an npm package, which DAIV doesn’t install."),
        (Reason.of(Code.ENTRY_GONE, marketplace="team", plugin="x"), "team no longer lists x."),
    ],
)
def test_reads_as_a_refusal_on_a_marketplaces_page(reason, text):
    assert reason.refusal == text


def test_every_code_has_a_text():
    assert set(_TEXTS) == set(Code)


def test_becomes_text_in_the_language_it_is_read_in():
    reason = PluginRefusedError.invalid_manifest(Code.NO_PLUGIN_AT, path="plugins/nope").reason
    stored = Reason.from_dict(json.loads(json.dumps(reason.as_dict())))
    assert str(stored) == "Its plugin.json isn’t valid: no plugin found at plugins/nope."
    with catalog(shipped("plugins")):
        assert str(stored) == "O seu plugin.json não é válido: nenhum plugin encontrado em plugins/nope."
