import uuid
from datetime import timedelta
from itertools import count
from unittest.mock import patch

from django.utils import timezone

import pytest
from sessions.inbox import kinds
from sessions.inbox.drain import Drain
from sessions.models import EventKind, EventState, InboxEvent, Session, SessionOrigin

_clock = count()


@pytest.fixture
def drain():
    with patch.object(Drain, "start_logged", autospec=True) as drain:
        yield drain


def ci_payload(pipeline_id: int = 830724, *, sha: str = "e96f1f77aa", status: str = "failed", jobs=("build",)) -> dict:
    return {
        "pipeline_id": pipeline_id,
        "sha": sha,
        "status": status,
        "web_url": f"https://gitlab.example/pipelines/{pipeline_id}",
        "failed_jobs": list(jobs),
    }


def chat_payload(text: str = "Please also add a test", message_id: str | None = None, **extra) -> dict:
    return {"text": text, "agui_message_id": message_id or f"msg-{uuid.uuid4().hex[:8]}", **extra}


def submodule_merged_payload(*, merged_sha: str = "1a2b3c4d5e6f", recorded_sha: str = "9f8e7d6c5b4a") -> dict:
    return {
        "path": "libs/core",
        "root_repo_id": "group/repo",
        "merge_request_iid": 12,
        "recorded_sha": recorded_sha,
        "merged_sha": merged_sha,
    }


def mention_payload(body: str = "@daiv why is CI red?", note_id: int = 5521) -> dict:
    return {
        "note_id": note_id,
        "discussion_id": "d1",
        "body": body,
        "web_url": f"https://gitlab.example/mr/9#{note_id}",
    }


async def amake_session(**fields) -> Session:
    defaults = {"origin": SessionOrigin.CHAT, "repo_id": "group/repo", "ref": "chore/x"}
    return await Session.objects.acreate(thread_id=str(uuid.uuid4()), **(defaults | fields))


def _event_fields(session: Session, kind: str, fields: dict) -> dict:
    """An event of ``kind`` on ``session``, a moment later than the last one made, with a payload to suit."""
    payloads = {
        EventKind.CI_FAILED: ci_payload,
        EventKind.CI_PASSED: lambda: ci_payload(status="success", jobs=()),
        EventKind.CI_STOPPED: lambda: ci_payload(status="manual", jobs=()),
        EventKind.CHAT_MESSAGE: chat_payload,
        EventKind.MENTION: mention_payload,
        EventKind.COMMENT: mention_payload,
        EventKind.NOTICE: lambda: {"text": "Something happened."},
        EventKind.DELEGATION_FINISHED: lambda: {"batch_id": str(uuid.uuid4()), "summary": "2 jobs finished."},
        EventKind.FOLLOW_UP_JOB: lambda: {"prompt": "Bump the version", "trigger_type": SessionOrigin.API_JOB},
        EventKind.MR_MERGED: lambda: {"target_branch": "main", "by_username": "sfr"},
        EventKind.SUBMODULE_MERGED: submodule_merged_payload,
    }
    payload = fields.pop("payload", None) or payloads[kind]()
    return {
        "session": session,
        "kind": kind,
        "source_key": f"{kind}:{uuid.uuid4().hex}",
        "payload": payload,
        "wake": kind in kinds.WAKING_KINDS,
        "ref": session.ref if kind in kinds.WAKING_KINDS else "",
        "state": EventState.PENDING,
        "created_at": timezone.now() - timedelta(hours=1) + timedelta(seconds=next(_clock)),
        **fields,
    }


async def amake_event(session: Session, kind: str = EventKind.CI_FAILED, **fields) -> InboxEvent:
    return await InboxEvent.objects.acreate(**_event_fields(session, kind, fields))


def make_event(session: Session, kind: str = EventKind.CI_FAILED, **fields) -> InboxEvent:
    """SYNC ONLY."""
    return InboxEvent.objects.create(**_event_fields(session, kind, fields))


def make_leg_session(user, *, ref: str = "daiv/leg-branch", **leg_fields) -> Session:
    """The session of a leg a new coordinator of ``user`` delegated, which finished on its own branch ``ref``.
    SYNC ONLY."""
    from sessions.models import RunStatus

    from tests.unit_tests.sessions.conftest import make_coordinator, make_leg

    leg_fields = {"status": RunStatus.SUCCESSFUL, "ref": "main"} | leg_fields
    return make_leg(make_coordinator(user), uuid.uuid4(), session_ref=ref, **leg_fields).session


def post_leg_follow_up(
    session: Session,
    user,
    *,
    prompt: str = "Make the failing test pass",
    batch_id: uuid.UUID | None = None,
    muted: bool | None = None,
    references: list[dict] | None = None,
):
    """A leg follow-up to the leg ``session``, as ``user``; returns its run. SYNC ONLY."""
    from sessions.inbox.leg_follow_ups import LegFollowUps
    from sessions.legs import Leg

    return LegFollowUps(Leg(session)).post(
        prompt=prompt, batch_id=batch_id or uuid.uuid4(), user=user, muted=muted, references=references or []
    )


def post_merge_request_job(ownership, *, request_key: str = "job:1", **fields):
    """A job on the merge request ``ownership`` names, from an unlinked CI actor unless ``fields`` say otherwise;
    ``fields`` are the ``Caller``'s and the ``Request``'s, a ``sandbox_environment_id`` one the caller named.
    Returns its run. SYNC ONLY."""
    from sessions.inbox.merge_request_jobs import MergeRequestJobs
    from sessions.merge_request_runs.starter import Caller, Request

    person = {"user": None, "username": "pusher", "provider": "gitlab", "uid": "9", "acts_as_user": False}
    person |= {name: fields.pop(name) for name in list(fields) if name in person}
    head_sha = fields.pop("head_sha", "")
    request = Request(
        **{"prompt": "/code-review", "trigger_type": SessionOrigin.API_JOB, "request_key": request_key}
        | fields
        | {"references": tuple(fields.get("references", ())), "environment_named": "sandbox_environment_id" in fields}
    )
    jobs = MergeRequestJobs(ownership.session_id, ownership.repo_id, ownership.merge_request_iid)
    return jobs.post(Caller(**person), request, ref=ownership.source_branch, head_sha=head_sha)
