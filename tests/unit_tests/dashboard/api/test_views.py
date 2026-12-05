"""Tests for the nav SSE stream (``dashboard.api.views.nav_events``).

The frames are asserted by driving ``_nav_frames`` directly with a fake bus stream: the
whole point of the endpoint is what it does *between* changes — recompute, compare, and
stay silent when nothing moved — which a request/response test can't observe. What the
bus itself does (channels, coalescing, junk) is pinned in ``core/test_ui_events.py``;
here it is only ever "something changed" or "nothing did".
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from django.db import Error as DatabaseError
from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from dashboard.api.views import _nav_frames
from notifications.context_processors import query_unread_count
from notifications.models import Notification
from notifications.needs_you import needs_you_count
from sessions.models import Run, RunStatus, Session, SessionOrigin

from accounts.models import User
from core.ui_events import UIEventKind

if TYPE_CHECKING:
    from collections.abc import Sequence


@pytest.fixture(autouse=True)
def _bus_configured(settings):
    """The test settings omit the Redis component, and an unconfigured bus is its own
    (separately asserted) branch — every other test here needs one."""
    settings.DJANGO_REDIS_URL = "redis://localhost:6379/0"


@pytest.fixture(autouse=True)
def _silent_publisher():
    """The run rows these tests create poke the bus on commit, and the stream under test
    reads a ``FakeStream``, so a real publish would only reach whatever Redis is on localhost."""
    with (
        patch("core.ui_events.publisher.runs_changed"),
        patch("core.ui_events.publisher.notifications_changed"),
        patch("core.ui_events.publisher.session_changed"),
    ):
        yield


@pytest.fixture
def stranger(db):
    return User.objects.create_user(username="stranger", email="stranger@example.com", password="pw", role="member")  # noqa: S106


class FakeStream:
    """Stands in for ``UIEventStream``: a scripted sequence of answers to
    ``wait_for_change``, then "nothing changed" forever — exactly the idle stream.

    ``True`` is a run poke; a set of kinds is a burst carrying exactly those."""

    def __init__(self, changes: list[bool | set[UIEventKind]] | None = None, error: Exception | None = None):
        self.changes = list(changes or [])
        self.error = error
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False

    async def wait_for_change(self, timeout):
        if self.error is not None:
            raise self.error
        change = self.changes.pop(0) if self.changes else False
        if isinstance(change, bool):
            return frozenset({UIEventKind.RUNS}) if change else frozenset()
        return frozenset(change)


async def read_frames(
    user, stream: FakeStream, count: int, *, session: str = "", revisions: Sequence[int] = ()
) -> list[str]:
    """Pull ``count`` frames, then abandon the (endless) stream.

    ``revisions`` are the values the session's revision reads return, in order."""
    frames = []
    generator = _nav_frames(user, session)
    with (
        patch("dashboard.api.views.UIEventStream.for_user", return_value=stream),
        patch("dashboard.api.views.aread_session_revision", AsyncMock(side_effect=list(revisions))),
    ):
        try:
            async for frame in generator:
                frames.append(frame)
                if len(frames) >= count:
                    break
        finally:
            await generator.aclose()
    return frames


@sync_to_async
def start_run(user, *, status=RunStatus.RUNNING, repo_id="daiv/api") -> Run:
    session = Session.objects.create(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id=repo_id, user=user
    )
    return Run.objects.create(
        session=session,
        status=status,
        trigger_type=SessionOrigin.UI_JOB,
        repo_id=repo_id,
        user=user,
        started_at=timezone.now() if status == RunStatus.RUNNING else None,
    )


def snapshots(frames: list[str]) -> list[dict]:
    return [json.loads(frame.split("data: ", 1)[1].strip()) for frame in frames if frame.startswith("event: snapshot")]


def session_frames(frames: list[str]) -> list[dict]:
    return [json.loads(frame.split("data: ", 1)[1].strip()) for frame in frames if frame.startswith("event: session")]


