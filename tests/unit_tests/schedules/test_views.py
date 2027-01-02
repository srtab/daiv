import html as _html
import json
import uuid
from datetime import UTC, datetime, time
from unittest import mock

from django.template.loader import render_to_string
from django.test import Client
from django.urls import reverse
from django.utils.html import escapejs

import pytest
from bs4 import BeautifulSoup
from django_tasks_db.models import DBTaskResult, get_date_max
from plugins.runs import RunPlugin
from sessions.models import Run, RunStatus, SessionOrigin

from accounts.models import User
from schedules.models import DispatchError, Frequency, Intent, ScheduledJob, ScheduleTemplate
from tests.unit_tests.chat.chat_pages import create_session
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.plugins.helpers import install, plugin_json
from tests.unit_tests.translation_stub import ON_MEANINGS, catalog


@pytest.fixture
def schedule(member_user):
    job = ScheduledJob(
        user=member_user,
        name="Daily review",
        prompt="Review open merge requests.",
        repos=[{"repo_id": "owner/repo", "ref": ""}],
        frequency="daily",
        time=time(9, 0),
        is_enabled=True,
    )
    job.compute_next_run()
    job.save()
    return job


@pytest.fixture
def rt_schedule(service_account):
    job = ScheduledJob(
        user=service_account,
        name="Nightly triage",
        prompt="Triage new tickets.",
        repos=[{"repo_id": "acme/infra", "ref": ""}],
        frequency="daily",
        time=time(9, 0),
        is_enabled=True,
    )
    job.compute_next_run()
    job.save()
    return job


def _text(element) -> str:
    return " ".join(element.get_text().split())


@pytest.mark.django_db
class TestScheduleCreateView:
    def test_renders_breadcrumb(self, member_client):
        response = member_client.get(reverse("schedule_create"))
        assert b'data-testid="app-breadcrumb"' in response.content
        assert b"Schedules" in response.content
        assert b"New schedule" in response.content

    def test_a_portuguese_reader_reads_the_days_label_as_days(self, member_user, member_client):
        choose_language(member_user, "pt")

        with catalog(ON_MEANINGS, code="pt"):
            page = BeautifulSoup(member_client.get(reverse("schedule_create")).content, "html.parser")

        assert page.select_one("#schedule-cadence-days").get_text(strip=True) == "Nos dias"

    def test_form_renders_muted_checkbox(self, member_client):
        response = member_client.get(reverse("schedule_create"))
        assert response.status_code == 200
        assert 'name="muted"' in response.content.decode()

    def test_create_page_has_no_recent_runs(self, member_client):
        from bs4 import BeautifulSoup

        page = BeautifulSoup(member_client.get(reverse("schedule_create")).content, "html.parser")

        assert page.select_one("#next-runs") is not None
        assert page.select_one(".recent-runs") is None
        assert page.select_one(".schedule-about") is None
        assert page.select_one(".save-bar button[type=submit]").get_text(strip=True) == "Create schedule"
        assert not page.select_one(".save-bar").has_attr("x-show")

    def test_the_workspace_card_names_and_caps_at_the_hand_off_limit(self, member_client, monkeypatch):
        monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "3")

        card = str(
            BeautifulSoup(member_client.get(reverse("schedule_create")).content, "html.parser").select_one(
                '[data-testid="workspace-card"]'
            )
        )

        assert "up to 3" in card and "maxRepos: 3," in card


def _repos(count: int) -> list[dict]:
    return [{"repo_id": f"a/r{i}", "ref": ""} for i in range(count)]


@pytest.mark.django_db
class TestScheduleDefaultTime:
    @staticmethod
    def _page(client, url) -> BeautifulSoup:
        return BeautifulSoup(client.get(url).content, "html.parser")

    @staticmethod
    def _source(user, **cadence) -> ScheduledJob:
        return ScheduledJob.objects.create(
            user=user, name="source", prompt="hello", repos=[{"repo_id": "x/y", "ref": ""}], **cadence
        )

    def test_a_new_schedule_starts_at_nine_and_lists_its_next_runs(self, member_client):
        page = self._page(member_client, reverse("schedule_create"))
        assert page.select_one("#id_time")["value"] == "09:00"
        runs = page.select(".next-runs__row")
        assert len(runs) == 3
        assert all("09:00" in _text(run) for run in runs)

    @pytest.mark.parametrize(
        ("cadence", "shown"),
        [
            ({"frequency": Frequency.DAILY, "time": time(18, 0)}, "18:00"),
            ({"frequency": Frequency.DAILY, "time": time(0, 0)}, "00:00"),
            ({"frequency": Frequency.HOURLY}, "09:00"),
        ],
    )
    def test_a_duplicate_keeps_its_time_or_starts_at_nine(self, member_client, member_user, cadence, shown):
        source = self._source(member_user, **cadence)
        page = self._page(member_client, reverse("schedule_create") + f"?from={source.pk}")
        assert page.select_one("#id_time")["value"] == shown

    def test_a_saved_schedule_shows_its_own_time(self, member_client, member_user):
        timed = self._source(member_user, frequency=Frequency.DAILY, time=time(18, 0))
        hourly = self._source(member_user, frequency=Frequency.HOURLY)
        timed_page, hourly_page = (
            self._page(member_client, reverse("schedule_detail", args=[schedule.pk])) for schedule in (timed, hourly)
        )
        assert timed_page.select_one("#id_time")["value"] == "18:00"
        assert not hourly_page.select_one("#id_time").get("value")

    def test_an_hourly_schedule_ignores_the_time_the_form_opened_with(self, member_client):
        response = member_client.post(
            reverse("schedule_create"),
            {
                "name": "hourly",
                "prompt": "p",
                "repos": json.dumps([{"repo_id": "x/y", "ref": ""}]),
                "frequency": Frequency.HOURLY,
                "time": "09:00",
                "intent": Intent.WATCH_FIND,
            },
        )
        assert response.status_code == 302
        saved = ScheduledJob.objects.get(name="hourly")
        assert saved.time is None
        assert saved.get_effective_cron() == "0 * * * *"
        assert saved.next_run_at.minute == 0


