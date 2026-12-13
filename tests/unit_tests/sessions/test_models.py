import uuid

from django.db import IntegrityError, transaction

import pytest
from allauth.socialaccount.models import SocialAccount
from gitlab.exceptions import GitlabCreateError
from sessions.executor.result import parse_agent_result
from sessions.inbox.kinds import INBOX_TRIGGERS
from sessions.models import (
    PublishErrorKind,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
    SessionRepository,
    SessionSubmodule,
    agent_result_field_updates,
    publish_field_updates,
)

from automation.agent.events import publish_result_payload
from automation.agent.publish_errors import publish_error_kind
from automation.agent.workspace.git_manager import GitPushStaleError
from automation.agent.workspace.session import SandboxAcquisition
from codebase.base import MergeRequestDiffStats
from core.constants import INTERRUPTED_MESSAGE
from tests.unit_tests.automation.agent.conftest import make_merge_request

pytestmark = pytest.mark.django_db


def _mk_session(**kwargs) -> Session:
    defaults = {"thread_id": str(uuid.uuid4()), "origin": SessionOrigin.API_JOB, "repo_id": "group/repo"}
    defaults.update(kwargs)
    return Session.objects.create(**defaults)


def _mk_run(session: Session, **kwargs) -> Run:
    defaults = {"trigger_type": SessionOrigin.API_JOB, "repo_id": session.repo_id, "status": RunStatus.READY}
    defaults.update(kwargs)
    return Run.objects.create(session=session, **defaults)


def test_run_status_terminal_set():
    assert RunStatus.terminal() == frozenset({RunStatus.SUCCESSFUL, RunStatus.WAITING_INPUT, RunStatus.FAILED})


@pytest.mark.django_db
def test_a_successful_task_result_with_a_question_syncs_to_waiting_input(create_db_task_result):
    question = {"questions": [{"header": "DB", "question": "Which?", "options": [], "multi_select": False}]}
    task_result = create_db_task_result(return_value={"response": "**DB**: Which?", "question": question})
    run = _mk_run(_mk_session(), status=RunStatus.RUNNING, task_result=task_result)

    run.sync_and_save()
    run.refresh_from_db()

    assert run.status == RunStatus.WAITING_INPUT
    assert run.result_summary == "**DB**: Which?"
    assert run.question == question


@pytest.mark.django_db
def test_resyncing_a_waiting_run_changes_nothing(create_db_task_result):
    task_result = create_db_task_result(return_value={"response": "q", "question": {"questions": []}})
    run = _mk_run(_mk_session(), status=RunStatus.RUNNING, task_result=task_result)
    run.sync_and_save()

    assert run.sync_from_task_result() == []


@pytest.mark.django_db
def test_a_successful_task_result_without_a_question_stays_successful(create_db_task_result):
    task_result = create_db_task_result(return_value={"response": "done"})
    run = _mk_run(_mk_session(), status=RunStatus.RUNNING, task_result=task_result)
    run.sync_and_save()

    assert run.status == RunStatus.SUCCESSFUL
    assert run.question is None


def test_session_origin_includes_chat():
    assert SessionOrigin.CHAT == "chat"
    # All Activity trigger values survive with identical strings.
    assert {c[0] for c in SessionOrigin.choices} == {
        "chat",
        "api_job",
        "mcp_job",
        "schedule",
        "ui_job",
        "issue_webhook",
        "mr_webhook",
        "pipeline_webhook",
        "delegated_job",
        "delegation_resume",
        "submodule_merge",
    }


def test_classified_origins_exclude_only_chat():
    """Classification is universal for non-chat runs, CI fix runs included: their envelope is how the owner hears what
    the run found. Pinning the set forces a newly-added SessionOrigin to decide."""
    assert SessionOrigin.classified() == frozenset(SessionOrigin.values) - {SessionOrigin.CHAT}


def test_retryable_origins_exclude_webhooks_and_the_runs_reporting_to_a_coordinator():
    """Pinning the set forces a newly-added SessionOrigin to decide whether a chat turn can retry it."""
    assert SessionOrigin.retryable() == frozenset(SessionOrigin.values) - {
        SessionOrigin.ISSUE_WEBHOOK,
        SessionOrigin.MR_WEBHOOK,
        SessionOrigin.PIPELINE_WEBHOOK,
        SessionOrigin.DELEGATED_JOB,
        SessionOrigin.DELEGATION_RESUME,
        SessionOrigin.SUBMODULE_MERGE,
    }


