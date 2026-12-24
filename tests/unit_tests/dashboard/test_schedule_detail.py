import json
from datetime import UTC, datetime, timedelta
from unittest import mock

from django.test import Client
from django.urls import reverse
from django.utils import timezone

import pytest
from mcp_connectors.models import MCPServer
from sessions.models import RunStatus, SessionOrigin

from accounts.models import User
from schedules.models import Frequency, ScheduledJob, ScheduleTemplate
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.dashboard.factories import make_firing, make_run, make_schedule, make_session
from tests.unit_tests.mcp_connectors.helpers import make_server, only_servers

pytestmark = pytest.mark.django_db


def _detail(schedule) -> str:
    return reverse("schedule_detail", args=[schedule.pk])


def test_a_portuguese_reader_reads_the_schedule_dates_day_first(member_client, member_user, monkeypatch):
    monkeypatch.setattr("django.utils.timezone.now", lambda: datetime(2026, 12, 10, 8, 0, tzinfo=UTC))
    choose_language(member_user, "pt")
    schedule = make_schedule(member_user)
    make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=60)

    page = member_client.get(_detail(schedule)).content.decode()

    assert "10/12 · 07:00" in page
    assert "10/12/2026" in page


def _fired(user):
    two_days_ago = timezone.now() - timedelta(days=2)
    return make_schedule(
        user,
        frequency=Frequency.ONCE,
        time=None,
        run_at=two_days_ago,
        last_run_at=two_days_ago,
        is_enabled=False,
        run_count=1,
    )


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


@pytest.mark.parametrize("method", ["get", "post"])
def test_edit_url_redirects_keeping_the_request(member_client, member_user, method):
    schedule = make_schedule(member_user)

    response = getattr(member_client, method)(reverse("schedule_update", args=[schedule.pk]))

    assert response.status_code == 307
    assert response.url == _detail(schedule)


def test_a_save_from_an_old_edit_page_still_lands(member_client, member_user):
    schedule = make_schedule(member_user)

    response = member_client.post(
        reverse("schedule_update", args=[schedule.pk]), data=_form_data(schedule, name="Renamed"), follow=True
    )

    assert response.redirect_chain[0] == (_detail(schedule), 307)
    schedule.refresh_from_db()
    assert schedule.name == "Renamed"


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
    fired = _fired(member_user)

    context = member_client.get(_detail(fired)).context

    assert context["is_fired"] is True
    assert context["next_runs"] == []
    assert context["error"] == ""
    assert context["ran"].startswith("Ran ")


def test_an_unedited_one_off_past_its_time_shows_no_error(member_client, member_user):
    stale = make_schedule(
        member_user, frequency=Frequency.ONCE, time=None, run_at=timezone.now() - timedelta(hours=1), is_enabled=False
    )

    context = member_client.get(_detail(stale)).context

    assert context["is_fired"] is False
    assert (context["next_runs"], context["error"]) == ([], "")


def test_a_fired_one_off_refuses_an_edit(member_client, member_user):
    fired = _fired(member_user)

    response = member_client.post(_detail(fired), data=_form_data(fired, frequency="daily", time="09:00"))

    assert response.status_code == 200
    assert response.context["form"].non_field_errors() == [
        "This schedule already ran once. Duplicate it to run it again."
    ]
    fired.refresh_from_db()
    assert fired.frequency == Frequency.ONCE


def test_a_fired_one_off_keeps_its_cadence_chips(member_client, member_user):
    summary = member_client.get(_detail(_fired(member_user))).context["summary"]

    assert summary[0] == "Once"
    assert summary[1]


def test_a_one_off_that_could_not_start_is_not_paused(member_client, member_user):
    failed = make_schedule(
        member_user,
        frequency=Frequency.ONCE,
        time=None,
        run_at=timezone.now() - timedelta(hours=1),
        is_enabled=False,
        failing_since=timezone.now(),
    )

    context = member_client.get(_detail(failed)).context

    assert context["row"].state == "failing"
    assert context["paused"] is False