@pytest.mark.django_db
class TestScheduleToggleView:
    @pytest.mark.parametrize("is_enabled", [True, False], ids=["pause", "resume"])
    def test_a_schedule_saved_over_a_lowered_limit_is_not_toggled(
        self, member_client, schedule, monkeypatch, is_enabled
    ):
        ScheduledJob.objects.filter(pk=schedule.pk).update(repos=_repos(5), is_enabled=is_enabled)
        monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "3")

        response = member_client.post(reverse("schedule_toggle", args=[schedule.pk]))

        assert response.status_code == 200
        assert json.loads(response["HX-Trigger"]) == {
            "schedule-toggle-error": {
                "message": "This schedule lists more repositories than the 3 a schedule can take. Edit it to remove "
                "some, then pause or resume it."
            }
        }
        schedule.refresh_from_db()
        assert schedule.is_enabled is is_enabled

    def test_pause_enabled_schedule(self, member_client, schedule):
        assert schedule.is_enabled is True
        response = member_client.post(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 200
        schedule.refresh_from_db()
        assert schedule.is_enabled is False
        assert schedule.next_run_at is None

    def test_resume_disabled_schedule(self, member_client, schedule):
        schedule.is_enabled = False
        schedule.next_run_at = None
        schedule.save()
        response = member_client.post(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 200
        schedule.refresh_from_db()
        assert schedule.is_enabled is True
        assert schedule.next_run_at is not None

    @pytest.mark.parametrize("is_enabled", [True, False], ids=["pause", "resume"])
    def test_a_toggle_asks_the_list_to_reload(self, member_client, schedule, is_enabled):
        ScheduledJob.objects.filter(pk=schedule.pk).update(is_enabled=is_enabled)

        response = member_client.post(reverse("schedule_toggle", args=[schedule.pk]))

        assert response.content == b""
        assert response["HX-Trigger"] == "schedules-changed"
        assert response["HX-Reswap"] == "none"

    def test_rejects_get(self, member_client, schedule):
        response = member_client.get(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 405

    def test_other_user_cannot_toggle(self, schedule):
        """A non-admin user other than the owner cannot toggle."""
        other = User.objects.create_user(username="other", email="other@test.com", password="testpass123")  # noqa: S106
        client = Client()
        client.force_login(other)
        response = client.post(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 404

    def test_admin_can_toggle_any_schedule(self, admin_client, schedule):
        response = admin_client.post(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 200
        schedule.refresh_from_db()
        assert schedule.is_enabled is False

    def test_unauthenticated_redirects_to_login(self, schedule):
        client = Client()
        response = client.post(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 302

    def test_nonexistent_schedule_returns_404(self, member_client):
        response = member_client.post(reverse("schedule_toggle", args=[99999]))
        assert response.status_code == 404

    def test_resume_with_invalid_config_returns_unchanged_row(self, member_client, schedule):
        # Corrupt the schedule: daily frequency requires a time, but we null it out.
        # No DB constraint protects this, so the raw update succeeds.
        ScheduledJob.objects.filter(pk=schedule.pk).update(time=None, is_enabled=False, next_run_at=None)
        response = member_client.post(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 200
        assert response["HX-Trigger"] == "schedule-toggle-error"
        assert response.content == b""
        schedule.refresh_from_db()
        assert schedule.is_enabled is False
        assert schedule.next_run_at is None

    def test_resume_fired_one_off_is_rejected(self, member_client, member_user):
        from datetime import timedelta

        from django.utils import timezone

        past = timezone.now() - timedelta(hours=1)
        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="fired one-off",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.ONCE,
            run_at=past,
            is_enabled=False,
            next_run_at=None,
            run_count=1,
            last_run_at=past,
        )
        response = member_client.post(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 200
        assert response.headers.get("HX-Trigger") == "schedule-toggle-error"
        assert response.content == b""
        schedule.refresh_from_db()
        assert schedule.is_enabled is False

    def test_resume_stale_one_off_is_rejected(self, member_client, member_user):
        """A paused-then-stale ONCE (run_count=0, run_at in the past) cannot be re-armed.

        Without this guard the toggle's ``compute_next_run`` would set ``next_run_at = run_at``
        in the past, causing the dispatcher to fire immediately on the next minute tick.
        """
        from datetime import timedelta

        from django.utils import timezone

        past = timezone.now() - timedelta(hours=1)
        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="stale one-off",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.ONCE,
            run_at=past,
            is_enabled=False,
            next_run_at=None,
            run_count=0,
        )
        response = member_client.post(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 200
        assert response.headers.get("HX-Trigger") == "schedule-toggle-error"
        assert response.content == b""
        schedule.refresh_from_db()
        assert schedule.is_enabled is False
        assert schedule.next_run_at is None

    def test_resume_paused_future_one_off_succeeds(self, member_client, member_user):
        """A paused ONCE with run_at still in the future is a legitimate resume."""
        from datetime import timedelta

        from django.utils import timezone

        future = timezone.now() + timedelta(hours=2)
        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="paused future one-off",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.ONCE,
            run_at=future,
            is_enabled=False,
            next_run_at=None,
            run_count=0,
        )
        response = member_client.post(reverse("schedule_toggle", args=[schedule.pk]))
        assert response.status_code == 200
        assert response["HX-Trigger"] == "schedules-changed"
        schedule.refresh_from_db()
        assert schedule.is_enabled is True
        assert schedule.next_run_at == future


@pytest.mark.django_db(transaction=True)
class TestScheduleRunNowView:
    @staticmethod
    def _make_task_row():
        tid = uuid.uuid4()
        DBTaskResult.objects.create(
            id=tid,
            status="READY",
            task_path="sessions.executor.tasks.run_job_task",
            args_kwargs={"args": [], "kwargs": {}},
            queue_name="default",
            backend_name="default",
            run_after=get_date_max(),
            return_value={},
        )
        m = mock.MagicMock()
        m.id = tid
        return m

    @staticmethod
    async def _amake_task_row():
        tid = uuid.uuid4()
        await DBTaskResult.objects.acreate(
            id=tid,
            status="READY",
            task_path="sessions.executor.tasks.run_job_task",
            args_kwargs={"args": [], "kwargs": {}},
            queue_name="default",
            backend_name="default",
            run_after=get_date_max(),
            return_value={},
        )
        m = mock.MagicMock()
        m.id = tid
        return m

    def test_enqueues_single_repo_and_redirects_to_session_detail(self, member_client, member_user, schedule):
        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=self._make_task_row())
            response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]))

        assert response.status_code == 302
        run = Run.objects.get(session__scheduled_job=schedule)
        assert run.trigger_type == SessionOrigin.SCHEDULE
        assert run.batch_id is not None
        assert response.url == reverse("session_detail", kwargs={"thread_id": run.session_id})

    def test_multi_repo_redirects_to_batch_filtered_activity_list(self, member_client, member_user, schedule):
        schedule.repos = [{"repo_id": "a/b", "ref": ""}, {"repo_id": "c/d", "ref": ""}]
        schedule.save(update_fields=["repos"])

        async def _aenq(**kwargs):
            return await self._amake_task_row()

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue.side_effect = _aenq
            response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]))

        assert response.status_code == 302
        assert "batch=" in response.url
        runs = list(Run.objects.filter(session__scheduled_job=schedule))
        assert len(runs) == 2
        assert len({r.batch_id for r in runs}) == 1

    def test_runs_every_saved_repository_over_a_lowered_limit(self, member_client, schedule, monkeypatch):
        ScheduledJob.objects.filter(pk=schedule.pk).update(repos=_repos(5))
        monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "3")

        async def _aenq(**kwargs):
            return await self._amake_task_row()

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue.side_effect = _aenq
            response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]))

        assert response.status_code == 302
        assert Run.objects.filter(session__scheduled_job=schedule).count() == 5

    def test_refuses_a_fired_one_off(self, member_client, schedule):
        ScheduledJob.objects.filter(pk=schedule.pk).update(frequency=Frequency.ONCE, is_enabled=False, run_count=1)

        with mock.patch("schedules.views.submit_batch_runs") as m_submit:
            response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]))

        assert response.status_code == 302
        assert response.url == reverse("schedule_list")
        m_submit.assert_not_called()

    def test_works_on_disabled_schedule(self, member_client, schedule):
        schedule.is_enabled = False
        schedule.next_run_at = None
        schedule.save(update_fields=["is_enabled", "next_run_at"])

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=self._make_task_row())
            response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]))

        assert response.status_code == 302
        run = Run.objects.get(session__scheduled_job=schedule)
        assert response.url == reverse("session_detail", kwargs={"thread_id": run.session_id})

    def test_enqueue_failure_returns_error_message(self, member_client, schedule):
        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(side_effect=RuntimeError("backend down"))
            response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]), follow=True)

        # All repos failed → the schedule_list view shows a warning. The Run row
        # exists (created before the enqueue attempt) and is marked FAILED so the
        # audit trail remains visible.
        assert response.status_code == 200
        runs = list(Run.objects.filter(session__scheduled_job=schedule))
        assert runs and all(r.status == RunStatus.FAILED for r in runs)
        content = response.content.decode()
        assert "triggered with failures" in content or "Failed to trigger" in content

    def test_denied_repo_shows_error_and_creates_no_run(self, member_client, schedule):
        """An owner who lost repo access clicks Run now → dedicated deny branch: redirect to
        schedule_list with the deny message and, crucially, no Run row (the check fires
        before run creation, so this must not fall through to the generic handler)."""
        from codebase.authorization import RepositoryAccessDenied

        with mock.patch("sessions.admission.assert_can_run", side_effect=RepositoryAccessDenied(["owner/repo"])):
            response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]), follow=True)

        assert response.status_code == 200
        assert response.redirect_chain[-1][0] == reverse("schedule_list")
        assert not Run.objects.filter(session__scheduled_job=schedule).exists()
        content = response.content.decode()
        assert "was not triggered" in content
        assert "Repository not found or not accessible: owner/repo." in content

    def test_run_now_persists_explicit_env_on_run(self, member_client, member_user, schedule):
        """Schedule with an explicit env → run-now stamps that env on the generated Run."""
        from sandbox_envs.models import SandboxEnvironment, Visibility

        env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=member_user, name="prod", base_image="x")
        schedule.sandbox_environment = env
        schedule.save(update_fields=["sandbox_environment"])

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=self._make_task_row())
            response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]))

        assert response.status_code == 302
        run = Run.objects.get(session__scheduled_job=schedule)
        assert run.sandbox_environment_id == env.id

    def test_run_now_stamps_the_schedules_switches_onto_session(self, member_client, member_user, schedule):
        schedule.mcp_overrides = {"tool-x": "off"}
        schedule.plugin_overrides = {"devkit": "on"}
        schedule.save(update_fields=["mcp_overrides", "plugin_overrides"])

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=self._make_task_row())
            response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]))

        assert response.status_code == 302
        from sessions.models import Session

        session = Session.objects.get(scheduled_job=schedule)
        assert (session.mcp_overrides, session.plugin_overrides) == ({"tool-x": "off"}, {"devkit": "on"})
        assert m_task.aenqueue.call_args.kwargs["plugin_switches"] is True

    def test_an_admins_run_now_acts_without_the_members_plugins(self, admin_client, admin_user, member_user, schedule):
        install(member_user, plugin_json(name="hers"), status="on-demand")
        schedule.plugin_overrides = {"hers": "on"}
        schedule.save(update_fields=["plugin_overrides"])

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=self._make_task_row())
            admin_client.post(reverse("schedule_run_now", args=[schedule.pk]))

        acting = m_task.aenqueue.call_args.kwargs["user_id"]
        assert acting != member_user.pk
        assert RunPlugin.for_user(acting) == ()

    def test_run_now_auto_resolves_against_schedule_owner_not_request_user(
        self, member_client, member_user, schedule, admin_user
    ):
        """ScheduleRunNowView.post intentionally resolves Auto against ``schedule.user``,
        not ``request.user`` — locks parity with the cron dispatcher. If a future change
        switches to request.user, this test fails."""
        from sandbox_envs.models import SandboxEnvironment, Visibility

        SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).delete()
        SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Default", base_image="x", is_default=True)
        # Owner's USER env claiming the schedule's repo; admin (request.user) has none.
        owner_env = SandboxEnvironment.objects.create(
            scope=Visibility.USER, user=member_user, name="owner-env", base_image="x", repo_ids=["owner/repo"]
        )

        from django.test import Client

        admin_client = Client()
        admin_client.force_login(admin_user)
        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=self._make_task_row())
            response = admin_client.post(reverse("schedule_run_now", args=[schedule.pk]))

        assert response.status_code == 302
        run = Run.objects.get(session__scheduled_job=schedule)
        assert run.sandbox_environment_id == owner_env.id

    @pytest.mark.usefixtures("model_providers")
    @pytest.mark.parametrize(
        ("own", "expected", "ends"),
        [
            ({}, ("openrouter:z-ai/glm-5.4", "high"), True),
            ({"agent_model": "openrouter:z-ai/glm-5.2"}, ("openrouter:z-ai/glm-5.2", "high"), False),
        ],
        ids=["names-nothing", "names-a-model"],
    )
    def test_a_service_accounts_schedule_runs_on_its_defaults_where_it_names_none(
        self, admin_client, service_account, rt_schedule, own, expected, ends
    ):
        User.objects.filter(pk=service_account.pk).update(
            default_agent_model="openrouter:z-ai/glm-5.4",
            default_agent_thinking_level="high",
            default_model_failing_since=datetime.now(tz=UTC),
        )
        ScheduledJob.objects.filter(pk=rt_schedule.pk).update(**own)

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=self._make_task_row())
            admin_client.post(reverse("schedule_run_now", args=[rt_schedule.pk]))

        run = Run.objects.get(session__scheduled_job=rt_schedule)
        assert (run.agent_model, run.agent_thinking_level) == expected
        assert (User.objects.get(pk=service_account.pk).default_model_failing_since is None) is ends

    @pytest.mark.usefixtures("model_providers")
    def test_an_unusable_account_default_starts_nothing_and_says_why(self, admin_client, service_account, rt_schedule):
        User.objects.filter(pk=service_account.pk).update(default_agent_model="off:model-x")

        response = admin_client.post(reverse("schedule_run_now", args=[rt_schedule.pk]), follow=True)

        assert not Run.objects.exists()
        [message] = response.context["messages"]
        assert message.level_tag == "error"
        assert "RT's default model, off:model-x, is no longer available" in message.message