@pytest.mark.parametrize(("acts_as_user", "acting"), [(True, 7), (False, None)])
def test_a_run_acts_as_its_user_only_when_it_says_so(acts_as_user, acting):
    assert Run(user_id=7, acts_as_user=acts_as_user).acting_user_id == acting


def test_one_active_api_run_per_session_constraint():
    session = _mk_session()
    _mk_run(session, status=RunStatus.READY, trigger_type=SessionOrigin.API_JOB)
    with pytest.raises(IntegrityError):
        _mk_run(session, status=RunStatus.RUNNING, trigger_type=SessionOrigin.API_JOB)


def test_two_active_merge_request_jobs_share_its_session():
    session = _mk_session()
    _mk_run(session, status=RunStatus.READY, trigger_type=SessionOrigin.API_JOB, merge_request_iid=7, runs_alone=True)
    _mk_run(session, status=RunStatus.READY, trigger_type=SessionOrigin.API_JOB, merge_request_iid=7, runs_alone=True)

    assert session.runs.count() == 2


def test_a_job_run_that_recorded_a_merge_request_still_holds_the_active_place():
    session = _mk_session()
    _mk_run(session, status=RunStatus.RUNNING, trigger_type=SessionOrigin.API_JOB, merge_request_iid=7)

    with pytest.raises(IntegrityError):
        _mk_run(session, status=RunStatus.READY, trigger_type=SessionOrigin.API_JOB)


def test_webhook_runs_exempt_from_active_constraint():
    session = _mk_session(origin=SessionOrigin.ISSUE_WEBHOOK)
    _mk_run(session, status=RunStatus.READY, trigger_type=SessionOrigin.ISSUE_WEBHOOK)
    # Second active webhook run on the same session is allowed (FIFO handled by QUEUED).
    _mk_run(session, status=RunStatus.RUNNING, trigger_type=SessionOrigin.ISSUE_WEBHOOK)


def test_queued_runs_outside_the_inbox_stack_freely():
    session = _mk_session()
    _mk_run(session, status=RunStatus.READY)
    _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.UI_JOB)
    _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.UI_JOB)


def test_active_run_id_nonempty_constraint():
    with pytest.raises(IntegrityError):
        _mk_session(active_run_id="")


def test_by_owner_admin_sees_all(admin_user, django_user_model):
    other = django_user_model.objects.create_user(username="other", email="o@x.io", password="x")  # noqa: S106
    mine = _mk_session(user=admin_user)
    theirs = _mk_session(user=other)
    orphan = _mk_session(user=None, external_username="ext")
    # Admin sees all sessions, including ones it does not own. Subset (not equality)
    # keeps the assertion correct even if other tests committed rows into the shared
    # in-memory DB (async writes can escape the transaction rollback).
    visible = set(Session.objects.by_owner(admin_user).values_list("pk", flat=True))
    assert {mine.pk, theirs.pk, orphan.pk} <= visible


def test_by_owner_matches_session_user(django_user_model):
    user = django_user_model.objects.create_user(username="u1", email="u1@x.io", password="x")  # noqa: S106
    other = django_user_model.objects.create_user(username="u2", email="u2@x.io", password="x")  # noqa: S106
    mine = _mk_session(user=user)
    _mk_session(user=other)
    assert list(Session.objects.by_owner(user)) == [mine]


def test_by_owner_matches_run_actor(django_user_model):
    """A session owned by nobody is visible to the user linked to the account that started one of its runs, not to a
    user who only shares that account's username."""
    user = django_user_model.objects.create_user(username="linked", email="l@x.io", password="x")  # noqa: S106
    namesake = django_user_model.objects.create_user(username="gituser", email="g@x.io", password="x")  # noqa: S106
    SocialAccount.objects.create(user=user, provider="gitlab", uid="77")
    session = _mk_session(user=None, origin=SessionOrigin.ISSUE_WEBHOOK)
    _mk_run(
        session,
        trigger_type=SessionOrigin.ISSUE_WEBHOOK,
        external_username="gituser",
        external_provider="gitlab",
        external_uid="77",
    )
    assert list(Session.objects.by_owner(user)) == [session]
    assert list(Session.objects.by_owner(namesake)) == []