def test_opening_the_page_reads_its_schedule_notices(member_client, member_user):
    schedule = make_schedule(member_user)

    with mock.patch("schedules.views.schedule_viewed.send_robust") as sent:
        member_client.get(_detail(schedule))

    sent.assert_called_once()


def _page(client, url, data=None):
    from bs4 import BeautifulSoup

    response = client.get(url) if data is None else client.post(url, data=data)
    assert response.status_code == 200
    return BeautifulSoup(response.content, "html.parser")


def test_the_workspace_card_is_the_chats_frame(member_client, member_user):
    response = member_client.get(_detail(make_schedule(member_user)))

    assert "core/_workspace_card.html" in [template.name for template in response.templates]


def test_a_repository_error_shows_in_the_workspace_card(member_client, member_user):
    schedule = make_schedule(member_user)

    page = _page(member_client, _detail(schedule), _form_data(schedule, repos="[]"))

    assert page.select_one(".workspace-card .field-error") is not None


def test_a_cadence_error_shows_under_its_field(member_client, member_user):
    schedule = make_schedule(member_user)

    page = _page(member_client, _detail(schedule), _form_data(schedule, frequency="weekly", time="", days_of_week="2"))

    assert page.select_one("#id_time").parent.select_one(".field-error") is not None


def test_a_failed_save_keeps_the_posted_time_and_date(member_client, member_user):
    schedule = make_schedule(member_user)

    page = _page(
        member_client, _detail(schedule), _form_data(schedule, prompt="", time="10:30", run_at="2027-01-05T08:15")
    )

    assert page.select_one("#id_time")["value"] == "10:30"
    assert page.select_one("#id_run_at")["value"] == "2027-01-05T08:15"


def test_a_failed_save_keeps_the_stored_schedule_around_the_form(member_client, member_user):
    schedule = make_schedule(member_user, name="Nightly audit")

    response = member_client.post(_detail(schedule), data=_form_data(schedule, name="", prompt=""))

    assert response.status_code == 200
    assert response.context["object"].name == "Nightly audit"
    assert response.context["breadcrumbs"][-1]["label"] == '"Nightly audit"'
    assert response.context["form"]["name"].value() == ""


def test_page_has_the_composer_and_workspace(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user)))

    form = page.select_one("form#schedule-form")
    assert form.select_one(".workspace-card input[name=repos]") is not None
    assert form.select_one(".workspace-card input[name=sandbox_environment]") is not None
    assert form.select_one(".chat-composer textarea[name=prompt]") is not None
    assert form.select_one(".chat-composer__model [x-data^=agentPicker]") is not None
    mcp_servers = form.select_one(".chat-composer input[name=mcp_servers]")
    assert isinstance(json.loads(mcp_servers["value"]), list)
    assert mcp_servers[":value"] == "JSON.stringify(mcpSelected)"
    assert page.select_one(".workspace-tag") is None


def test_the_composer_offers_the_owners_mcp_servers_for_every_run(member_client, member_user, admin_client):
    only_servers(("sentry", "active"), ("grafana", "on-demand"))
    make_server("notes", scope=MCPServer.Visibility.USER, user=member_user)

    menu = _page(admin_client, _detail(make_schedule(member_user))).select_one(".chat-composer .tools-menu")

    names = [name.select_one(".truncate").string for name in menu.select(".tools-menu__name")]
    assert names == ["notes", "sentry", "grafana"]
    subtitle = menu.select_one("#tools-menu-subtitle").get_text(strip=True)
    assert subtitle == "Every run of this schedule, once you save"


def test_the_name_is_a_heading_input_of_the_form(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user, name="Nightly audit")))

    name = page.select_one("input.schedule-head__name")
    assert name["form"] == "schedule-form"
    assert name["name"] == "name"
    assert name["value"] == "Nightly audit"


def test_weekly_renders_checked_day_chips(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user, frequency=Frequency.WEEKLY, days_of_week=[1, 4])))

    chips = page.select("label.segmented-nav__item > input[name=days_of_week]")
    assert [chip["value"] for chip in chips] == ["1", "2", "3", "4", "5", "6", "0"]
    assert [chip["value"] for chip in chips if chip.has_attr("checked")] == ["1", "4"]


