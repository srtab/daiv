"""Tests for the sessions ``session_tags`` template filters.

Restores coverage lost with the deleted activity/test_templatetags.py and adds the
new ``duration`` / ``status_variant`` filters.
"""

from __future__ import annotations

import types
from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib.staticfiles import finders
from django.utils import timezone, translation

import pytest
from sessions.artifacts import ArtifactKind
from sessions.models import MergeRequestState
from sessions.templatetags.session_tags import (
    artifact_icon,
    cost_text,
    date_bucket,
    duration,
    format_cost,
    format_tokens,
    linked_merge_request,
    origin_icon,
    session_merge_request,
    session_title,
    short_age,
    short_timestamp,
    status_variant,
)

from tests.unit_tests.translation_stub import catalog, shipped


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ""),
        (-5, ""),
        (0, "0s"),
        (45, "45s"),
        (59, "59s"),
        (60, "1m 0s"),
        (125, "2m 5s"),
        (3599, "59m 59s"),
        (3600, "1h 0m"),
        (7325, "2h 2m"),
        (90.9, "1m 30s"),  # floats are truncated to whole seconds
    ],
)
def test_duration(value, expected):
    assert duration(value) == expected


@pytest.mark.parametrize(("value", "expected"), [(45, "45 s"), (125, "2 min 5 s"), (7325, "2 h 2 min")])
def test_duration_reads_in_the_reader_language(value, expected):
    with catalog(shipped("agent_sessions"), code="pt"):
        assert duration(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ""),
        (Decimal("0.0001"), "$0.0001"),  # sub-cent -> 4 decimals
        (Decimal("0.009"), "$0.0090"),
        (Decimal("0.01"), "$0.01"),  # cent boundary -> 2 decimals
        (Decimal("1.239"), "$1.24"),
        ("0.5", "$0.50"),  # string coercion
    ],
)
def test_format_cost(value, expected):
    assert format_cost(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ""),
        (999, "999"),
        (1000, "1.0k"),
        (45300, "45.3k"),
        (999_949, "999.9k"),
        (999_950, "1.0M"),
        (999_999, "1.0M"),
        (1_000_000, "1.0M"),
        (2_500_000, "2.5M"),
    ],
)
def test_format_tokens(value, expected):
    assert format_tokens(value) == expected


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        (lambda: format_cost(Decimal("1.234")), "$1,23"),
        (lambda: format_cost(Decimal("1234.5")), "$1.234,50"),
        (lambda: format_cost(Decimal("0.0042")), "$0,0042"),
        (lambda: cost_text(None, False), "$0,00"),
        (lambda: format_tokens(1234), "1,2k"),
        (lambda: format_tokens(2_500_000), "2,5M"),
        (lambda: format_tokens(999_950), "1,0M"),
        (lambda: format_tokens(999), "999"),
        (lambda: duration(3_600_000 + 60), "1.000h 1m"),
    ],
)
def test_a_portuguese_page_writes_costs_tokens_and_durations_by_portuguese_conventions(number, expected):
    with translation.override("pt"):
        assert number() == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("SUCCESSFUL", "success"),
        ("FAILED", "failed"),
        ("RUNNING", "running"),
        ("QUEUED", "queued"),
        ("WAITING_INPUT", "waiting"),
        ("READY", "pending"),  # unmapped -> pending
        ("anything-else", "pending"),
    ],
)
def test_status_variant(status, expected):
    assert status_variant(status) == expected


def test_session_title_prefers_stored_title():
    session = types.SimpleNamespace(title="  Fix the bug  ", thread_id="abcdef123456")
    assert session_title(session) == "Fix the bug"


def test_session_title_falls_back_to_thread_prefix():
    session = types.SimpleNamespace(title="", thread_id="abcdef123456")
    assert session_title(session) == "abcdef12"