def test_with_latest_status_annotation():
    session = _mk_session()
    _mk_run(session, status=RunStatus.SUCCESSFUL)
    _mk_run(session, status=RunStatus.RUNNING)
    annotated = Session.objects.with_latest_status().get(pk=session.pk)
    assert annotated.latest_run_status == RunStatus.RUNNING


def test_run_duration():
    from datetime import timedelta

    from django.utils import timezone

    session = _mk_session()
    now = timezone.now()
    run = _mk_run(session, started_at=now, finished_at=now + timedelta(seconds=90))
    assert run.duration == 90.0


@pytest.mark.parametrize(
    ("response", "summary", "chars", "expected"),
    [
        ("a" * 2500, "a" * 2000, 4000, ("a" * 2500, False)),
        ("a" * 4500, "a" * 2000, 4000, ("a" * 4000, True)),
        ("a" * 2500, "a" * 2000, 1000, ("a" * 1000, True)),
        (None, "a" * 2000, 4000, ("a" * 2000, True)),
        (None, " Bumped.\n", 4000, ("Bumped.", False)),
    ],
    ids=["whole", "cut", "summary-cut", "pruned-task-result", "short-summary"],
)
def test_response_text_within_says_whether_it_was_cut(response, summary, chars, expected):
    from django_tasks_db.models import DBTaskResult

    task_result = DBTaskResult(return_value={"response": response}) if response else None
    run = Run(task_result=task_result, result_summary=summary)

    assert run.response_text_within(chars) == expected


# --- Enum / constraint drift guards ----------------------------------------


def test_active_constraint_literals_match_enums():
    """The partial unique constraint hardcodes literals (Django serializes them into
    migrations). Guard against the enum drifting away from those literals, which would
    silently break the one-active-run-per-session guarantee."""
    constraint = next(c for c in Run._meta.constraints if c.name == "run_one_active_per_session")
    conditions = dict(constraint.condition.children)
    assert set(conditions["status__in"]) == {RunStatus.READY, RunStatus.RUNNING}
    assert set(conditions["trigger_type__in"]) == SessionOrigin.one_active()
    assert conditions["runs_alone"] is False


@pytest.mark.parametrize("name", ["run_one_next_run_per_user", "run_one_next_run_per_account"])
def test_next_run_constraint_literals_match_the_inbox_triggers(name):
    constraint = next(c for c in Run._meta.constraints if c.name == name)
    conditions = dict(constraint.condition.children)
    assert conditions["status"] == RunStatus.QUEUED
    assert set(conditions["trigger_type__in"]) == INBOX_TRIGGERS
    assert conditions["runs_alone"] is False