def test_no_enabled_checkbox_in_form(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user)))

    assert page.select_one("input[name=is_enabled]") is None


def test_mute_is_a_switch(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user, muted=True)))

    mute = page.select_one(".toggle-switch > input.toggle-switch__input[name=muted]")
    assert mute["role"] == "switch"
    assert mute.has_attr("checked")


def test_cadence_inputs_preview_the_next_runs(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user)))

    cadence = page.select_one("#schedule-cadence")
    assert cadence["hx-get"] == reverse("schedule_next_runs")
    assert cadence["hx-include"] == "#schedule-cadence, #next-runs"
    assert cadence["hx-target"] == "#next-runs"
    assert cadence.select_one("input[name=time]") is not None


def test_a_paused_preview_stays_dimmed(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user, is_enabled=False)))

    assert page.select_one("#next-runs input[name=paused]")["value"] == "1"
    assert page.select_one("#schedule-badge").get_text(strip=True) == "Paused"


def test_the_status_region_refreshes_without_touching_the_form(member_client, member_user):
    schedule = make_schedule(member_user)
    page = _page(member_client, _detail(schedule))

    status = page.select_one("#schedule-status")
    assert status["hx-trigger"] == "schedules-changed from:body"
    assert status["hx-select"] == "#schedule-status"
    assert status["hx-select-oob"] == "#schedule-badge, #next-runs"
    assert status.select_one("input[name=name]") is None
    assert status.select_one(f"[hx-post='{reverse('schedule_toggle', args=[schedule.pk])}']") is not None


def test_run_now_comes_back_here_and_waits_for_a_save(member_client, member_user):
    schedule = make_schedule(member_user)
    page = _page(member_client, _detail(schedule))

    run_now = page.select_one(f"form[action='{reverse('schedule_run_now', args=[schedule.pk])}']")
    assert run_now.select_one("input[name=next]")["value"] == _detail(schedule)
    assert run_now.select_one("button")[":disabled"] == "dirty"


def test_pause_waits_for_a_save(member_client, member_user):
    schedule = make_schedule(member_user)
    page = _page(member_client, _detail(schedule))

    toggle = page.select_one(f"[hx-post='{reverse('schedule_toggle', args=[schedule.pk])}']")
    assert toggle[":disabled"] == "dirty"


def test_run_now_is_the_primary_action_until_an_edit(member_client, member_user):
    schedule = make_schedule(member_user)
    page = _page(member_client, _detail(schedule))

    button = page.select_one(f"form[action='{reverse('schedule_run_now', args=[schedule.pk])}'] button")
    assert "btn-accent" in button["class"]
    assert button[":class"] == "{ 'btn-accent': !dirty, 'btn-secondary': dirty }"


def test_a_running_schedule_cannot_be_run_again(member_client, member_user):
    schedule = make_schedule(member_user)
    make_firing(schedule, RunStatus.RUNNING)
    page = _page(member_client, _detail(schedule))

    button = page.select_one(f"form[action='{reverse('schedule_run_now', args=[schedule.pk])}'] button")
    assert button.has_attr("disabled")
    assert "btn-secondary" in button["class"]
    assert "btn-accent" not in button["class"]


def test_the_save_bar_shows_only_with_unsaved_changes(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user)))

    assert page.select_one(".save-bar")["x-show"] == "dirty"


def test_recent_runs_list_the_newest_five_firings(member_client, member_user):
    schedule = make_schedule(member_user)
    for n in range(7):
        make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=60 - n)

    page = _page(member_client, _detail(schedule))

    assert len(page.select(".recent-runs__item")) == 5
    assert page.select_one(".recent-runs__all")["href"] == f"{reverse('session_list')}?schedule={schedule.pk}"


def test_a_schedule_without_firings_has_no_recent_runs(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user)))

    assert page.select_one(".recent-runs") is None


