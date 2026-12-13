from __future__ import annotations

from types import SimpleNamespace

import pytest
from notifications.channels.renderers.base import Row
from notifications.channels.renderers.events import EVENT_ROWS, event_rows
from notifications.choices import EventType

MR_URL = "https://git/group/repo/-/merge_requests/7"
MR_ROW = Row("Merge request", MR_URL, wide=True, whole_lines=True)


def _rows(event_type, **context):
    return event_rows(SimpleNamespace(event_type=event_type, context=context))


class TestRegistryLookup:
    def test_every_event_type_has_rows(self):
        # A missing definition is not a hard failure: each channel degrades to plain text and logs a
        # warning per delivery. Nothing else stops a new event shipping without a card.
        assert [e.value for e in EventType if e not in EVENT_ROWS] == []

    def test_lookup_works_with_bare_string_value(self):
        # Callers receive notification.event_type as a string off the CharField; the registry
        # is keyed by EventType but must resolve via the underlying str (TextChoices is-a str).
        assert event_rows(SimpleNamespace(event_type="job.finished", context={})) is not None

    def test_unknown_event_type_returns_none(self):
        assert event_rows(SimpleNamespace(event_type="does.not.exist", context={})) is None


class TestMergeRequestRows:
    @pytest.mark.parametrize(
        "event_type",
        [
            EventType.JOB_FINISHED,
            EventType.SCHEDULE_FINISHED,
            EventType.INBOX_PAUSED,
            EventType.PIPELINE_WATCH_EXHAUSTED,
        ],
    )
    def test_a_session_events_merge_requests_follow_its_own_rows(self, event_type):
        without = _rows(event_type)
        assert _rows(event_type, merge_request_urls=[MR_URL]) == [*without, MR_ROW]

    @pytest.mark.parametrize("event_type", list(EVENT_ROWS))
    def test_no_merge_request_leaves_the_rows_unchanged(self, event_type):
        assert _rows(event_type, merge_request_urls=[], merge_request_urls_overflow=0) == _rows(event_type)

    def test_a_batch_rollup_lists_none(self):
        assert _rows(EventType.JOB_BATCH_FINISHED, merge_request_urls=[MR_URL]) == _rows(EventType.JOB_BATCH_FINISHED)

    def test_a_ci_watch_keeps_the_watched_merge_requests_number(self):
        rows = _rows(
            EventType.PIPELINE_WATCH_EXHAUSTED,
            repo_id="group/repo",
            merge_request_iid=7,
            attempts=3,
            pipeline_url="https://ci.example.com/p/100",
            merge_request_urls=[MR_URL],
        )
        assert rows == [
            Row("Repository", "group/repo"),
            Row("Merge request", "!7"),
            Row("Attempts", "3"),
            Row("Pipeline", "https://ci.example.com/p/100", wide=True, whole_lines=True),
            MR_ROW,
        ]