class TestOneNextRunPerBranch:
    @pytest.mark.parametrize("linked", [True, False], ids=["user", "account"])
    @pytest.mark.parametrize("second_alone", [True, False], ids=["two-jobs", "job-and-next-run"])
    def test_a_run_that_runs_alone_never_takes_a_next_runs_place(self, django_user_model, linked, second_alone):
        session = _mk_session()
        person = (
            {"user": django_user_model.objects.create_user(username="ci", email="ci@x.io")}
            if linked
            else {"external_provider": "gitlab", "external_uid": "77"}
        )
        fields = {"status": RunStatus.QUEUED, "trigger_type": SessionOrigin.API_JOB, "ref": "feat/x", **person}
        _mk_run(session, runs_alone=True, **fields)
        _mk_run(session, runs_alone=second_alone, **fields)

        assert session.runs.count() == 2

    @pytest.mark.parametrize("linked", [True, False], ids=["user", "account"])
    def test_two_ordinary_next_runs_for_one_person_are_rejected(self, django_user_model, linked):
        session = _mk_session()
        person = (
            {"user": django_user_model.objects.create_user(username="ci", email="ci@x.io")}
            if linked
            else {"external_provider": "gitlab", "external_uid": "77"}
        )
        fields = {"status": RunStatus.QUEUED, "trigger_type": SessionOrigin.API_JOB, "ref": "feat/x", **person}
        _mk_run(session, **fields)

        with pytest.raises(IntegrityError):
            _mk_run(session, **fields)

    def test_a_second_next_run_on_one_branch_is_rejected(self):
        session = _mk_session()
        _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, ref="feat/x")

        with pytest.raises(IntegrityError):
            _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.CHAT, ref="feat/x")

    def test_each_requester_gets_their_own(self, django_user_model):
        session = _mk_session()
        user = django_user_model.objects.create_user(username="nr", email="nr@x.io", password="x")  # noqa: S106
        _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.CHAT, ref="feat/x")
        _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.CHAT, ref="feat/x", user=user)
        _mk_run(
            session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.MR_WEBHOOK, ref="feat/x",
            external_provider="gitlab", external_uid="77",
        )  # fmt: skip

        with pytest.raises(IntegrityError):
            _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.CHAT, ref="feat/x", user=user)

    def test_each_branch_gets_its_own(self):
        session = _mk_session()
        _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.CHAT, ref="feat/x")
        _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.CHAT, ref="feat/y")

        assert Run.objects.filter(session=session).count() == 2

    def test_queued_delegated_legs_are_not_next_runs(self):
        session = _mk_session()
        for _ in range(2):
            _mk_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.DELEGATED_JOB, ref="main")

        assert Run.objects.filter(session=session).count() == 2


def test_sandbox_acquisition_column_fits_every_member():
    """The column has no ``choices``, and the measurement write swallows a ``DataError``, so an overlong member
    would silently drop every run's measurements."""
    limit = Run._meta.get_field("sandbox_acquisition").max_length
    assert max(len(member.value) for member in SandboxAcquisition) <= limit


def test_session_origin_check_constraint_rejects_unknown_value():
    with pytest.raises(IntegrityError):
        _mk_session(origin="bogus_origin")


def test_run_status_check_constraint_rejects_unknown_value():
    session = _mk_session()
    with pytest.raises(IntegrityError):
        _mk_run(session, status="BOGUS")


def test_run_trigger_type_check_constraint_rejects_unknown_value():
    session = _mk_session()
    with pytest.raises(IntegrityError):
        _mk_run(session, trigger_type="bogus_trigger")


def test_run_agent_thinking_level_check_constraint():
    """Blank ("" = no override) and valid levels pass; an unknown level is rejected."""
    from core.models import ThinkingLevelChoices

    session = _mk_session()
    _mk_run(session, agent_thinking_level="")  # no override
    _mk_run(session, status=RunStatus.QUEUED, agent_thinking_level=ThinkingLevelChoices.HIGH)
    with pytest.raises(IntegrityError):
        _mk_run(session, status=RunStatus.QUEUED, agent_thinking_level="ludicrous")


def test_session_agent_thinking_level_check_constraint_rejects_unknown_value():
    with pytest.raises(IntegrityError):
        _mk_session(agent_thinking_level="ludicrous")


def test_run_status_superset_of_task_result_status():
    """``Run.sync_from_task_result`` assigns ``DBTaskResult.status`` straight into
    ``Run.status``, so every django-tasks status must be a valid ``RunStatus`` member —
    otherwise a synced row would violate the ``run_status_valid`` CHECK constraint. This
    guards a django-tasks upgrade that introduces a new status value."""
    from django.tasks import TaskResultStatus

    assert set(TaskResultStatus.values) <= set(RunStatus.values)


# --- RunManager.visible_to ownership (run-level authorization boundary) -----


def test_run_visible_to_admin_sees_all(admin_user, django_user_model):
    other = django_user_model.objects.create_user(username="ro", email="ro@x.io", password="x")  # noqa: S106
    session = _mk_session(user=other)
    mine = _mk_run(session, user=admin_user, status=RunStatus.QUEUED)
    theirs = _mk_run(session, user=other, status=RunStatus.SUCCESSFUL)
    visible = set(Run.objects.visible_to(admin_user).values_list("pk", flat=True))
    assert {mine.pk, theirs.pk} <= visible


