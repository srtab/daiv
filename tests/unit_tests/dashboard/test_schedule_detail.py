import json
from datetime import timedelta
from unittest import mock

from django.test import Client
from django.urls import reverse
from django.utils import timezone

import pytest
from sessions.models import RunStatus, SessionOrigin

from accounts.models import User
from schedules.models import Frequency, ScheduledJob
from tests.unit_tests.dashboard.factories import make_firing, make_run, make_schedule, make_session

pytestmark = pytest.mark.django_db


def _detail(schedule) -> str:
    return reverse("schedule_detail", args=[schedule.pk])


def _form_data(schedule, **overrides) -> dict:
    data = {
        "name": schedule.name,
        "prompt": schedule.prompt,
        "repos": json.dumps(schedule.repos),
        "frequency": schedule.frequency,
        "cron_expression": "",
        "time": "09:00",
        "intent": schedule.intent,
    }
    return data | overrides


def test_detail_page_renders(member_client, member_user):
    schedule = make_schedule(member_user)

    response = member_client.get(_detail(schedule))

    assert response.status_code == 200
    assert "schedules/schedule_detail.html" in [t.name for t in response.templates]
    assert response.context["row"].schedule == schedule
    assert response.context["row"].state == "active"


def test_detail_url_is_under_the_schedule_list():
    assert reverse("schedule_detail", args=[7]) == "/dashboard/schedules/7/"


def test_edit_url_redirects_permanently(member_client, member_user):
    schedule = make_schedule(member_user)

    response = member_client.get(reverse("schedule_update", args=[schedule.pk]))

    assert response.status_code == 301
    assert response.url == _detail(schedule)


def test_other_user_gets_404(member_user):
    schedule = make_schedule(member_user)
    other = User.objects.create_user(username="other", email="other@t.com", password="x")  # noqa: S106
    client = Client()
    client.force_login(other)

    assert client.get(_detail(schedule)).status_code == 404


def test_save_lands_on_the_detail_page(member_client, member_user):
    schedule = make_schedule(member_user)

    response = member_client.post(_detail(schedule), data=_form_data(schedule, name="Renamed"))

    assert response.status_code == 302
    assert response.url == _detail(schedule)
    schedule.refresh_from_db()
    assert schedule.name == "Renamed"


def test_save_keeps_a_paused_schedule_paused(member_client, member_user):
    schedule = make_schedule(member_user, is_enabled=False)

    response = member_client.post(_detail(schedule), data=_form_data(schedule, time="10:30"))

    assert response.status_code == 302
    schedule.refresh_from_db()
    assert (schedule.is_enabled, schedule.next_run_at) == (False, None)


def test_save_ignores_a_posted_is_enabled(member_client, member_user):
    schedule = make_schedule(member_user)

    member_client.post(_detail(schedule), data=_form_data(schedule, is_enabled=""))

    schedule.refresh_from_db()
    assert schedule.is_enabled is True


def test_create_lands_on_the_new_detail_page(member_client):
    response = member_client.post(
        reverse("schedule_create"),
        data={
            "name": "New",
            "prompt": "p",
            "repos": json.dumps([{"repo_id": "a/b", "ref": ""}]),
            "frequency": "daily",
            "time": "09:00",
            "intent": "watch-find",
        },
    )

    assert response.status_code == 302
    assert response.url == _detail(ScheduledJob.objects.get(name="New"))


def test_firings_count_includes_run_now_and_legacy_runs(member_client, member_user):
    schedule = make_schedule(member_user)
    make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.FAILED, minutes_ago=60)
    make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=30)
    legacy = make_session(member_user, scheduled_job=schedule, origin=SessionOrigin.SCHEDULE)
    make_run(legacy, RunStatus.SUCCESSFUL)

    response = member_client.get(_detail(schedule))

    assert response.context["firings_count"] == 3
    schedule.refresh_from_db()
    assert schedule.run_count == 0


def test_recent_firings_are_the_newest_five_newest_first(member_client, member_user):
    schedule = make_schedule(member_user)
    batches = [make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=60 - n)[0] for n in range(7)]

    recent = member_client.get(_detail(schedule)).context["recent_firings"]

    assert [firing.batch_id for firing in recent] == [str(batch) for batch in reversed(batches[2:])]


def test_next_runs_preview_the_saved_cadence(member_client, member_user):
    schedule = make_schedule(member_user, frequency=Frequency.WEEKLY, days_of_week=[1, 4])

    context = member_client.get(_detail(schedule)).context

    assert len(context["next_runs"]) == 3
    assert {run.at.isoweekday() for run in context["next_runs"]} <= {1, 4}
    assert context["summary"][0] == "Every Mon, Thu"
    assert context["paused"] is False


def test_a_paused_schedule_previews_dimmed_runs(member_client, member_user):
    schedule = make_schedule(member_user, is_enabled=False)

    context = member_client.get(_detail(schedule)).context

    assert context["paused"] is True
    assert len(context["next_runs"]) == 3


def test_a_fired_one_off_has_nothing_to_come(member_client, member_user):
    fired = make_schedule(
        member_user,
        frequency=Frequency.ONCE,
        time=None,
        run_at=timezone.now() - timedelta(days=2),
        last_run_at=timezone.now() - timedelta(days=2),
        is_enabled=False,
        run_count=1,
    )

    context = member_client.get(_detail(fired)).context

    assert context["is_fired"] is True
    assert context["next_runs"] == []
    assert context["error"] == ""
    assert context["ran"].startswith("Ran ")


def test_opening_the_page_reads_its_schedule_notices(member_client, member_user):
    schedule = make_schedule(member_user)

    with mock.patch("schedules.views.schedule_viewed.send_robust") as sent:
        member_client.get(_detail(schedule))

    sent.assert_called_once()
