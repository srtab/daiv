from __future__ import annotations

import json
import re

import pytest
from sessions.models import EventKind, PublishErrorKind
from sessions.transcript_icons import transcript_icons

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

TRANSCRIPT_LABELS_JS = DAIV_DIR / "chat" / "static" / "chat" / "js" / "transcript-labels.js"
TEMPLATE_LABEL = re.compile(r"""TranscriptLabels\.(tn?)\(\s*['"](\w+)['"]""")

_HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const sandbox = {
  document: {
    documentElement: { lang: payload.lang },
    getElementById: (id) =>
      id === "chat-transcript-labels" ? { textContent: payload.script } : null,
  },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.src, "utf8"), sandbox);
const result = vm.runInContext(payload.expr, sandbox);
process.stdout.write(JSON.stringify(result));
"""

SHAPES = "Object.fromEntries(Object.entries(TranscriptLabels.defaults).map(([key, value]) => [key, typeof value]))"


def _run(expr: str, overrides: dict | None = None, *, catalog: dict | None = None, lang: str = "en"):
    payload = dict(overrides or {})
    return run_node(
        _HARNESS,
        {"src": str(TRANSCRIPT_LABELS_JS), "expr": expr, "script": json.dumps(payload), "lang": lang},
        catalog=catalog,
        lang=lang,
    )


def test_t_fills_named_placeholders():
    assert _run("TranscriptLabels.t('row_read', {name: 'queue.py'})") == "Read queue.py"
    assert _run("TranscriptLabels.t('row_mcp', {server: 'Sentry', tool: 'list issues'})") == "Sentry · list issues"


def test_t_and_tn_return_the_key_for_a_label_they_do_not_know():
    assert _run("[TranscriptLabels.t('nope'), TranscriptLabels.tn('nope', 2)]") == ["nope", "nope"]


def test_tn_picks_singular_or_plural():
    assert _run("TranscriptLabels.tn('sum_read', 1)") == "read 1 file"
    assert _run("TranscriptLabels.tn('sum_read', 3)") == "read 3 files"


def test_tn_takes_the_plural_form_the_catalog_gives_each_count():
    catalog = {"read %(count)s file": ["leu %(count)s ficheiro", "leu %(count)s ficheiros"]}
    out = _run("[TranscriptLabels.tn('sum_read', 1), TranscriptLabels.tn('sum_read', 2)]", catalog=catalog)
    assert out == ["leu 1 ficheiro", "leu 2 ficheiros"]


@pytest.mark.parametrize(
    ("lang", "catalog", "expected"),
    [("en", None, "2,345 lines"), ("pt", {"%(count)s line": ["%(count)s linha", "%(count)s linhas"]}, "2.345 linhas")],
)
def test_tn_writes_the_count_in_the_pages_number_format(lang, catalog, expected):
    assert _run("TranscriptLabels.tn('size_lines', 2345)", catalog=catalog, lang=lang) == expected


def test_labels_come_from_the_catalog_and_fall_back_to_english():
    catalog = {"Read %(name)s": "Leu %(name)s", "kind of request\x04Chat": "Conversa"}
    expr = "['row_read', 'bubble_chat', 'row_edit'].map((key) => TranscriptLabels.t(key, {name: 'a'}))"
    assert _run(expr, catalog=catalog, lang="pt") == ["Leu a", "Conversa", "Edited a"]


def test_icon_html_is_the_server_rendered_icon_and_empty_for_an_unshipped_name():
    shipped = {"icons": transcript_icons()}
    assert _run("TranscriptLabels.iconHTML('pencil')", shipped) == transcript_icons()["pencil"]
    assert _run("TranscriptLabels.iconHTML('unmapped')", shipped) == ""


@pytest.mark.parametrize(("sec", "expected"), [(4, "4s"), (192, "3m 12s"), (3720, "1h 2m")])
def test_duration_tiers(sec, expected):
    assert _run(f"TranscriptLabels.duration({sec})") == expected


def test_duration_units_come_from_the_catalog():
    catalog = {"duration\x04%(minutes)sm %(seconds)ss": "%(minutes)s min %(seconds)s s"}
    assert _run("TranscriptLabels.duration(192)", catalog=catalog) == "3 min 12 s"


def test_show_raw_is_true_only_when_the_payload_says_true():
    assert _run("TranscriptLabels.showRaw") is False
    assert _run("TranscriptLabels.showRaw", overrides={"show_raw": True}) is True
    assert _run("TranscriptLabels.showRaw", overrides={"show_raw": "yes"}) is False


def test_every_publish_error_and_inbox_kind_has_a_label():
    shapes = _run(SHAPES)
    expected = {f"publish_error_{kind}" for kind in PublishErrorKind.values} | {
        f"inbox_{kind}" for kind in EventKind.values
    }
    assert expected - set(shapes) == set()


def test_every_label_a_template_names_is_defined_and_called_by_its_shape():
    shapes = _run(SHAPES)
    calls = {
        call
        for template in DAIV_DIR.glob("*/templates/**/*.html")
        for call in TEMPLATE_LABEL.findall(template.read_text(encoding="utf-8"))
    }
    assert ("tn", "publish_files") in calls
    for helper, key in calls:
        assert key in shapes, key
        assert (shapes[key] == "function") == (helper == "tn"), f"{helper}('{key}')"