def test_run_visible_to_matches_user_and_linked_account_but_not_namesake_or_stranger(django_user_model):
    user = django_user_model.objects.create_user(username="ru1", email="ru1@x.io", password="x")  # noqa: S106
    other = django_user_model.objects.create_user(username="ru2", email="ru2@x.io", password="x")  # noqa: S106
    # Webhook session: runs are exempt from the one-active-per-session constraint, so
    # several active runs can coexist for this authorization test.
    session = _mk_session(user=None, origin=SessionOrigin.ISSUE_WEBHOOK)
    own = _mk_run(session, user=user, trigger_type=SessionOrigin.ISSUE_WEBHOOK)
    SocialAccount.objects.create(user=user, provider="gitlab", uid="77")
    ext = _mk_run(
        session, user=None, external_provider="gitlab", external_uid="77", trigger_type=SessionOrigin.ISSUE_WEBHOOK
    )
    namesake = _mk_run(session, user=None, external_username="ru1", trigger_type=SessionOrigin.ISSUE_WEBHOOK)
    stranger = _mk_run(session, user=other, trigger_type=SessionOrigin.ISSUE_WEBHOOK)
    visible = set(Run.objects.visible_to(user).values_list("pk", flat=True))
    assert own.pk in visible
    assert ext.pk in visible
    assert namesake.pk not in visible
    assert stranger.pk not in visible


def test_run_visible_to_matches_subscribed_schedule(django_user_model):
    from schedules.models import Frequency, ScheduledJob

    owner = django_user_model.objects.create_user(username="rowner", email="rowner@x.io", password="x")  # noqa: S106
    sub = django_user_model.objects.create_user(username="rsub", email="rsub@x.io", password="x")  # noqa: S106
    sched = ScheduledJob.objects.create(
        user=owner, name="s", prompt="p", repos=[{"repo_id": "x/y", "ref": ""}], frequency=Frequency.DAILY, time="12:00"
    )
    sched.subscribers.add(sub)
    session = _mk_session(user=owner, origin=SessionOrigin.SCHEDULE, scheduled_job=sched)
    run = _mk_run(session, user=owner, trigger_type=SessionOrigin.SCHEDULE, status=RunStatus.SUCCESSFUL)
    # A subscriber to the session's schedule can see its runs.
    assert run.pk in set(Run.objects.visible_to(sub).values_list("pk", flat=True))


@pytest.mark.django_db
class TestEffectiveMuted:
    def _run(self, *, muted=None, schedule=None):
        origin = SessionOrigin.SCHEDULE if schedule else SessionOrigin.API_JOB
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=origin, repo_id="x/y", scheduled_job=schedule
        )
        return Run.objects.create(
            session=session, trigger_type=origin, repo_id="x/y", status=RunStatus.SUCCESSFUL, muted=muted
        )

    def test_run_override_wins(self, member_user):
        from schedules.models import Frequency, ScheduledJob

        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="n",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.DAILY,
            time="12:00",
            muted=True,
        )
        assert self._run(muted=False, schedule=schedule).effective_muted is False
        assert self._run(muted=True, schedule=schedule).effective_muted is True

    def test_inherits_schedule_when_no_override(self, member_user):
        from schedules.models import Frequency, ScheduledJob

        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="n",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.DAILY,
            time="12:00",
            muted=True,
        )
        assert self._run(muted=None, schedule=schedule).effective_muted is True

    def test_non_scheduled_defaults_false(self):
        assert self._run(muted=None, schedule=None).effective_muted is False
        assert self._run(muted=True, schedule=None).effective_muted is True


def test_run_message_id_defaults_blank_and_persists(session_fixture):
    run = Run.objects.create(
        session=session_fixture,
        trigger_type=SessionOrigin.CHAT,
        repo_id=session_fixture.repo_id,
        status=RunStatus.SUCCESSFUL,
    )
    assert run.message_id == ""

    run.message_id = "h-42"
    run.save(update_fields=["message_id"])
    run.refresh_from_db()
    assert run.message_id == "h-42"


@pytest.mark.django_db
def test_session_mcp_overrides_defaults_to_empty_dict():
    s = Session.objects.create(thread_id="t-mcp", origin=SessionOrigin.UI_JOB, repo_id="g/r")
    assert s.mcp_overrides == {}


