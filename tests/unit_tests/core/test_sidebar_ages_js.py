"""``core/js/sidebar-ages.js`` against ``session_tags``: the browser must word an age as the server did.

Driven under node with a stubbed clock, timer and document.
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

import pytest
from sessions.templatetags.session_tags import age_formats, short_age

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

AGES_JS = DAIV_DIR / "core" / "static" / "core" / "js" / "sidebar-ages.js"
COUNTDOWN_JS = DAIV_DIR / "schedules" / "static" / "schedules" / "js" / "schedule-countdown.js"

HARNESS = r"""
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { scripts, formats, ages, events } = JSON.parse(readFileSync(0, "utf8"));
const NOW = Date.parse("2026-12-16T12:00:00Z");
const times = ages.map((seconds) => ({ dateTime: new Date(NOW - seconds * 1000).toISOString(), textContent: "" }));
const listeners = {};
const intervals = [];
const document = {
  hidden: false,
  getElementById: (id) => (id === "age-formats" && formats ? { textContent: JSON.stringify(formats) } : null),
  querySelectorAll: (selector) => (selector === "time[data-age]" ? times : []),
  addEventListener: (name, cb) => { listeners[name] = cb; },
};
class FixedDate extends Date {
  static now() { return NOW; }
}
const sandbox = { document, Date: FixedDate, setInterval: (cb, ms) => intervals.push({ cb, ms }) };
vm.createContext(sandbox);
for (const script of scripts) vm.runInContext(readFileSync(script, "utf8"), sandbox);

const shown = [];
for (const event of events) {
  if (event === "minute") intervals.filter(({ ms }) => ms === 60000).forEach(({ cb }) => cb());
  else {
    document.hidden = event === "hide";
    listeners.visibilitychange?.();
  }
  shown.push(times.map((time) => time.textContent));
}
process.stdout.write(JSON.stringify(shown));
"""


def _ages(*seconds: int, events=("minute",), formats=None, scripts=(AGES_JS,)) -> list[list[str]]:
    """What each age reads after each of ``events``."""
    return run_node(
        HARNESS,
        {
            "scripts": [str(script) for script in scripts],
            "formats": age_formats() if formats is None else formats,
            "ages": seconds,
            "events": events,
        },
    )


@pytest.mark.parametrize(
    ("seconds", "text"), [(59, "now"), (60, "1m"), (3600, "1h"), (86400, "1d"), (14 * 86400, "2w"), (400 * 86400, "1y")]
)
def test_ages_tick_in_the_server_wording(seconds, text):
    assert _ages(seconds) == [[text]]


def test_ages_update_when_the_tab_is_shown_again():
    assert _ages(3600, events=("hide", "show")) == [[""], ["1h"]]


def test_a_page_without_the_wordings_keeps_the_servers_ages():
    assert _ages(3600, formats=False) == [[""]]


def test_the_schedule_pages_run_it_beside_their_countdown():
    """Both are classic scripts, which share one scope: a name both declare would stop the second."""
    assert _ages(3600, scripts=(AGES_JS, COUNTDOWN_JS)) == [["1h"]]


def test_age_formats_agree_with_short_age(monkeypatch):
    now = timezone.now()
    monkeypatch.setattr("sessions.templatetags.session_tags.timezone.now", lambda: now)
    edges = [60, *(below for below, _, _ in age_formats()["units"])]
    seconds = [second for edge in edges for second in (edge - 1, edge)]

    assert _ages(*seconds) == [[short_age(now - timedelta(seconds=second)) for second in seconds]]