@pytest.mark.django_db
class TestScheduleCreateViewSubscribers:
    def test_owner_passed_to_form_on_create(self, member_client, member_user):
        import json as _json

        alice = User.objects.create_user(username="alice", email="a@t.com", password="x")  # noqa: S106
        payload = {
            "name": "Daily",
            "prompt": "p",
            "repos": _json.dumps([{"repo_id": "x/y", "ref": ""}]),
            "frequency": "daily",
            "cron_expression": "",
            "time": "09:00",
            "intent": "watch-find",
            "subscribers": [str(alice.pk)],
        }
        response = member_client.post(reverse("schedule_create"), data=payload)
        assert response.status_code in (302, 200), response.content.decode()[:400]
        schedule = ScheduledJob.objects.get(name="Daily")
        assert list(schedule.subscribers.all()) == [alice]
        assert schedule.user == member_user

    def test_owner_rejected_as_own_subscriber_on_create(self, member_client, member_user):
        import json as _json

        payload = {
            "name": "Daily",
            "prompt": "p",
            "repos": _json.dumps([{"repo_id": "x/y", "ref": ""}]),
            "frequency": "daily",
            "cron_expression": "",
            "time": "09:00",
            "intent": "watch-find",
            "subscribers": [str(member_user.pk)],
        }
        response = member_client.post(reverse("schedule_create"), data=payload)
        assert response.status_code == 200
        assert not ScheduledJob.objects.filter(name="Daily").exists()


