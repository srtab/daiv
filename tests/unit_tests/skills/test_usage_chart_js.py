from __future__ import annotations

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

USAGE_CHART_JS = DAIV_DIR / "skills" / "static" / "skills" / "js" / "usage_chart.js"

_HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const charts = [];
const nodes = {
  "skill-usage-data": { textContent: JSON.stringify(payload.series) },
  "skill-usage-canvas": {},
};
class Chart {
  constructor(canvas, config) { charts.push(config); }
}
Chart.defaults = { font: {} };
Chart.helpers = { color: () => ({ alpha: () => ({ rgbString: () => "rgb(0,0,0)" }) }) };
const sandbox = {
  Chart,
  console,
  getComputedStyle: () => ({ getPropertyValue: () => "", fontFamily: "Geist" }),
  document: {
    readyState: "complete",
    documentElement: { lang: payload.lang },
    getElementById: (id) => nodes[id] ?? null,
    querySelector: () => null,
  },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.src, "utf8"), sandbox);
const { options } = charts[0];
process.stdout.write(JSON.stringify({
  locale: Chart.defaults.locale,
  title: options.plugins.tooltip.callbacks.title([{ label: payload.series[0].day }]),
  counts: [1, 1234].map((y) => options.plugins.tooltip.callbacks.label({ parsed: { y } })),
  tick: options.scales.x.ticks.callback(null, 0),
  animation: options.animation,
}));
"""

SERIES = [{"day": "2026-12-20", "count": 3}, {"day": "2026-12-21", "count": 0}]


def _chart(lang: str, catalog: dict | None = None) -> dict:
    payload = {"src": str(USAGE_CHART_JS), "series": SERIES, "lang": lang}
    return run_node(_HARNESS, payload, catalog=catalog, lang=lang)


def test_the_chart_reads_in_english_on_an_english_page():
    chart = _chart("en")

    assert {key: chart[key] for key in ("locale", "title", "counts", "tick")} == {
        "locale": "en",
        "title": "Sun, Dec 20",
        "counts": ["1 invocation", "1,234 invocations"],
        "tick": "Dec 20",
    }


def test_the_chart_draws_at_once():
    """Chart.js grows the bars for a second by default, and ignores `prefers-reduced-motion`."""
    assert _chart("en")["animation"] is False


def test_the_chart_takes_the_pages_language_whatever_the_browsers():
    catalog = {"%(count)s invocation": ["%(count)s invocação", "%(count)s invocações"]}

    chart = _chart("pt", catalog)

    assert chart["locale"] == "pt"
    assert chart["counts"] == ["1 invocação", "1.234 invocações"]
    assert (chart["title"], chart["tick"]) == ("dom., 20/12", "20/12")
