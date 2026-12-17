from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

import pytest
from sessions.models import RunStatus

from core.middleware import TimeZoneMiddleware
from core.models import SiteConfiguration
from tests.unit_tests.dashboard.factories import make_firing, make_schedule


def _zone_of_a_request() -> ZoneInfo:
    seen = []

    def view(request):
        seen.append(timezone.get_current_timezone())
        return HttpResponse()

    TimeZoneMiddleware(view)(RequestFactory().get("/"))
    return seen[0]


@pytest.fixture(autouse=True)
def _reset_active_zone():
    yield
    timezone.deactivate()


def test_a_request_reads_and_shows_times_in_the_instance_time_zone(monkeypatch):
    monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")

    assert _zone_of_a_request() == ZoneInfo("Europe/Berlin")


def test_the_default_zone_is_active_again_after_the_response(monkeypatch):
    monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")

    _zone_of_a_request()

    assert timezone.get_current_timezone() == timezone.get_default_timezone()


def test_a_cache_outage_still_serves_the_request_in_the_default_zone(caplog):
    with patch.object(SiteConfiguration, "_fetch_from_cache_or_db", side_effect=ConnectionError("cache down")):
        assert _zone_of_a_request() == timezone.get_default_timezone()

    assert "Could not read the instance's time zone" in caplog.text


def test_a_saved_time_zone_applies_at_the_next_request(db, django_capture_on_commit_callbacks):
    assert _zone_of_a_request() == ZoneInfo("Europe/Lisbon")

    config = SiteConfiguration.objects.get_instance()
    config.time_zone = "Asia/Tokyo"
    with django_capture_on_commit_callbacks(execute=True):
        config.save()

    assert _zone_of_a_request() == ZoneInfo("Asia/Tokyo")


def test_a_run_shows_its_time_and_counts_as_today_in_the_instance_time_zone(member_client, member_user, monkeypatch):
    monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")
    monkeypatch.setattr("django.utils.timezone.now", lambda: datetime(2026, 12, 10, 8, 0, tzinfo=UTC))
    schedule = make_schedule(member_user)
    _batch, (session,) = make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=8 * 60 + 30)

    detail = member_client.get(reverse("schedule_detail", args=[schedule.pk]))
    today = member_client.get(reverse("session_list"), {"range": "today"})

    assert "Thu, Dec 10 · 00:30" in detail.content.decode()
    assert [row.pk for row in today.context["page_obj"]] == [session.pk]