@pytest.mark.django_db
class TestScheduleUpdateViewSubscribers:
    def test_subscriber_search_leaves_service_accounts_out(self, member_client, schedule):
        page = member_client.get(reverse("schedule_detail", args=[schedule.pk])).content.decode()

        assert f'hx-get="{reverse("picker_users")}?people=1"' in page

    def test_update_form_prefills_selected_subscribers(self, member_client, schedule):
        alice = User.objects.create_user(username="alice", email="a@t.com", password="x")  # noqa: S106
        schedule.subscribers.add(alice)
        response = member_client.get(reverse("schedule_detail", args=[schedule.pk]))
        html = response.content.decode()
        assert "alice" in html

    def test_subscriber_initial_json_carries_avatar_fields(self, member_client, schedule):
        # The Alpine chip in ``_subscriber_picker.html`` reads ``u.initials`` and
        # ``u.color_index`` — losing them from the payload would silently break
        # the rendered avatar without failing any other test.
        import html as _html
        import json as _json
        import re

        alice = User.objects.create_user(username="alice", email="a@t.com", password="x", name="Alice Doe")  # noqa: S106
        schedule.subscribers.add(alice)
        page = member_client.get(reverse("schedule_detail", args=[schedule.pk])).content.decode()
        # `x-data="subscriberPicker({ initial: [...] })"` — JSON's double quotes
        # get HTML-escaped to `&quot;` inside the attribute, so unescape first.
        match = re.search(r"subscriberPicker\(\{\s*initial:\s*(\[.*?\])\s*\}\)", _html.unescape(page))
        assert match, "subscriberPicker x-data init not found in rendered HTML"
        rows = _json.loads(match.group(1))
        assert len(rows) == 1
        assert rows[0]["initials"] == "AD"
        assert isinstance(rows[0]["color_index"], int)
        assert 0 <= rows[0]["color_index"] < 10

    def test_create_form_renders_picker_markers(self, member_client):
        response = member_client.get(reverse("schedule_create"))
        html = response.content.decode()
        assert 'id="id_subscribers"' in html
        assert "subscriberPicker" in html
        assert "Subscribers" in html

    def test_owner_passed_to_form_on_update(self, member_client, schedule):
        import json as _json

        alice = User.objects.create_user(username="alice", email="a@t.com", password="x")  # noqa: S106
        payload = {
            "name": schedule.name,
            "prompt": schedule.prompt,
            "repos": _json.dumps(schedule.repos),
            "frequency": schedule.frequency,
            "cron_expression": "",
            "time": "09:00",
            "intent": "watch-find",
            "is_enabled": "true",
            "subscribers": [str(alice.pk)],
        }
        response = member_client.post(reverse("schedule_detail", args=[schedule.pk]), data=payload)
        assert response.status_code in (302, 200), response.content.decode()[:400]
        schedule.refresh_from_db()
        assert list(schedule.subscribers.all()) == [alice]

    def test_a_service_accounts_schedule_page_has_no_subscriber_picker(self, admin_client, rt_schedule):
        response = admin_client.get(reverse("schedule_detail", args=[rt_schedule.pk]))

        soup = BeautifulSoup(response.content, "html.parser")
        note = soup.select_one('[data-testid="service-account-subscribers-note"]')
        assert soup.select_one('select[name="subscribers"]') is None
        assert "Add subscriber" not in response.content.decode()
        assert _text(note) == "Subscribers RT's runs reach the subscribers on RT's page."
        assert note.select_one("a")["href"] == reverse("service_account_detail", args=[rt_schedule.user_id])

    def test_saving_a_service_accounts_schedule_with_a_subscriber_is_refused(
        self, admin_client, rt_schedule, member_user
    ):
        payload = {
            "name": rt_schedule.name,
            "prompt": rt_schedule.prompt,
            "repos": json.dumps(rt_schedule.repos),
            "frequency": rt_schedule.frequency,
            "cron_expression": "",
            "time": "09:00",
            "intent": "watch-find",
            "is_enabled": "true",
            "subscribers": [str(member_user.pk)],
        }

        response = admin_client.post(reverse("schedule_detail", args=[rt_schedule.pk]), data=payload)

        assert response.status_code == 200
        note = BeautifulSoup(response.content, "html.parser").select_one(
            '[data-testid="service-account-subscribers-note"]'
        )
        assert _text(note.select_one(".field-error")) == (
            "RT's runs reach the subscribers on RT's page, so its schedules take no subscribers."
        )
        assert not rt_schedule.subscribers.exists()