def _about(page) -> list[str]:
    return [text.get_text(" ", strip=True) for text in page.select(".schedule-about__item .schedule-about__text")]


def _created_on_dec_7(schedule):
    ScheduledJob.objects.filter(pk=schedule.pk).update(created=datetime(2026, 12, 7, 10, tzinfo=UTC))


def test_about_says_you_created_it_and_when(member_client, member_user):
    schedule = make_schedule(member_user)
    _created_on_dec_7(schedule)

    assert _about(_page(member_client, _detail(schedule)))[0] == "Created by you on Dec 7, 2026"


def test_about_names_whoever_else_created_it(admin_client, member_user):
    schedule = make_schedule(member_user)
    _created_on_dec_7(schedule)

    owner = member_user.name or member_user.username
    assert _about(_page(admin_client, _detail(schedule)))[0] == f"Created by {owner} on Dec 7, 2026"


def test_about_shows_a_service_account_owner_as_its_glyph(admin_client, service_account):
    schedule = make_schedule(service_account)
    _created_on_dec_7(schedule)

    page = _page(admin_client, _detail(schedule))

    assert _about(page)[0] == "Created by RT on Dec 7, 2026"
    [glyph] = page.select(".schedule-about__item .avatar")
    assert glyph["class"] == ["avatar", "avatar--sm", "avatar--service"]
    assert glyph["aria-label"] == "RT (service account)"


@pytest.mark.parametrize(("firings", "text"), [(0, "Hasn’t run yet"), (1, "Ran once"), (2, "Ran 2 times")])
def test_about_says_how_many_times_it_ran(member_client, member_user, firings, text):
    schedule = make_schedule(member_user)
    for n in range(firings):
        make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.FAILED, minutes_ago=60 - n)

    assert _about(_page(member_client, _detail(schedule)))[1] == text


def test_about_names_the_template_it_came_from(member_client, member_user):
    template = ScheduleTemplate.objects.create(name="Weekly triage", prompt="p", frequency=Frequency.DAILY)
    schedule = make_schedule(member_user, source_template=template)

    assert _about(_page(member_client, _detail(schedule)))[2] == "From the “Weekly triage” template"


def test_about_has_no_template_row_for_a_schedule_made_from_scratch(member_client, member_user):
    assert len(_about(_page(member_client, _detail(make_schedule(member_user))))) == 2


def test_every_about_row_leads_with_an_icon(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user)))

    items = page.select(".schedule-about__item")
    assert items
    for item in items:
        assert item.find().get("aria-hidden") == "true"


def test_the_header_leaves_who_created_it_to_about(member_client, member_user):
    page = _page(member_client, _detail(make_schedule(member_user)))

    assert "created by" not in page.select_one(".schedule-head__meta").get_text().lower()


def test_a_fired_one_off_is_read_only(member_client, member_user):
    only_servers(("sentry", "active"))
    fired = _fired(member_user)

    page = _page(member_client, _detail(fired))

    assert page.select_one("form#schedule-form > fieldset[disabled]") is not None
    assert page.select_one("fieldset[disabled] button.composer-trigger") is not None
    assert page.select_one(".save-bar") is None
    assert page.select_one(f"form[action='{reverse('schedule_run_now', args=[fired.pk])}']") is None
    assert page.select_one(f".schedule-head form[action='{reverse('schedule_duplicate', args=[fired.pk])}']")


def test_a_fired_one_off_shows_when_it_ran_rather_than_paused(member_client, member_user):
    fired = _fired(member_user)

    next_runs = _page(member_client, _detail(fired)).select_one("#next-runs")

    assert "next-runs--paused" not in next_runs["class"]
    assert next_runs.select_one("input[name=paused]") is None
    assert next_runs.select_one(".next-runs__note").get_text(strip=True).startswith("Ran ")


def test_weekly_days_start_on_monday_when_none_are_saved(member_client):
    page = _page(member_client, reverse("schedule_create"))

    checked = page.select("input[name=days_of_week][checked]")
    assert [chip["value"] for chip in checked] == ["1"]
