import uuid
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.utils import timezone

import pytest
from django_tasks_db.models import DBTaskResult, get_date_max
from sessions.inbox.drain import Drain
from sessions.pipeline_watch.service import PipelineWatch

from codebase.clients import RepoClient
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryAccess, RepositoryAccessSyncState
from codebase.repo_config import RepositoryConfig
from tests.unit_tests.sessions.conftest import make_pipeline

if TYPE_CHECKING:
    from codebase.base import RepoAccessLevel


@pytest.fixture
def synced_access(db):
    """A repository access sync that ran just now, so authorization trusts its rows and enqueues no backstop sync."""
    now = timezone.now()
    return RepositoryAccessSyncState.objects.create(
        pk=RepositoryAccessSyncState.SINGLETON_PK,
        last_started_at=now,
        last_success_at=now,
        status=RepositoryAccessSyncState.Status.OK,
    )


def grant(uid: int, repo_id: str, level: RepoAccessLevel) -> None:
    """Record ``level`` for the platform account ``uid`` on ``repo_id``, as the access sync would."""
    RepositoryAccess.objects.create(
        provider=codebase_settings.CLIENT.value,
        uid=str(uid),
        username=f"user{uid}",
        repo_id=repo_id,
        access_level=level,
        synced_at=timezone.now(),
    )


@pytest.fixture
def platform_calls():
    """The GitLab/GitHub calls a webhook payload makes once it is processed."""
    with (
        patch.object(RepositoryConfig, "get_config") as get_config,
        patch.object(RepoClient, "create_instance") as create_instance,
    ):
        yield get_config, create_instance


async def make_db_task_result() -> uuid.UUID:
    task_id = uuid.uuid4()
    await DBTaskResult.objects.acreate(
        id=task_id,
        status="READY",
        task_path="webhooks.tasks.address_issue_task",
        args_kwargs={"args": [], "kwargs": {}},
        queue_name="default",
        backend_name="default",
        run_after=get_date_max(),
        return_value={},
    )
    return task_id


class FailedHeadPipeline:
    """A platform whose merge request head pipeline failed on commit ``abc123``."""

    async def aensure_client(self):
        return None

    async def aread_pipeline(self, *, pipeline_id):
        return make_pipeline("failed", pipeline_id=pipeline_id)

    async def ais_head_pipeline(self, *, merge_request_iid, report):
        return True


@pytest.fixture
def evaluate_inline(monkeypatch):
    """Run the evaluation a CI webhook enqueues at once, against :class:`FailedHeadPipeline` and the repository's real
    watch policy, so a test sees the event it posts."""

    class InlineTask:
        async def aenqueue(self, *, repo_id, ref, pipeline_id):
            await PipelineWatch(repo_id, platform=FailedHeadPipeline()).aevaluate(ref=ref, pipeline_id=pipeline_id)

    monkeypatch.setattr("sessions.tasks.evaluate_pipeline_watch_task", InlineTask())
    with patch.object(Drain, "start_logged"):
        yield