@pytest.mark.django_db
class TestScheduleUnsubscribeView:
    def _subscriber(self, username="sub1"):
        return User.objects.create_user(username=username, email=f"{username}@t.com", password="x")  # noqa: S106

    def test_subscriber_can_unsubscribe(self, schedule):
        sub = self._subscriber()
        schedule.subscribers.add(sub)

        client = Client()
        client.force_login(sub)
        response = client.post(reverse("schedule_unsubscribe", args=[schedule.pk]))
        assert response.status_code == 302
        schedule.refresh_from_db()
        assert sub not in schedule.subscribers.all()

    def test_non_subscriber_gets_404(self, schedule):
        other = self._subscriber("other")
        client = Client()
        client.force_login(other)
        response = client.post(reverse("schedule_unsubscribe", args=[schedule.pk]))
        assert response.status_code == 404

    def test_owner_gets_404(self, member_client, schedule):
        response = member_client.post(reverse("schedule_unsubscribe", args=[schedule.pk]))
        assert response.status_code == 404

    def test_rejects_get(self, schedule):
        sub = self._subscriber()
        schedule.subscribers.add(sub)
        client = Client()
        client.force_login(sub)
        response = client.get(reverse("schedule_unsubscribe", args=[schedule.pk]))
        assert response.status_code == 405

    def test_next_redirect_honored_when_safe(self, schedule):
        sub = self._subscriber()
        schedule.subscribers.add(sub)
        client = Client()
        client.force_login(sub)
        response = client.post(
            reverse("schedule_unsubscribe", args=[schedule.pk]), data={"next": "/dashboard/activity/"}
        )
        assert response.status_code == 302
        assert response.url == "/dashboard/activity/"

    def test_unsafe_next_falls_back_to_session_list(self, schedule):
        sub = self._subscriber()
        schedule.subscribers.add(sub)
        client = Client()
        client.force_login(sub)
        response = client.post(
            reverse("schedule_unsubscribe", args=[schedule.pk]), data={"next": "https://evil.example.com/phish"}
        )
        assert response.status_code == 302
        assert response.url == reverse("session_list")

    def test_unauthenticated_redirects_to_login(self, schedule):
        client = Client()
        response = client.post(reverse("schedule_unsubscribe", args=[schedule.pk]))
        assert response.status_code == 302
        assert "/login" in response.url or "/accounts/" in response.url

    def test_nonexistent_schedule_returns_404(self, member_client):
        response = member_client.post(reverse("schedule_unsubscribe", args=[99999]))
        assert response.status_code == 404


@pytest.mark.django_db
class TestScheduleCreateViewSourceTemplate:
    def _payload(self, **overrides):
        import json as _json

        base = {
            "name": "From tpl",
            "prompt": "p",
            "repos": _json.dumps([{"repo_id": "x/y", "ref": ""}]),
            "frequency": "daily",
            "cron_expression": "",
            "time": "09:00",
            "intent": "watch-find",
        }
        base.update(overrides)
        return base

    def test_source_template_set_when_query_param_present(self, member_client, admin_user):
        tpl = ScheduleTemplate.objects.create(
            name="T", prompt="p", frequency=Frequency.DAILY, time=time(9, 0), created_by=admin_user
        )
        url = f"{reverse('schedule_create')}?template={tpl.pk}"
        response = member_client.post(url, data=self._payload())
        assert response.status_code == 302, response.content.decode()[:400]
        schedule = ScheduledJob.objects.get(name="From tpl")
        assert schedule.source_template_id == tpl.pk

    def test_source_template_null_when_no_query_param(self, member_client):
        response = member_client.post(reverse("schedule_create"), data=self._payload())
        assert response.status_code == 302, response.content.decode()[:400]
        schedule = ScheduledJob.objects.get(name="From tpl")
        assert schedule.source_template_id is None

    def test_source_template_null_when_query_param_invalid(self, member_client):
        url = f"{reverse('schedule_create')}?template=99999"
        response = member_client.post(url, data=self._payload())
        assert response.status_code == 302, response.content.decode()[:400]
        schedule = ScheduledJob.objects.get(name="From tpl")
        assert schedule.source_template_id is None

    def test_template_intent_prefills_create_form(self, member_client, admin_user):
        """AC2: the ``?template=<id>`` GET prefill carries the template's intent into the form."""
        tpl = ScheduleTemplate.objects.create(
            name="T",
            prompt="p",
            frequency=Frequency.DAILY,
            time=time(9, 0),
            intent=Intent.REPORT,
            created_by=admin_user,
        )
        response = member_client.get(f"{reverse('schedule_create')}?template={tpl.pk}")
        assert response.status_code == 200
        assert response.context["form"].initial["intent"] == Intent.REPORT