def test_run_defaults_to_classify_eligible():
    """New runs are classify-eligible by default so the reclassify backstop stays a catch-all."""
    run = _mk_run(_mk_session(), status=RunStatus.SUCCESSFUL)
    assert run.classify_eligible is True


def _mk_artifact(run: Run, **kwargs):
    from sessions.models import RunArtifact

    defaults = {"title": "Report", "filename": "report.md", "content_type": "text/markdown", "size": 3}
    defaults.update(kwargs)
    return RunArtifact(run=run, **defaults)


def test_artifact_upload_to_is_unique_per_row_and_keeps_extension():
    from sessions.models import artifact_upload_to

    run = _mk_run(_mk_session())
    artifact = _mk_artifact(run)
    assert artifact_upload_to(artifact, "/workspace/tmp/Report.MD") == f"artifacts/{run.pk}/{artifact.pk}.md"
    assert artifact_upload_to(artifact, "noext") == f"artifacts/{run.pk}/{artifact.pk}"
    assert artifact_upload_to(artifact, "report.md", revision="r1") == f"artifacts/{run.pk}/{artifact.pk}-r1.md"


def test_artifact_kind_follows_content_type():
    from sessions.artifacts import ArtifactKind

    run = _mk_run(_mk_session())
    assert _mk_artifact(run, content_type="text/html").kind == ArtifactKind.HTML
    assert _mk_artifact(run, content_type="application/pdf").kind == ArtifactKind.OTHER


def test_artifact_urls_are_scoped_to_the_session():
    run = _mk_run(_mk_session())
    artifact = _mk_artifact(run)
    artifact.save()
    base = f"/dashboard/sessions/{run.session_id}/artifacts/{artifact.pk}/"
    assert artifact.get_absolute_url() == base
    assert artifact.get_raw_url() == f"{base}raw/"
    assert artifact.get_download_url() == f"{base}raw/?download=1"
    assert str(artifact) == f"report.md (text/markdown) for run {run.pk}"


def test_artifact_visible_to_follows_session_visibility(admin_user, member_user, other_user):
    from sessions.models import RunArtifact

    mine = _mk_artifact(_mk_run(_mk_session(user=member_user), user=member_user))
    mine.save()
    on_my_session_by_other = _mk_artifact(_mk_run(_mk_session(user=member_user), user=other_user))
    on_my_session_by_other.save()
    theirs = _mk_artifact(_mk_run(_mk_session(user=other_user), user=other_user))
    theirs.save()

    assert set(RunArtifact.objects.visible_to(member_user)) == {mine, on_my_session_by_other}
    assert set(RunArtifact.objects.visible_to(admin_user)) == {mine, on_my_session_by_other, theirs}


@pytest.mark.parametrize(("code_changes", "expected"), [(True, {"code_changes": True}), (False, {})])
def test_agent_result_field_updates_maps_code_changes_only_when_set(code_changes, expected):
    """False is left out so a later empty result never clears a flag an earlier sync recorded."""
    assert agent_result_field_updates(parse_agent_result({"code_changes": code_changes})) == expected


def test_session_repository_unique_per_session():
    session = _mk_session()
    SessionRepository.objects.create(session=session, position=1, repo_id="g/mod")

    with pytest.raises(IntegrityError), transaction.atomic():
        SessionRepository.objects.create(session=session, position=2, repo_id="g/mod")
    with pytest.raises(IntegrityError), transaction.atomic():
        SessionRepository.objects.create(session=session, position=1, repo_id="g/lib")

    SessionRepository.objects.create(session=_mk_session(), position=1, repo_id="g/mod")


def _submodule(session: Session, repo_id: str = "g/core", **fields) -> SessionSubmodule:
    defaults = {"root_repo_id": session.repo_id, "parent_repo_id": session.repo_id, "path": "libs/core"}
    return SessionSubmodule.objects.create(session=session, repo_id=repo_id, **(defaults | fields))


def test_session_submodule_unique_per_session_and_gone_with_it():
    session = _mk_session()
    _submodule(session)

    with pytest.raises(IntegrityError), transaction.atomic():
        _submodule(session, path="vendor/core")

    _submodule(_mk_session())
    session.delete()
    assert list(SessionSubmodule.objects.values_list("repo_id", flat=True)) == ["g/core"]