@pytest.mark.django_db(transaction=True)
class TestNavFrames:
    async def test_opens_with_a_reconnect_hint_then_a_snapshot(self, member_user):
        """``retry:`` first because the duration cap works by *forcing* a reconnect —
        without it the browser would use its own back-off."""
        frames = await read_frames(member_user, FakeStream(), count=2)
        assert frames[0] == "retry: 3000\n\n"
        assert frames[1].startswith("event: snapshot\n")

    async def test_the_page_seeds_the_store_with_the_keys_the_stream_sends(self, member_client, member_user):
        """The seed and the frames are one shape read by one JS function, so a key renamed
        on this side has to break both or neither — the reason `state:` is not spelled out
        in the store's own field names."""
        await Notification.objects.acreate(
            recipient=member_user, event_type="schedule.finished", subject="n", body="b", link_url="/"
        )
        await start_run(member_user)
        frames = await read_frames(member_user, FakeStream(), count=2)
        rendered = await sync_to_async(lambda: member_client.get("/dashboard/").content.decode())()
        for key in snapshots(frames)[0].keys() - {"latest_running_start", "own_latest_running_start"}:
            assert f"{key}: " in rendered

    async def test_the_snapshot_carries_both_counts_and_the_latest_start(self, member_user):
        await Notification.objects.acreate(
            recipient=member_user, event_type="schedule.finished", subject="n", body="b", link_url="/"
        )
        run = await start_run(member_user)
        await start_run(member_user, status=RunStatus.FAILED)
        frames = await read_frames(member_user, FakeStream(), count=2)
        assert snapshots(frames) == [
            {
                "unread_count": 1,
                "needs_you_count": 1,
                "running_runs": 1,
                "latest_running_start": run.started_at.isoformat(),
                "own_running_runs": 1,
                "own_latest_running_start": run.started_at.isoformat(),
            }
        ]

    async def test_another_run_starting_sends_a_fresh_snapshot_though_the_count_held(self, member_user):
        """A leg finishing into its coordinator's resume leaves the count alone, and the session
        page still has to hear that a run started."""
        leg = await start_run(member_user)
        stream = FakeStream()
        generator = _nav_frames(member_user)
        with patch("dashboard.api.views.UIEventStream.for_user", return_value=stream):
            try:
                await anext(generator)
                first = json.loads((await anext(generator)).split("data: ", 1)[1])

                await Run.objects.filter(pk=leg.pk).aupdate(status=RunStatus.SUCCESSFUL)
                await start_run(member_user, repo_id="daiv/other")
                stream.changes.append(True)
                second = json.loads((await anext(generator)).split("data: ", 1)[1])
            finally:
                await generator.aclose()

        assert first["running_runs"] == second["running_runs"] == 1
        assert second["latest_running_start"] > first["latest_running_start"]

    async def test_only_running_runs_are_counted(self, member_user):
        await start_run(member_user, status=RunStatus.SUCCESSFUL)
        await start_run(member_user, status=RunStatus.QUEUED, repo_id="daiv/other")
        frames = await read_frames(member_user, FakeStream(), count=2)
        assert snapshots(frames)[0]["running_runs"] == 0

    async def test_a_run_the_user_only_sees_is_not_their_own(self, member_user, admin_user):
        await start_run(member_user)
        frames = await read_frames(admin_user, FakeStream(), count=2)
        (snapshot,) = snapshots(frames)
        assert (snapshot["running_runs"], snapshot["own_running_runs"]) == (1, 0)
        assert snapshot["own_latest_running_start"] == ""

    async def test_another_users_notifications_are_not_counted(self, member_user):
        bob = await User.objects.acreate_user(username="bob", email="bob@test.com", password="x123456789")  # noqa: S106
        await Notification.objects.acreate(
            recipient=bob, event_type="schedule.finished", subject="n", body="b", link_url="/"
        )
        frames = await read_frames(member_user, FakeStream(), count=2)
        assert snapshots(frames)[0]["unread_count"] == 0

    async def test_no_session_param_subscribes_as_before(self, member_user):
        stream = FakeStream()
        with (
            patch("dashboard.api.views.UIEventStream.for_user", return_value=stream) as for_user,
            patch("dashboard.api.views.aread_session_revision", AsyncMock()) as read_revision,
        ):
            generator = _nav_frames(member_user)
            try:
                frames = [await anext(generator) for _ in range(3)]
            finally:
                await generator.aclose()
        assert [frame.split("\n", 1)[0] for frame in frames] == ["retry: 3000", "event: snapshot", ": keep-alive"]
        for_user.assert_called_once_with(member_user.pk, session=None)
        read_revision.assert_not_awaited()

    async def test_a_session_page_gets_its_revision_on_connect(self, member_user):
        session = await start_run(member_user)
        frames = await read_frames(member_user, FakeStream(), count=3, session=session.session_id, revisions=[4])
        assert frames[0] == "retry: 3000\n\n"
        assert frames[1].startswith("event: snapshot\n")
        assert frames[2] == 'event: session\ndata: {"revision": 4}\n\n'

    async def test_the_session_is_subscribed_to_for_a_visible_session(self, member_user):
        session = await start_run(member_user)
        with patch("dashboard.api.views.UIEventStream.for_user", return_value=FakeStream()) as for_user:
            generator = _nav_frames(member_user, session.session_id)
            try:
                await anext(generator)
                await anext(generator)
            finally:
                await generator.aclose()
        for_user.assert_called_once_with(member_user.pk, session=session.session_id)

    async def test_a_session_poke_sends_the_new_revision_without_a_recount(self, member_user):
        session = await start_run(member_user)
        frames = await read_frames(
            member_user, FakeStream([{UIEventKind.SESSION}]), count=4, session=session.session_id, revisions=[4, 5]
        )
        assert session_frames(frames) == [{"revision": 4}, {"revision": 5}]
        assert len(snapshots(frames)) == 1
        assert frames[3].startswith("event: session\n")

    async def test_a_sidebar_poke_sends_a_sidebar_frame_without_a_recount(self, member_user):
        frames = await read_frames(member_user, FakeStream([{UIEventKind.SIDEBAR}]), count=3)

        assert frames[2].startswith("event: sidebar\n")
        assert len(snapshots(frames)) == 1

    async def test_a_mixed_burst_sends_both(self, member_user):
        session = await start_run(member_user, status=RunStatus.SUCCESSFUL)
        stream = FakeStream()
        generator = _nav_frames(member_user, session.session_id)
        with (
            patch("dashboard.api.views.UIEventStream.for_user", return_value=stream),
            patch("dashboard.api.views.aread_session_revision", AsyncMock(side_effect=[4, 5])),
        ):
            try:
                frames = [await anext(generator) for _ in range(3)]
                await start_run(member_user, repo_id="daiv/other")
                stream.changes.append({UIEventKind.RUNS, UIEventKind.SESSION})
                frames += [await anext(generator) for _ in range(2)]
            finally:
                await generator.aclose()
        assert snapshots(frames)[-1]["running_runs"] == 1
        assert session_frames(frames) == [{"revision": 4}, {"revision": 5}]

    async def test_an_invisible_session_is_ignored_and_the_badges_still_work(self, member_user, stranger):
        theirs = await start_run(stranger, repo_id="daiv/private")
        stream = FakeStream()
        with (
            patch("dashboard.api.views.UIEventStream.for_user", return_value=stream) as for_user,
            patch("dashboard.api.views.aread_session_revision", AsyncMock()) as read_revision,
        ):
            generator = _nav_frames(member_user, theirs.session_id)
            try:
                frames = [await anext(generator) for _ in range(3)]
            finally:
                await generator.aclose()
        assert [frame.split("\n", 1)[0] for frame in frames] == ["retry: 3000", "event: snapshot", ": keep-alive"]
        for_user.assert_called_once_with(member_user.pk, session=None)
        read_revision.assert_not_awaited()

    async def test_an_unknown_session_is_ignored(self, member_user):
        with patch("dashboard.api.views.UIEventStream.for_user", return_value=FakeStream()) as for_user:
            generator = _nav_frames(member_user, "no-such-thread")
            try:
                frames = [await anext(generator) for _ in range(3)]
            finally:
                await generator.aclose()
        assert session_frames(frames) == []
        assert frames[2] == ": keep-alive\n\n"
        for_user.assert_called_once_with(member_user.pk, session=None)

    async def test_a_failed_visibility_check_ignores_the_session_and_keeps_the_badges(self, member_user, caplog):
        session = await start_run(member_user)
        with (
            patch("dashboard.api.views.Session.objects.visible_to", side_effect=DatabaseError("connection lost")),
            patch("dashboard.api.views.UIEventStream.for_user", return_value=FakeStream()) as for_user,
        ):
            generator = _nav_frames(member_user, session.session_id)
            try:
                frames = [await anext(generator) for _ in range(2)]
            finally:
                await generator.aclose()
        assert frames[1].startswith("event: snapshot\n")
        for_user.assert_called_once_with(member_user.pk, session=None)
        assert "visibility check failed" in caplog.text

    async def test_an_idle_stream_sends_keep_alives_not_snapshots(self, member_user):
        frames = await read_frames(member_user, FakeStream(), count=4)
        assert frames[2:] == [": keep-alive\n\n", ": keep-alive\n\n"]

    async def test_a_change_that_moved_no_count_sends_no_second_snapshot(self, member_user):
        """The publishers are a deliberate over-approximation (any Run save touching
        status pokes every reader), so suppression here is what keeps the client quiet."""
        frames = await read_frames(member_user, FakeStream([True]), count=3)
        assert len(snapshots(frames)) == 1
        assert frames[2] == ": keep-alive\n\n"

    async def test_a_change_to_a_count_sends_a_fresh_snapshot(self, member_user):
        stream = FakeStream()
        generator = _nav_frames(member_user)
        with patch("dashboard.api.views.UIEventStream.for_user", return_value=stream):
            try:
                assert await anext(generator) == "retry: 3000\n\n"
                first = await anext(generator)
                assert json.loads(first.split("data: ", 1)[1])["running_runs"] == 0

                await start_run(member_user)
                stream.changes.append(True)
                second = await anext(generator)
                assert json.loads(second.split("data: ", 1)[1])["running_runs"] == 1
            finally:
                await generator.aclose()

    @pytest.mark.parametrize(("burst", "recounts"), [(True, 1), ({UIEventKind.NOTIFICATIONS}, 2)])
    async def test_only_a_poke_on_the_users_channel_recounts_unread_and_needs_you(self, member_user, burst, recounts):
        """Every run on the instance pokes the broadcast channel, and none of them can move these two counts."""
        with (
            patch("dashboard.api.views.query_unread_count", wraps=query_unread_count) as unread,
            patch("dashboard.api.views.needs_you_count", wraps=needs_you_count) as needs_you,
        ):
            await read_frames(member_user, FakeStream([burst]), count=3)
        assert (unread.call_count, needs_you.call_count) == (recounts, recounts)

    async def test_a_failure_mid_stream_backs_off_instead_of_giving_up(self, member_user):
        """A dropped bus connection is transient, and the reconnect a silent close forces
        is the resync. An ``event: end`` would freeze the badges until the next page load,
        so only the longer retry is sent."""
        frames = await read_frames(member_user, FakeStream(error=ConnectionError("redis went away")), count=3)
        assert frames[2] == "retry: 30000\n\n"
        assert not any(frame.startswith("event: end") for frame in frames)

    async def test_a_dropped_bus_is_logged_without_a_traceback(self, member_user, caplog):
        """The client reconnects every 30s, so an outage would mint one Sentry error event per tab per retry."""
        await read_frames(member_user, FakeStream(error=ConnectionError("redis went away")), count=3)
        assert "lost the bus" in caplog.text
        assert "Traceback" not in caplog.text

    async def test_an_unexpected_failure_still_gets_a_traceback(self, member_user, caplog):
        """The quiet path is for the bus being down, not for a bug in how we drive it."""
        await read_frames(member_user, FakeStream(error=AttributeError("bad attribute")), count=3)
        assert "event stream failed" in caplog.text
        assert "Traceback" in caplog.text

    async def test_no_bus_configured_is_told_to_the_client_and_not_retried(self, member_user, settings, caplog):
        """A deployment without Redis is a supported shape, not an outage: one warning,
        no traceback, and a terminal frame because reconnecting cannot fix it."""
        del settings.DJANGO_REDIS_URL
        frames = await read_frames(member_user, FakeStream(), count=2)
        assert frames[1] == 'event: end\ndata: {"reason": "unavailable"}\n\n'
        assert "DJANGO_REDIS_URL is not configured" in caplog.text
        assert "Traceback" not in caplog.text

    async def test_a_recount_that_failed_leaves_the_badges_alone(self, member_user, caplog):
        """The counts degrade to 0 on a page render, but a live badge holding the right
        number must not be blanked by a zero the reader cannot vouch for."""
        with patch("dashboard.api.views.query_unread_count", side_effect=DatabaseError("connection lost")):
            frames = await read_frames(member_user, FakeStream([True]), count=3)
        assert snapshots(frames) == []
        assert frames[1:] == [": keep-alive\n\n", ": keep-alive\n\n"]
        assert "recount failed" in caplog.text

    async def test_a_needs_you_recount_that_failed_leaves_the_badges_alone(self, member_user, caplog):
        with patch("dashboard.api.views.needs_you_count", side_effect=DatabaseError("connection lost")):
            frames = await read_frames(member_user, FakeStream([True]), count=3)
        assert snapshots(frames) == []
        assert "recount failed" in caplog.text


@pytest.mark.django_db
class TestNavEventsEndpoint:
    def test_anonymous_callers_are_rejected(self, client):
        response = client.get("/api/nav/events")
        assert response.status_code == 401

    def test_it_is_served_as_an_event_stream(self, member_client):
        with patch("dashboard.api.views._nav_frames", return_value=iter([])):
            response = member_client.get("/api/nav/events")
        assert response.status_code == 200
        assert response["Content-Type"] == "text/event-stream"
        # Without these nginx buffers the whole response and nothing streams.
        assert response["Cache-Control"] == "no-cache"
        assert response["X-Accel-Buffering"] == "no"