@pytest.mark.django_db
class TestScheduleDuplicateFlow:
    def test_create_view_with_from_param_prefills(self, member_client, member_user):
        from datetime import timedelta

        from django.utils import timezone

        future = timezone.now() + timedelta(hours=2)
        source = ScheduledJob.objects.create(
            user=member_user,
            name="source",
            prompt="hello",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.ONCE,
            run_at=future,
        )
        response = member_client.get(reverse("schedule_create") + f"?from={source.pk}")
        assert response.status_code == 200
        content = response.content.decode()
        assert "source" in content
        assert "hello" in content

    def test_create_view_from_param_prefills_intent(self, member_client, member_user):
        """AC2: job→job duplicate (``?from=<pk>``) carries the source schedule's intent."""
        source = ScheduledJob.objects.create(
            user=member_user,
            name="source",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.DAILY,
            time="09:00",
            intent=Intent.DO_CHANGE,
        )
        response = member_client.get(reverse("schedule_create") + f"?from={source.pk}")
        assert response.status_code == 200
        assert response.context["form"].initial["intent"] == Intent.DO_CHANGE

    def test_create_view_from_param_carries_the_tools_selection_and_env(self, member_client, member_user):
        """Duplicating dropped both silently: the copy came up with the default server pool and
        Auto, which reads as "same schedule" right up until it runs against different tooling."""
        from mcp_connectors.models import MCPServer
        from sandbox_envs.models import SandboxEnvironment, Visibility

        from tests.unit_tests.mcp_connectors.helpers import only_servers

        only_servers(("opt-in", MCPServer.Status.ON_DEMAND))
        env = SandboxEnvironment.objects.create(name="heavy", scope=Visibility.GLOBAL)
        source = ScheduledJob.objects.create(
            user=member_user,
            name="source",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.DAILY,
            time="09:00",
            sandbox_environment=env,
            mcp_overrides={"opt-in": "on"},
            plugin_overrides={"always": "off", "picked": "on"},
        )
        install(member_user, plugin_json(name="always"))
        install(member_user, plugin_json(name="picked"), status="on-demand")

        response = member_client.get(reverse("schedule_create") + f"?from={source.pk}")

        assert response.status_code == 200
        form = response.context["form"]
        assert form.fields["mcp_servers"].initial == {"opt-in": True}
        assert form.fields["plugins"].initial == {"always": False, "picked": True}
        assert form.initial["sandbox_environment"] == env

    def test_create_view_with_unknown_from_pk_falls_back_to_blank(self, member_client):
        response = member_client.get(reverse("schedule_create") + "?from=999999")
        assert response.status_code == 200

    def test_create_view_from_param_for_other_user_falls_back_to_blank_form(self, member_user):
        """``?from=<other_user_pk>`` on the create view does NOT 404; it silently degrades.

        The owner-scoped ``_source_schedule`` returns ``None`` so the form renders
        empty, preventing information leaks via the create form. The hard 404 boundary
        lives on ``ScheduleDuplicateView`` (see sibling test).
        """
        from django.test import Client

        other = User.objects.create_user(username="other", email="o@t.com", password="x")  # noqa: S106
        future_job = ScheduledJob.objects.create(
            user=other,
            name="theirs",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency="daily",
            time="09:00",
        )
        c = Client()
        c.force_login(User.objects.create_user(username="me", email="me@t.com", password="x"))  # noqa: S106
        response = c.get(reverse("schedule_create") + f"?from={future_job.pk}")
        assert response.status_code == 200
        assert "theirs" not in response.content.decode()

    def test_duplicate_view_redirects_to_create_with_from_param(self, member_client, member_user):
        source = ScheduledJob.objects.create(
            user=member_user,
            name="source",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency="daily",
            time="09:00",
        )
        response = member_client.post(reverse("schedule_duplicate", args=[source.pk]))
        assert response.status_code == 302
        assert response.url == reverse("schedule_create") + f"?from={source.pk}"

    def test_duplicate_view_for_other_user_returns_404(self, member_user):
        """The actual cross-user security boundary lives on the duplicate POST endpoint."""
        from django.test import Client

        other = User.objects.create_user(username="other2", email="o2@t.com", password="x")  # noqa: S106
        source = ScheduledJob.objects.create(
            user=other,
            name="theirs",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency="daily",
            time="09:00",
        )
        c = Client()
        c.force_login(User.objects.create_user(username="me2", email="me2@t.com", password="x"))  # noqa: S106
        response = c.post(reverse("schedule_duplicate", args=[source.pk]))
        assert response.status_code == 404

    def test_create_view_from_fired_one_off_carries_stale_run_at_form_rejects(self, member_client, member_user):
        """Duplicating a fired one-off prefills the past run_at; submission without changing it must fail."""
        from datetime import timedelta

        from django.utils import timezone

        past = timezone.now() - timedelta(hours=1)
        fired = ScheduledJob.objects.create(
            user=member_user,
            name="fired-source",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.ONCE,
            run_at=past,
            is_enabled=False,
            next_run_at=None,
            run_count=1,
            last_run_at=past,
        )

        # GET prefills the past run_at into the form initial.
        response = member_client.get(reverse("schedule_create") + f"?from={fired.pk}")
        assert response.status_code == 200
        assert response.context["form"].initial["run_at"] == past

        # POST without changing run_at must be rejected by the future-time validator.
        response = member_client.post(
            reverse("schedule_create"),
            data={
                "name": "duplicate",
                "prompt": "p",
                "repos": '[{"repo_id": "x/y", "ref": ""}]',
                "frequency": Frequency.ONCE,
                "cron_expression": "",
                "time": "",
                "run_at": past.strftime("%Y-%m-%dT%H:%M"),
                "intent": Intent.WATCH_FIND,
            },
        )
        assert response.status_code == 200
        assert "run_at" in response.context["form"].errors


@pytest.mark.django_db
class TestScheduleViewsEnvContext:
    def test_create_view_provides_sandbox_envs(self, member_client):
        response = member_client.get(reverse("schedule_create"))
        assert response.status_code == 200
        assert "sandbox_envs" in response.context
        envs = list(response.context["sandbox_envs"])
        assert any(e.scope == "global" and e.is_default for e in envs)
        assert response.context["selected_sandbox_env_id"] == ""

    def test_update_view_provides_sandbox_envs(self, member_client, member_user):
        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="nightly",
            prompt="ping",
            repos=[{"repo_id": "r/x", "ref": "main"}],
            frequency=Frequency.DAILY,
            time="03:00:00",
        )

        response = member_client.get(reverse("schedule_detail", args=[schedule.pk]))
        assert response.status_code == 200
        assert "sandbox_envs" in response.context
        envs = list(response.context["sandbox_envs"])
        assert any(e.scope == "global" and e.is_default for e in envs)
        assert response.context["selected_sandbox_env_id"] == ""

    def test_update_view_preselects_saved_env(self, member_client, member_user):
        from sandbox_envs.models import SandboxEnvironment, Visibility

        env = SandboxEnvironment.objects.create(
            scope=Visibility.USER, user=member_user, name="dev", base_image="alpine"
        )
        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="nightly",
            prompt="ping",
            repos=[{"repo_id": "r/x", "ref": "main"}],
            frequency=Frequency.DAILY,
            time="03:00:00",
            sandbox_environment=env,
        )

        response = member_client.get(reverse("schedule_detail", args=[schedule.pk]))
        assert response.status_code == 200
        assert response.context["selected_sandbox_env_id"] == str(env.id)