def test_a_submodule_merge_is_daivs_own_classified_run():
    assert SessionOrigin.SUBMODULE_MERGE in SessionOrigin.daiv_authored()
    assert SessionOrigin.SUBMODULE_MERGE in SessionOrigin.classified()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("extra", "submodule", "holds"), [(False, False, False), (True, False, True), (False, True, True)]
)
async def test_a_session_holds_other_repositories_with_an_extra_one_or_a_submodule(extra, submodule, holds):
    session = await Session.objects.acreate(thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="g/app")
    if extra:
        await SessionRepository.objects.acreate(session=session, position=1, repo_id="g/mod")
    if submodule:
        await SessionSubmodule.objects.acreate(
            session=session, root_repo_id="g/app", parent_repo_id="g/app", path="libs/core", repo_id="g/core"
        )

    assert await session.aholds_other_repositories() is holds


def test_merge_request_links_prefers_list_and_falls_back_to_legacy_url():
    run = _mk_run(
        _mk_session(),
        merge_request_web_url="https://git/g/repo/-/merge_requests/1",
        merge_requests=[
            {"repo_id": "group/repo", "merge_request_id": 1, "web_url": "https://git/g/repo/-/merge_requests/1"},
            {"repo_id": "g/mod", "merge_request_id": 7, "web_url": "https://git/g/mod/-/merge_requests/7"},
        ],
    )
    assert run.merge_request_links() == [
        {"repo_id": "group/repo", "url": "https://git/g/repo/-/merge_requests/1"},
        {"repo_id": "g/mod", "url": "https://git/g/mod/-/merge_requests/7"},
    ]

    run.merge_requests = []
    assert run.merge_request_links() == [{"repo_id": "group/repo", "url": "https://git/g/repo/-/merge_requests/1"}]

    run.merge_request_web_url = ""
    assert run.merge_request_links() == []


def test_primary_merge_request_url_prefers_the_main_repositorys():
    sibling = {"repo_id": "g/mod", "merge_request_id": 7, "web_url": "https://git/g/mod/-/merge_requests/7"}
    run = _mk_run(
        _mk_session(), merge_request_web_url="https://git/g/repo/-/merge_requests/1", merge_requests=[sibling]
    )
    assert run.primary_merge_request_url() == "https://git/g/repo/-/merge_requests/1"

    run.merge_request_web_url = ""
    assert run.primary_merge_request_url() == "https://git/g/mod/-/merge_requests/7"

    run.merge_requests = []
    assert run.primary_merge_request_url() is None


def test_session_merge_request_links_lists_each_url_once_newest_run_first():
    from datetime import timedelta

    from django.utils import timezone

    main = {"repo_id": "group/repo", "merge_request_id": 1, "web_url": "https://git/g/repo/-/merge_requests/1"}
    mod = {"repo_id": "g/mod", "merge_request_id": 7, "web_url": "https://git/g/mod/-/merge_requests/7"}
    session = _mk_session()
    now = timezone.now()
    for minutes_ago, fields in [
        (1, {"merge_requests": [main, mod]}),
        (2, {}),
        (3, {"merge_request_web_url": "https://git/g/repo/-/merge_requests/9"}),
        (4, {"merge_requests": [main]}),
    ]:
        _mk_run(session, status=RunStatus.SUCCESSFUL, created_at=now - timedelta(minutes=minutes_ago), **fields)
    _mk_run(_mk_session(), status=RunStatus.SUCCESSFUL, merge_requests=[mod | {"web_url": "https://git/other/1"}])

    assert session.merge_request_links() == [
        {"repo_id": "group/repo", "url": "https://git/g/repo/-/merge_requests/1"},
        {"repo_id": "g/mod", "url": "https://git/g/mod/-/merge_requests/7"},
        {"repo_id": "group/repo", "url": "https://git/g/repo/-/merge_requests/9"},
    ]


def test_session_merge_request_links_is_empty_when_no_run_recorded_one():
    session = _mk_session()
    _mk_run(session)

    assert session.merge_request_links() == []


