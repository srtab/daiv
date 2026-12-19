from __future__ import annotations

import logging
from functools import partial
from typing import TYPE_CHECKING

from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext as _

from asgiref.sync import async_to_sync
from sessions.models import EventKind, InboxEvent, Run, RunStatus

from core.site_settings import site_settings
from notifications.audience import reader_why, session_audience
from notifications.channels.registry import enabled_channel_types
from notifications.models import Notification
from notifications.policy import notification_source_for_watch
from notifications.run_notifiers import deliver_to_recipients

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sessions.models import MergeRequestOwnership, Session

    from accounts.models import User

logger = logging.getLogger("daiv.notifications")


def _explanation(ownership: MergeRequestOwnership) -> str:
    """What the last finished run a CI failure woke on the merge request said it found, with repository paths relative
    to the repository; ``""`` when none did."""
    from automation.agent.utils import repo_relative_text

    run = (
        Run.objects
        .filter(
            InboxEvent.about_repo(ownership.repo_id, prefix="inbox_events__"),
            status__in=RunStatus.terminal(),
            inbox_events__kind=EventKind.CI_FAILED,
            inbox_events__wake=True,
            inbox_events__merge_request_iid=ownership.merge_request_iid,
        )
        .select_related("task_result")
        .order_by("-created_at")
        .first()
    )
    if run is None:
        return ""
    return repo_relative_text((run.result_summary or run.response_text).strip())


def _render_payload(
    ownership: MergeRequestOwnership,
    failing_jobs: Sequence[str],
    pipeline_url: str,
    explanation: str,
    *,
    account: User | None = None,
) -> tuple[str, str, dict]:
    names = ", ".join(failing_jobs) or _("the pipeline")
    if account is not None:
        subject = Notification.fit_subject(
            _("CI still failing on {account}'s merge request {repo}!{iid}").format_map,
            account=account.name,
            repo=ownership.repo_id,
            iid=ownership.merge_request_iid,
        )
    else:
        subject = _("CI still failing on {repo}!{iid}").format(repo=ownership.repo_id, iid=ownership.merge_request_iid)
    stopped = _("I stopped after {attempts} attempts and CI is still failing: {names}.").format(
        attempts=ownership.attempts, names=names
    )
    body = "\n\n".join(part for part in (stopped, explanation) if part)
    context = {
        "status_tone": "failure",
        "status_label": _("CI still failing"),
        "repo_id": ownership.repo_id,
        "merge_request_iid": ownership.merge_request_iid,
        "attempts": ownership.attempts,
        "failing_jobs": list(failing_jobs),
        # Not link_url: the email channel and the chat renderers all run that through
        # build_absolute_url, which would prefix the site domain onto an already-absolute CI URL.
        "pipeline_url": pipeline_url,
    }
    if explanation:
        context["summary"] = explanation
    return subject, body, context


def emit_watch_exhausted(
    *, ownership: MergeRequestOwnership, session: Session, failing_jobs: Sequence[str], pipeline_url: str, sha: str
) -> None:
    """Tell the merge request's owner that the CI watch gave up on DAIV's latest commit, linking the owning session,
    with what the last run a CI failure woke on it found (SC-007), when one did.

    The caller only reports that the watch gave up; the source key, channels, dedup and payload are decided here so
    this event behaves like every other one. A service account's session tells its audience instead of its owner, and
    never comments. An ownerless merge request, which webhook-origin sessions often leave, gets the outcome as a merge
    request comment instead, without the explanation: the run's final message is on the merge request already
    (:mod:`sessions.inbox.complete`).
    """
    from sessions.pipeline_watch.platform import WatchPlatform

    account, why_for = session.service_account, None
    if account is not None:
        recipients, fallback = session_audience(session)
        why_for = partial(reader_why, account, session.repo_id, fallback=fallback)
    else:
        recipients = [ownership.owner] if ownership.owner is not None else []
    explanation = _explanation(ownership) if recipients else ""
    render = partial(_render_payload, ownership, failing_jobs, pipeline_url, explanation, account=account)
    if account is None and not recipients:
        with translation.override(site_settings.reader_language()):
            _subject, body, _context = render()
            pipeline = _("Pipeline: {url}").format(url=pipeline_url)
        note = f"{body} {pipeline}"
        async_to_sync(WatchPlatform(ownership.repo_id).apost_note)(
            merge_request_iid=ownership.merge_request_iid, body=note
        )
        return

    source_type, source_id, event_type = notification_source_for_watch(session, sha)
    deliver_to_recipients(
        recipients,
        source_type=source_type,
        source_id=source_id,
        event_type=event_type,
        render=render,
        link_url=reverse("session_detail", kwargs={"thread_id": session.thread_id}),
        channels=enabled_channel_types(),
        session=session,
        why_for=why_for,
    )