def test_date_bucket_today_and_yesterday():
    now = timezone.localtime(timezone.now())
    assert date_bucket(now) == "Today"
    assert date_bucket(now - timedelta(days=1)) == "Yesterday"


def test_date_bucket_week_and_month_windows():
    now = timezone.localtime(timezone.now())
    assert date_bucket(now - timedelta(days=4)) == "Previous 7 days"
    assert date_bucket(now - timedelta(days=15)) == "Previous 30 days"


def test_date_bucket_older_returns_month_year():
    assert date_bucket(timezone.make_aware(datetime(2024, 3, 9, 12, 0))) == "March 2024"


def test_a_portuguese_month_bucket_puts_de_before_the_year():
    with translation.override("pt"):
        assert date_bucket(timezone.make_aware(datetime(2024, 3, 9, 12, 0))).endswith(" de 2024")


def test_date_bucket_none_returns_earlier():
    assert date_bucket(None) == "Earlier"


def test_short_timestamp_is_relative_today_and_a_date_before():
    assert short_timestamp(timezone.now()) == "now"
    assert short_timestamp(timezone.make_aware(datetime(2024, 3, 9, 12, 0))) == "Mar 9"


def test_a_portuguese_short_timestamp_is_day_then_month():
    with translation.override("pt"):
        assert short_timestamp(timezone.make_aware(datetime(2024, 3, 9, 12, 0))) == "09/03"


@pytest.mark.parametrize(
    ("ago", "expected"),
    [
        (timedelta(seconds=30), "now"),
        (timedelta(minutes=5), "5m"),
        (timedelta(hours=3), "3h"),
        (timedelta(days=2), "2d"),
        (timedelta(days=13), "13d"),
        (timedelta(days=21), "3w"),
        (timedelta(days=125), "4mo"),
        (timedelta(days=400), "1y"),
    ],
)
def test_short_age(ago, expected):
    assert short_age(timezone.now() - ago) == expected


def test_short_age_of_none_or_the_future():
    assert short_age(None) == ""
    assert short_age(timezone.now() + timedelta(minutes=2)) == "now"


@pytest.mark.parametrize("kind", [*ArtifactKind.values, "unknown-kind"])
def test_artifact_icon_resolves_to_a_shipped_icon(kind):
    assert finders.find(f"core/img/icons/{artifact_icon(kind)}.svg")


def test_date_bucket_exact_window_edges(monkeypatch):
    # Pin the <= 7 / <= 30 cutoffs at their exact edge (interior points are covered above).
    # Freeze "now" so days lands on exactly 7 / 30 with no midnight-crossing race.
    from sessions.templatetags import session_tags

    fixed = timezone.make_aware(datetime(2026, 6, 15, 12, 0))
    monkeypatch.setattr(session_tags.timezone, "now", lambda: fixed)
    assert date_bucket(fixed - timedelta(days=7)) == "Previous 7 days"
    assert date_bucket(fixed - timedelta(days=30)) == "Previous 30 days"


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        ("chat", "chat-bubble"),
        ("api_job", "command-line"),
        ("mcp_job", "cube"),
        ("schedule", "clock"),
        ("ui_job", "bolt"),
        ("issue_webhook", "exclamation-circle"),
        ("mr_webhook", "merge-request"),
        ("delegated_job", "agent"),
        ("delegation_resume", "arrow-path"),
        ("unknown", "jobs"),
    ],
)
def test_origin_icon(origin, expected):
    assert origin_icon(origin) == expected


@pytest.mark.parametrize(
    ("iid", "url", "expected"),
    [
        (12, "https://git/mr/12", {"iid": 12, "url": "https://git/mr/12"}),
        (5, None, {"iid": 5, "url": ""}),
        (None, None, None),
    ],
    ids=["published", "no-url", "none"],
)
def test_linked_merge_request(iid, url, expected):
    session = types.SimpleNamespace(linked_mr_iid=iid, linked_mr_url=url)
    assert linked_merge_request(session) == expected