def test_field_updates_include_merge_requests_and_errors():
    result = parse_agent_result({
        "response": "r",
        "merge_requests": [
            {"repo_id": "g/mod", "merge_request_id": 7, "web_url": "https://git/g/mod/-/merge_requests/7"}
        ],
        "publish_errors": [{"repo_id": "g/lib", "error": "boom"}],
    })

    updates = agent_result_field_updates(result)

    assert updates["merge_requests"] == [
        {"repo_id": "g/mod", "merge_request_id": 7, "web_url": "https://git/g/mod/-/merge_requests/7"}
    ]
    assert updates["publish_errors"] == [{"repo_id": "g/lib", "error": "boom"}]


def test_field_updates_leave_out_empty_lists():
    assert agent_result_field_updates(parse_agent_result({"response": "r"})) == {}


def test_publish_fields_carry_the_publish_result():
    payload = publish_result_payload(
        status="opened",
        merge_request=make_merge_request(merge_request_id=7, web_url="https://git.example/mr/7"),
        diff_stats=MergeRequestDiffStats(lines_added=12, lines_removed=3, files_changed=2),
    )
    assert publish_field_updates(payload) == {
        "publish_status": "opened",
        "merge_request_iid": 7,
        "merge_request_web_url": "https://git.example/mr/7",
        "merge_request_title": "Test MR",
        "lines_added": 12,
        "lines_removed": 3,
        "files_changed": 2,
    }


def test_publish_fields_carry_the_merge_request_title():
    assert publish_field_updates({"status": "opened", "merge_request_title": "T"})["merge_request_title"] == "T"


def test_publish_fields_leave_out_a_zero_figure_and_a_missing_error():
    payload = publish_result_payload(status="not_published", error_kind="conflicts", diff_stats=MergeRequestDiffStats())
    assert publish_field_updates(payload) == {"publish_status": "not_published", "publish_error": "conflicts"}


def test_every_kind_a_publish_reports_has_a_label():
    raised = {publish_error_kind(exc) for exc in (GitPushStaleError("x"), GitlabCreateError("x"), RuntimeError("x"))}

    assert raised | {"conflicts", "mr_pending"} <= set(PublishErrorKind.values)


def test_by_owner_does_not_match_a_run_the_inbox_ran_for_someone_else_in_a_private_session(django_user_model):
    """A mention on a merge request a person's chat session owns runs in that session as its author; the author does
    not own the session for it."""
    owner = django_user_model.objects.create_user(username="owner", email="o@x.io", password="x")  # noqa: S106
    mentioner = django_user_model.objects.create_user(username="mentioner", email="m@x.io", password="x")  # noqa: S106
    session = _mk_session(user=owner, origin=SessionOrigin.CHAT)
    _mk_run(session, trigger_type=SessionOrigin.MR_WEBHOOK, user=mentioner)
    assert list(Session.objects.by_owner(owner)) == [session]
    assert list(Session.objects.by_owner(mentioner)) == []


@pytest.mark.parametrize(
    ("status", "task_result_id", "error_message", "interrupted"),
    [
        pytest.param(RunStatus.FAILED, uuid.uuid4(), INTERRUPTED_MESSAGE, True, id="task-backed"),
        pytest.param(RunStatus.FAILED, None, INTERRUPTED_MESSAGE, False, id="inline-chat"),
        pytest.param(RunStatus.FAILED, uuid.uuid4(), "boom", False, id="other-failure"),
        pytest.param(RunStatus.SUCCESSFUL, uuid.uuid4(), INTERRUPTED_MESSAGE, False, id="not-failed"),
    ],
)
def test_only_a_task_backed_run_its_worker_shutdown_stopped_is_interrupted(
    status, task_result_id, error_message, interrupted
):
    run = Run(status=status, task_result_id=task_result_id, error_message=error_message)

    assert run.is_interrupted is interrupted


@pytest.mark.django_db
def test_provider_failure_message_ignores_an_unknown_kind():
    run = Run(failure_kind="from_the_future", failure_provider="openrouter")
    assert run.provider_failure_message() is None
    run.failure_kind = "out_of_credits"
    assert "OpenRouter" in run.provider_failure_message()