@pytest.mark.django_db
class TestScheduleFailingState:
    @staticmethod
    def _fail(schedule, error=DispatchError.REPO_ACCESS_DENIED, repo_ids=("owner/repo",), **fields):
        schedule.record_dispatch_failure(error, at=datetime(2026, 10, 1, 8, 30, tzinfo=UTC), repo_ids=list(repo_ids))
        for name, value in fields.items():
            setattr(schedule, name, value)
        schedule.save()
        return schedule

    @staticmethod
    def _banner(schedule):
        return _html.unescape(render_to_string("schedules/_dispatch_failure_banner.html", {"schedule": schedule}))

    def test_edit_page_shows_the_banner_only_while_failing(self, member_client, schedule):
        url = reverse("schedule_detail", args=[schedule.pk])
        assert 'role="alert"' not in member_client.get(url).content.decode()

        self._fail(schedule)

        assert 'role="alert"' in member_client.get(url).content.decode()

    def test_banner_explains_an_access_denial(self, schedule):
        self._fail(schedule, last_run_at=datetime(2026, 7, 15, 8, 30, tzinfo=UTC))

        banner = self._banner(schedule)

        assert "This schedule can't run. It hasn't started a scheduled run since Jul 15." in banner
        assert "DAIV couldn't confirm that the owner, member@test.com, has write access to owner/repo." in banner
        assert "check that their account is linked" in banner
        assert "DAIV tries again at the next scheduled time." in banner

    def test_banner_for_a_schedule_that_never_ran(self, schedule):
        self._fail(schedule)

        assert "It hasn't started any runs yet." in self._banner(schedule)

    def test_banner_explains_an_unexpected_error(self, schedule):
        self._fail(schedule, error=DispatchError.UNEXPECTED, repo_ids=(), is_enabled=False)

        banner = self._banner(schedule)

        assert "An unexpected error stopped the last run from starting." in banner
        assert "write access" not in banner
        assert "It's paused, so it won't try again until it's enabled." in banner

    @pytest.mark.parametrize(
        ("repo_ids", "body"),
        [
            (
                ("acme/infra",),
                "RT can't reach acme/infra. A service account reaches only the repositories on its list that DAIV can "
                "reach. Add it on RT's page, or remove it from this schedule below.",
            ),
            (
                ("acme/a", "acme/b"),
                "RT can't reach acme/a, acme/b. A service account reaches only the repositories on its list that DAIV "
                "can reach. Add them on RT's page, or remove them from this schedule below.",
            ),
        ],
    )
    def test_banner_sends_a_service_accounts_denial_to_its_page(self, rt_schedule, repo_ids, body):
        self._fail(rt_schedule, repo_ids=repo_ids)

        banner = self._banner(rt_schedule)

        soup = BeautifulSoup(banner, "html.parser")
        assert _text(soup.select_one(".notice__body")) == body
        assert soup.select_one(".notice__body a")["href"] == reverse(
            "service_account_detail", args=[rt_schedule.user_id]
        )
        assert "write access" not in banner

    def test_banner_names_a_service_accounts_unusable_default_model(self, rt_schedule):
        rt_schedule.record_dispatch_failure(
            DispatchError.DEFAULT_MODEL_UNUSABLE, at=datetime(2026, 10, 1, 8, 30, tzinfo=UTC), model="off:model-x"
        )

        soup = BeautifulSoup(self._banner(rt_schedule), "html.parser")

        assert _text(soup.select_one(".notice__body")) == (
            "RT's default model, off:model-x, is no longer available. Pick another on RT's page, or set a model on "
            "this schedule."
        )
        assert soup.select_one(".notice__body a")["href"] == reverse(
            "service_account_detail", args=[rt_schedule.user_id]
        )


@pytest.mark.django_db
class TestScheduleNextRunsView:
    @staticmethod
    def _get(client, **params):
        from bs4 import BeautifulSoup

        response = client.get(reverse("schedule_next_runs"), params)
        assert response.status_code == 200
        return BeautifulSoup(response.content, "html.parser")

    def test_returns_three_runs(self, member_client):
        page = self._get(member_client, frequency="daily", time="09:00")

        assert len(page.select(".next-runs__row")) == 3
        assert page.select_one("[data-countdown]") is not None

    def test_summarises_the_cadence_out_of_band(self, member_client):
        page = self._get(member_client, frequency="weekly", time="09:00", days_of_week=["4", "1"])

        summary = page.select_one("#cadence-summary")
        assert summary["hx-swap-oob"] == "true"
        assert "Every Mon, Thu" in summary.get_text()

    def test_once_shows_one_run(self, member_client):
        page = self._get(member_client, frequency="once", run_at="2099-01-01T09:00")

        assert len(page.select(".next-runs__row")) == 1

    def test_invalid_cron_shows_the_error(self, member_client):
        page = self._get(member_client, frequency="custom", cron_expression="0 9 *")

        assert "Invalid cron expression" in page.select_one(".field-error").get_text()
        assert page.select(".next-runs__row") == []

    def test_weekly_without_days_shows_the_error(self, member_client):
        page = self._get(member_client, frequency="weekly", time="09:00")

        assert page.select_one(".field-error").get_text(strip=True) == "Pick at least one day."

    def test_paused_dims_the_runs(self, member_client):
        page = self._get(member_client, frequency="daily", time="09:00", paused="1")

        assert "next-runs--paused" in page.select_one("#next-runs")["class"]
        assert "Won’t run until you resume it." in page.get_text()

    def test_requires_login(self, client):
        response = client.get(reverse("schedule_next_runs"), {"frequency": "hourly"})

        assert response.status_code == 302