def test_session_merge_request_carries_the_attached_state():
    session = types.SimpleNamespace(
        linked_mr_iid=5, linked_mr_url="https://git/mr/5", merge_request_state=MergeRequestState.MERGED
    )
    assert session_merge_request(session) == {"iid": 5, "url": "https://git/mr/5", "state": MergeRequestState.MERGED}


def test_session_merge_request_none_when_nothing_published():
    session = types.SimpleNamespace(linked_mr_iid=None, linked_mr_url=None, merge_request_state=None)
    assert session_merge_request(session) is None


def _dropdown(
    rf,
    current: str,
    *,
    lead: str = "",
    options: list[tuple[str, str]] | None = None,
    params: dict | None = None,
    **context,
):
    from django.template.loader import render_to_string

    from bs4 import BeautifulSoup

    model = "openrouter:z-ai/glm-5.2"
    html = render_to_string(
        "core/_filter_dropdown.html",
        {
            "key": "spend_model",
            "label": "Model",
            "icon": "cpu-chip",
            "all_label": "Any model",
            "options": [(model, model)] if options is None else options,
            "current": current,
            "lead": lead,
            "lead_template": "sessions/_filter_lead.html",
            "align": "",
            **context,
        },
        request=rf.get("/s/", params or {}),
    )
    return BeautifulSoup(html, "html.parser")


def _query(href: str) -> dict:
    from django.http import QueryDict

    assert href.startswith("?")
    return QueryDict(href[1:]).dict()


def test_an_option_link_sets_its_value_and_drops_the_page(rf):
    soup = _dropdown(rf, "", params={"scope": "all", "page": "3", "status": "FAILED"}, current_scope="all")

    href = soup.select_one("[data-filter-key=spend_model][data-value='openrouter:z-ai/glm-5.2']")["href"]
    assert _query(href) == {"scope": "all", "status": "FAILED", "spend_model": "openrouter:z-ai/glm-5.2"}


def test_the_clear_link_keeps_a_resolved_scope_explicit(rf):
    soup = _dropdown(rf, "m1", params={"spend_model": "m1"}, current_scope="all")

    assert _query(soup.select_one(".filter-control__clear")["href"]) == {"scope": "all"}


def test_a_dropdown_with_no_options_and_no_value_renders_nothing(rf):
    assert _dropdown(rf, "", options=[]).get_text(strip=True) == ""
    assert _dropdown(rf, "gone", options=[]).select_one(".filter-control__value").get_text(strip=True) == "gone"


def test_a_set_dropdown_shows_its_value_and_a_clear_link(rf):
    soup = _dropdown(rf, "openrouter:z-ai/glm-5.2")

    value = soup.select_one(".filter-control--active .filter-control__value")
    assert value.get_text(strip=True) == "openrouter:z-ai/glm-5.2"
    assert soup.select_one(".filter-control__clear")["href"] == "?"
    menu = soup.select_one("[data-surface].filter-menu")
    assert [a["data-value"] for a in menu.select("[data-filter-key=spend_model]")] == ["", "openrouter:z-ai/glm-5.2"]


def test_an_unset_dropdown_shows_its_name_and_hides_its_clear(rf):
    soup = _dropdown(rf, "")

    assert soup.select(".filter-control--active") == []
    assert soup.select_one(".filter-control__toggle").get_text(" ", strip=True) == "Model"
    assert soup.select_one(".filter-control__clear")["style"] == "display:none"


def test_a_dropdown_toggle_carries_one_lead_whatever_the_option_count(rf):
    options = [(f"group/repo-{n}", f"group/repo-{n}") for n in range(20)]

    soup = _dropdown(rf, "group/repo-3", lead="repo", options=options)

    toggle = soup.select_one(".filter-control__toggle")
    assert len(toggle.select(".filter-control__lead")) == 3
    assert toggle.select_one("[x-html]").find("span") is not None
