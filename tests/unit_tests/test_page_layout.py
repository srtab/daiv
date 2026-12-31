"""Every page fits a small phone, and so does each menu it opens, shown by a real Chrome with DAIV's stylesheet.

``make test-layout`` builds the stylesheet and runs this; ``make test`` leaves it out.
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from functools import cache
from unittest.mock import patch

from django.urls import reverse

import httpx
import pytest
from dashboard.impact import DeliveryState, ImpactReport, ReportState
from dashboard.impact_cost import CostState
from sessions.models import SpendRecord

from codebase.models import MergeHistoryState, MergeHistorySync, PlatformAccount
from tests.unit_tests.codebase.history import START, account, author, commits_by, mail, merge_request
from tests.unit_tests.dashboard.factories import NOW, History, open_impact
from tests.unit_tests.page_browser import measure
from tests.unit_tests.page_crawl import pages

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif("DAIV_LAYOUT_TESTS" not in os.environ, reason="run by make test-layout"),
]

PHONE_WIDTH = 320
VIEW_SCRIPT = re.compile(r'<script[^>]* src="(/(?!static/)[^"?]+)')
FROM_ANOTHER_HOST = re.compile(r'<(?:script|link)[^>]* (?:src|href)="(https://[^"]+\.(?:js|css))"')


@cache
def download(url: str) -> bytes:
    with httpx.Client(transport=httpx.HTTPTransport(retries=3), timeout=30) as client:
        return client.get(url).raise_for_status().content


def page_files(client, html: str, known=frozenset()) -> dict[str, bytes]:
    files = {path: client.get(path).content for path in set(VIEW_SCRIPT.findall(html)) - known}
    return files | {url: download(url) for url in set(FROM_ANOTHER_HOST.findall(html))}


def test_every_page_fits_a_phone(page_visitors, page_objects):
    shown, files = {}, {}
    for page in pages(page_objects):
        for visitor in ("anonymous", "admin"):
            response = page_visitors[visitor].get(page.url)
            if response.status_code == 200 and not response.streaming and b"<html" in response.content[:2000]:
                shown[f"{page.url} as {visitor}"] = response.content
                html = response.content.decode()
                files |= page_files(page_visitors[visitor], html, files.keys())

    found = measure(shown, files, width=PHONE_WIDTH)

    assert found.keys() == shown.keys()
    problems = [f"{page} {problem}" for page, page_problems in found.items() for problem in page_problems]
    assert not problems, "\n".join(problems)


def test_the_filled_accounts_page_fits_a_phone(page_visitors):
    sync = MergeHistorySync.objects.create(provider="gitlab", repo_id="g/a", history_since=START)
    long = "a-very-long-account-name-without-a-break-in-it"
    ada = account("7", f"{long}-username", name=long)
    account("8", "scanner", name="Scanner", is_platform_bot=True)
    account("9", "bo", name="Bo Left Out", automated_override=True, override_at=START)
    merge_request(sync, 1, ada)
    opened = merge_request(sync, 2, account("1", "daiv-bot", is_bot_user=True))
    commits_by(opened, [(author(f"{long}-too", mail("x")), f"{long}-too", mail("x"), 12345, 0)])
    url = reverse("insights_impact_accounts")
    addresses = {"filled": url, "no match": f"{url}?q={long * 3}"}

    shown = {state: page_visitors["admin"].get(address).content for state, address in addresses.items()}
    html = "".join(page.decode() for page in shown.values())
    files = page_files(page_visitors["admin"], html)

    assert html.count("account-row__name") == 4
    assert measure(shown, files, width=PHONE_WIDTH) == {"filled": [], "no match": []}


def test_every_state_of_the_impact_page_fits_a_phone(page_visitors):
    shown, states = {}, {}

    def show(name: str, now=NOW) -> None:
        response = open_impact(page_visitors["admin"], now)
        report = response.context["report"]
        states[name] = (report.state, report.delivery and report.delivery.state) if report else (None, None)
        shown[name] = response.content

    def begin(*, started_weeks_ago: int, history_weeks: int, merged_weeks_ago=range(1, 84, 4)) -> History:
        MergeHistorySync.objects.all().delete()
        PlatformAccount.objects.all().delete()
        history = History(started=NOW - timedelta(weeks=started_weeks_ago))
        history.reach_back_to(history.started - timedelta(weeks=history_weeks))
        for weeks in merged_weeks_ago:
            if weeks < started_weeks_ago + history_weeks:
                history.merge(NOW - timedelta(weeks=weeks), times=100, daiv=weeks < started_weeks_ago)
        return history

    History()
    MergeHistoryState.objects.update(daiv_start=None)
    show("not started")
    MergeHistoryState.objects.update(ever_listed=False)
    show("not listed")
    history = begin(started_weeks_ago=30, history_weeks=54)
    show("compared")
    history.repository("g/loading", backfilled_at=None)
    history.repository("g/gone", unreachable_since=NOW)
    show("partial, after an outage", NOW + timedelta(weeks=1))
    with patch.object(ImpactReport, "load", side_effect=RuntimeError):
        show("failed")
    MergeHistorySync.objects.update(backfilled_at=None)
    show("fetching")
    MergeHistorySync.objects.update(unreachable_since=NOW)
    show("out of reach")
    begin(started_weeks_ago=30, history_weeks=20)
    show("short baseline")
    begin(started_weeks_ago=60, history_weeks=5)
    show("no baseline")
    begin(started_weeks_ago=5, history_weeks=54)
    show("new")
    begin(started_weeks_ago=5, history_weeks=5)
    show("new without a history")
    begin(started_weeks_ago=30, history_weeks=54, merged_weeks_ago=range(1, 12))
    show("nobody before")
    begin(started_weeks_ago=30, history_weeks=54, merged_weeks_ago=range(40, 50))
    show("nobody now")

    html = "".join(page.decode() for page in shown.values())
    found = measure(shown, page_files(page_visitors["admin"], html), width=PHONE_WIDTH)

    assert {state for state, _ in states.values()} == {None, *ReportState}
    assert {delivery for _, delivery in states.values()} == {None, *DeliveryState}
    assert found == dict.fromkeys(shown, [])


def test_every_outcome_and_cost_fits_a_phone(page_visitors):
    shown, costs = {}, set()
    local = [f"accounts/some-company/models/a-local-coder-with-a-very-long-name-{number}" for number in range(2)]

    def show(name: str) -> None:
        response = open_impact(page_visitors["admin"])
        costs.add(response.context["report"].cost.state)
        shown[name] = response.content

    history = History()
    history.reach_back_to(history.started - timedelta(weeks=54))
    last_week = NOW - timedelta(weeks=1)
    history.merge(last_week)
    show("neither")
    history.merge(last_week, history.bot, authorship_sha="", authorship_failures=5)
    show("commits unread")
    history.spend(last_week, "0", model=local[0], unpriced=110)
    show("no price")
    history.spend(last_week, "1234", edited_files=None)
    show("no price for code")
    history.spend(last_week, "98765")
    show("nothing merged, both reasons")
    history.merge(last_week, history.bot, times=1200, daiv=True)
    history.merge(last_week, history.ada, times=300, daiv=True, target_branch="develop")
    history.merge(last_week, history.bot, times=100, state="closed", merged_at=None, closed_at=last_week)
    history.spend(last_week, "0", model=local[1], unpriced=110)
    show("cost per change, every note")
    SpendRecord.objects.filter(run__edited_files=True).delete()
    show("merged without spend")

    html = "".join(page.decode() for page in shown.values())
    found = measure(shown, page_files(page_visitors["admin"], html), width=PHONE_WIDTH)

    assert costs == set(CostState)
    assert found == dict.fromkeys(shown, [])


PAGE = "<!doctype html><html><head></head><script>window.Alpine = {}</script><body style='margin: 0'>%s</body></html>"
OPENS = "onclick='document.querySelector(\"#menu\").hidden = false' aria-expanded='false'"
MENU = "<div id='menu' hidden style='position: absolute; %s; width: 160px; height: 40px'></div>"
COVER = "<div id='cover' style='position: absolute; z-index: 1; left: 0; top: 0; width: 300px; height: 300px'></div>"
MAIN = "<main style='height: 300px; overflow-y: auto'>"


def test_the_measurement_tells_what_fits_from_what_does_not():
    found = measure(
        {
            "fits": (PAGE % "<main><p>Short</p></main>").encode(),
            "wide": (PAGE % "<main><p id='long' style='width: 400px'>Long</p></main>").encode(),
            "scrolls inside": (PAGE % "<div style='overflow: auto'><p style='width: 400px'>Table</p></div>").encode(),
            "menu fits": (PAGE % f"<button {OPENS}>Menu</button>{MENU % 'left: 10px'}").encode(),
            "menu off screen": (PAGE % f"<button {OPENS}>Menu</button>{MENU % 'left: -112px'}").encode(),
            "menu underneath": (
                PAGE % f"<button {OPENS}>Menu</button>{MENU % 'left: 10px; top: 40px'}{COVER}"
            ).encode(),
            "main scrolls": (PAGE % f"{MAIN}<p style='height: 2000px'>Long</p></main>").encode(),
            "document scrolls": (PAGE % f"{MAIN}</main><p style='height: 2000px'>Long</p>").encode(),
            "script error": (PAGE % "<script>missing()</script>").encode(),
            "missing script": (PAGE % "<script src='/none.js'></script>").encode(),
            "script from another host": (PAGE % '<script src="https://cdn.test/a.js"></script>').encode(),
            "unknown host": (PAGE % '<script src="https://cdn.test/b.js"></script>').encode(),
            "no scripts": b"<!doctype html><html><body></body></html>",
        },
        {"https://cdn.test/a.js": b"handedOver()"},
        width=PHONE_WIDTH,
    )

    assert found == {
        "fits": [],
        "wide": ["is wider than 320px: p#long"],
        "scrolls inside": [],
        "menu fits": [],
        "menu off screen": ["button opens div#menu at -112–48px"],
        "menu underneath": ["button opens div#menu under div#cover"],
        "main scrolls": [],
        "document scrolls": [found["document scrolls"][0]],
        "script error": ["raises Uncaught ReferenceError: missing is not defined"],
        "missing script": ["could not load /none.js"],
        "script from another host": ["raises Uncaught ReferenceError: handedOver is not defined"],
        "unknown host": ["could not load https://cdn.test/b.js"],
        "no scripts": ["did not load Alpine"],
    }
    assert "scrolls the document behind main" in found["document scrolls"][0]