@pytest.mark.django_db
class TestScheduleRunNowNext:
    def _deny(self, client, schedule, next_url):
        from codebase.authorization import RepositoryAccessDenied

        with mock.patch("sessions.admission.assert_can_run", side_effect=RepositoryAccessDenied(["owner/repo"])):
            return client.post(reverse("schedule_run_now", args=[schedule.pk]), {"next": next_url})

    def test_an_error_returns_to_next(self, member_client, schedule):
        detail = reverse("schedule_detail", args=[schedule.pk])

        response = self._deny(member_client, schedule, detail)

        assert response.url == detail

    def test_an_unsafe_next_falls_back_to_the_list(self, member_client, schedule):
        response = self._deny(member_client, schedule, "https://evil.test/")

        assert response.url == reverse("schedule_list")

    def test_a_fired_one_off_returns_to_next(self, member_client, schedule):
        ScheduledJob.objects.filter(pk=schedule.pk).update(frequency=Frequency.ONCE, is_enabled=False, run_count=1)
        detail = reverse("schedule_detail", args=[schedule.pk])

        response = member_client.post(reverse("schedule_run_now", args=[schedule.pk]), {"next": detail})

        assert response.url == detail


@pytest.mark.django_db
@pytest.mark.parametrize("url_name", ["schedule_list", "schedule_detail"])
def test_delete_asks_in_a_dialog_that_posts_to_the_delete_page(member_client, schedule, url_name):
    ScheduledJob.objects.filter(pk=schedule.pk).update(name="Scan & fix")
    delete_url = reverse("schedule_delete", args=[schedule.pk])
    response = member_client.get(reverse(url_name, args=[schedule.pk] if url_name == "schedule_detail" else []))
    page = BeautifulSoup(response.content, "html.parser")

    dialog = page.select_one(f"dialog#delete-schedule-{schedule.pk}")

    assert dialog.find_parent(class_="card__menu-panel") is None
    assert dialog.h2.get_text() == "Delete Scan & fix?"
    assert dialog.select_one("[autofocus]").get_text() == "Cancel"
    form = page.find("form", id=dialog.select_one(".confirm-dialog__button--danger")["form"])
    assert (form["method"], form["action"]) == ("post", delete_url)
    assert page.select_one("a.card__menu-item--danger")["href"] == delete_url


@pytest.mark.django_db
def test_delete_page_links_back_to_the_detail_page(member_client, schedule):
    response = member_client.get(reverse("schedule_delete", args=[schedule.pk]))

    detail = reverse("schedule_detail", args=[schedule.pk])
    assert response.context["breadcrumbs"][1]["url"] == detail
    assert f'href="{detail}"' in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize(("client_fixture", "shown"), [("member_client", False), ("admin_client", True)])
def test_the_tools_sheet_names_a_global_servers_switched_off_tools_to_admins_only(request, client_fixture, shown):
    from django.utils import timezone

    from mcp_connectors.models import MCPServer

    from tests.unit_tests.mcp_connectors.helpers import make_server

    MCPServer.objects.filter(source=MCPServer.Source.BUILTIN).delete()
    make_server(
        "filtered",
        discovered_tools=[{"name": "loaded_tool", "read_only": True}, {"name": "switched_off_tool", "read_only": True}],
        tools_synced_at=timezone.now(),
        tool_filter_mode=MCPServer.FilterMode.ALLOW,
        tool_filter_items=["loaded_tool"],
    )
    body = request.getfixturevalue(client_fixture).get(reverse("schedule_create")).content.decode()
    assert "loaded_tool" in body
    assert ("switched_off_tool" in body) is shown


@pytest.mark.django_db
class TestScheduleModelPicker:
    @staticmethod
    def _picker(client, schedule):
        return client.get(reverse("schedule_detail", args=[schedule.pk])).context["agent_picker"]

    def test_it_holds_the_schedule_s_model_and_the_viewer_s_recent_ones(self, member_client, member_user, schedule):
        create_session(member_user, agent_model="openrouter:z-ai/glm-5.2")
        ScheduledJob.objects.filter(pk=schedule.pk).update(
            agent_model="openrouter:z-ai/glm-5.4", agent_thinking_level="high"
        )

        picker = self._picker(member_client, schedule)

        assert (picker.model, picker.thinking_level) == ("openrouter:z-ai/glm-5.4", "high")
        assert picker.recent_models == ["openrouter:z-ai/glm-5.2"]
        assert picker.account is None

    def test_a_service_account_s_schedule_starts_on_the_account_s_model(
        self, admin_client, service_account, rt_schedule, model_providers
    ):
        User.objects.filter(pk=service_account.pk).update(default_agent_model="openrouter:z-ai/glm-5.4")

        picker = self._picker(admin_client, rt_schedule)

        assert (picker.account.source, picker.account.model) == ("account", "openrouter:z-ai/glm-5.4")

    def test_it_follows_the_repositories_picked_on_the_page(self, member_client, schedule):
        page = BeautifulSoup(member_client.get(reverse("schedule_detail", args=[schedule.pk])).content, "html.parser")

        root = page.select_one("[x-data^=schedulePage]")
        assert root["@daiv:schedule-repos-changed.window"] == "repos = $event.detail.repos"
        assert 'repos: [{"repo_id": "owner/repo", "ref": ""}]' in root["x-data"]
        assert root.select_one("[data-picker]")["x-effect"] == "follow(repos)"
        assert escapejs("daiv:schedule-repos-changed") in root.select_one("[data-testid=workspace-card]").decode()


@pytest.mark.django_db
def test_a_once_date_and_time_is_read_in_the_instance_time_zone(member_client, monkeypatch):
    monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")
    payload = {
        "name": "Once in Berlin",
        "prompt": "p",
        "repos": json.dumps([{"repo_id": "x/y", "ref": ""}]),
        "frequency": "once",
        "cron_expression": "",
        "run_at": "2099-01-10T10:00",
        "intent": "watch-find",
    }

    response = member_client.post(reverse("schedule_create"), data=payload)

    assert response.status_code == 302, response.content.decode()[:400]
    schedule = ScheduledJob.objects.get(name="Once in Berlin")
    assert (schedule.run_at, schedule.time_zone) == (datetime(2099, 1, 10, 9, tzinfo=UTC), "Europe/Berlin")


@pytest.mark.django_db
def test_the_schedule_form_names_the_instance_time_zone(member_client, monkeypatch):
    monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")

    response = member_client.get(reverse("schedule_create"))

    assert response.status_code == 200
    assert "Times are in the instance’s time zone, Europe/Berlin." in response.content.decode()
