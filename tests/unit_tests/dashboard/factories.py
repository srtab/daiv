"""Sessions, runs, schedules, spend records and a merge history shaped the way the dashboard reads them."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from itertools import count
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from dashboard.impact import ImpactReport
from sessions.models import Run, RunStatus, Session, SessionOrigin, SpendRecord

from codebase.models import DaivCommit, MergeHistoryState, MergeHistorySync, MergeRequestAuthorship, PlatformAccount
from schedules.models import DispatchError, Frequency, ScheduledJob
from tests.unit_tests.codebase.history import START, account, merge_request

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)


def make_schedule(user, **fields) -> ScheduledJob:
    defaults = {
        "name": "Nightly audit",
        "prompt": "p",
        "repos": [{"repo_id": "daiv/test", "ref": ""}],
        "frequency": Frequency.DAILY,
        "time": "09:00",
    }
    return ScheduledJob.objects.create(user=user, **(defaults | fields))


def make_session(
    user,
    *,
    minutes_ago=0,
    title="A session",
    scheduled_job=None,
    origin=SessionOrigin.CHAT,
    repo_id="daiv/test",
    parent=None,
) -> Session:
    moment = timezone.now() - timedelta(minutes=minutes_ago)
    return Session.objects.create(
        thread_id=str(uuid.uuid4()),
        origin=origin,
        repo_id=repo_id,
        user=user,
        title=title,
        scheduled_job=scheduled_job,
        parent=parent,
        created_at=moment,
        last_active_at=moment,
    )


def make_job(start, status=None, *, user=None, **fields) -> Session:
    """A session ``start`` delegated, with one run when ``status`` is given."""
    job = make_session(user or start.user, parent=start, origin=SessionOrigin.DELEGATED_JOB, **fields)
    if status:
        make_run(job, status)
    return job


def make_run(session, status, *, minutes_ago=0, created_at=None, trigger_type=None, batch_id=None, **fields) -> Run:
    run = Run.objects.create(
        session=session,
        status=status,
        trigger_type=trigger_type or session.origin,
        repo_id=session.repo_id,
        user=session.user,
        batch_id=batch_id,
        **fields,
    )
    Run.objects.filter(pk=run.pk).update(created_at=created_at or timezone.now() - timedelta(minutes=minutes_ago))
    return run


def make_waiting(user, *, status=RunStatus.WAITING_INPUT, **fields) -> Session:
    """A session of ``user`` with one run in ``status``, which puts it in their Needs you."""
    session = make_session(user, **fields)
    make_run(session, status)
    return session


def make_failing_schedule(user, **fields) -> ScheduledJob:
    return make_schedule(user, failing_since=timezone.now(), dispatch_error=DispatchError.UNEXPECTED, **fields)


def make_firing(schedule, *statuses, minutes_ago=0):
    """One dispatch of ``schedule``: a session per status, each with a schedule run of one shared batch."""
    batch_id = uuid.uuid4()
    sessions = []
    for status in statuses:
        session = make_session(
            schedule.user, minutes_ago=minutes_ago, scheduled_job=schedule, origin=SessionOrigin.SCHEDULE
        )
        make_run(session, status, minutes_ago=minutes_ago, batch_id=batch_id)
        sessions.append(session)
    return batch_id, sessions


def spend_session(user=None, repo_id="acme/api", origin=SessionOrigin.CHAT, title="A session") -> Session:
    return Session.objects.create(thread_id=str(uuid.uuid4()), origin=origin, repo_id=repo_id, user=user, title=title)


def spend_run(session, *, status=RunStatus.SUCCESSFUL, days_ago=0, code_changes=False, trigger=None) -> Run:
    run = Run.objects.create(
        session=session,
        trigger_type=trigger or session.origin,
        repo_id=session.repo_id,
        user=session.user,
        status=status,
        code_changes=code_changes,
    )
    Run.objects.filter(pk=run.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
    return run


def spend_record(
    run=None, *, days_ago=0, occurred_at=None, cost="1", model="claude-sonnet-4-6", provider="anthropic", **fields
):
    if run is not None:
        fields = {
            "run": run,
            "session": run.session,
            "repo_id": run.repo_id,
            "trigger_type": run.trigger_type,
            "user": run.user,
            **fields,
        }
        if not fields.get("task"):
            fields.setdefault("counts_run", not SpendRecord.objects.filter(run=run, task="").exists())
    fields.setdefault("input_tokens", 100)
    fields.setdefault("output_tokens", 10)
    fields.setdefault("total_tokens", fields["input_tokens"] + fields["output_tokens"])
    return SpendRecord.objects.create(
        occurred_at=occurred_at or timezone.now() - timedelta(days=days_ago),
        model=model,
        provider_slug=provider,
        provider_name=provider.title(),
        cost_usd=Decimal(cost),
        **fields,
    )


def open_impact(client, now: datetime = NOW, *, query: str = "", target: str = ""):
    """The **Impact** page as ``client`` sees it at ``now``, or what HTMX gets for the element ``target``."""
    headers = {"HX-Request": "true", "HX-Target": target} if target else {}
    with patch("dashboard.views.ImpactReport", partial(ImpactReport, now)):
        response = client.get(reverse("insights_impact") + query, headers=headers)
    assert response.status_code == 200
    return response


class History:
    """A merge history to count: DAIV started on Wednesday 10 June 2026, and a year of merges comes before it."""

    def __init__(self, provider: str = "gitlab", started: datetime = START) -> None:
        self.provider = provider
        self.started = started
        self._iids = count(1)
        self.state = MergeHistoryState.load()
        self.state.daiv_start, self.state.ever_listed, self.state.reached_at = started, True, NOW
        self.state.save()
        self.bot = self.person("1", "daiv-bot", is_bot_user=True)
        self.ada = self.person("7", "ada")
        self.repo = self.repository("g/a")

    def person(self, uid: str, username: str, **fields) -> PlatformAccount:
        return account(uid, username, provider=self.provider, **fields)

    def repository(self, repo_id: str, *, worked_in: bool = True, **fields) -> MergeHistorySync:
        defaults = {"counted_branches": ["main"], "backfilled_at": NOW, "synced_at": NOW}
        repo = MergeHistorySync.objects.create(provider=self.provider, repo_id=repo_id, **(defaults | fields))
        if worked_in:
            merge_request(repo, next(self._iids), self.bot, state="open", merged_at=None)
        return repo

    def merge(
        self, when: datetime, by: PlatformAccount | None = None, *, times: int = 1, daiv=False, repo=None, **fields
    ):
        author = fields.pop("author", by or self.ada)
        fields.setdefault("merged_at", when)
        rows = [merge_request(repo or self.repo, next(self._iids), author, **fields) for _ in range(times)]
        if daiv:
            for row in rows:
                self.commit(row, f"daiv-{row.pk}", START + timedelta(seconds=row.iid))
        return rows[-1]

    @staticmethod
    def commit(row, sha: str, authored_at: datetime = START) -> None:
        """Give ``row`` a commit of DAIV's."""
        MergeRequestAuthorship.objects.get_or_create(
            merge_request=row, is_daiv=True, name="daiv-bot", defaults={"commits": 1}
        )
        DaivCommit.objects.create(merge_request=row, sha=sha, authored_at=authored_at)

    def spend(self, when: datetime, cost="1", *, repo_id=None, task="", model="priced", unpriced=0, **run):
        """What a run created at ``when`` spent on one model. The run worked on code unless ``run`` says otherwise."""
        session = make_session(None, repo_id=repo_id or self.repo.repo_id)
        spender = make_run(session, RunStatus.FAILED, created_at=when, **({"edited_files": True} | run))
        kind = {"task": task, "trigger_type": ""} if task else {}
        return spend_record(spender, occurred_at=when, cost=cost, model=model, unpriced_tokens=unpriced, **kind)

    def reach_back_to(self, when: datetime) -> None:
        """Have the history begin at ``when``, with a merge that delivery doesn't count."""
        self.merge(when, target_branch="release")
