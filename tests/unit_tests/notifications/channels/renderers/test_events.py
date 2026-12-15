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
    @pytest.mark.parametrize("event_type", list(EVENT_ROWS))
    def test_merge_requests_follow_the_events_own_rows(self, event_type):
        assert _rows(event_type, merge_request_urls=[MR_URL]) == [*_rows(event_type), MR_ROW]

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

    def test_a_refused_service_account_names_itself_and_its_default_model(self):
        rows = _rows(EventType.SERVICE_ACCOUNT_MODEL_REFUSED, account="RT", model="off:model-x")

        assert rows == [Row("Account", "RT"), Row("Default model", "off:model-x", wide=True)]

    @pytest.mark.parametrize(
        ("event_type", "label"),
        [(EventType.SERVICE_ACCOUNT_KEY_EXPIRING, "Expires"), (EventType.SERVICE_ACCOUNT_KEY_EXPIRED, "Expired")],
    )
    def test_a_key_alert_names_the_account_the_key_and_its_date(self, event_type, label):
        rows = _rows(event_type, account="RT", key="RT production", date="Mar 10, 2027")

        assert rows == [Row("Account", "RT"), Row("API key", "RT production"), Row(label, "Mar 10, 2027")]


class TestWhyRow:
    @pytest.mark.parametrize("event_type", list(EVENT_ROWS))
    def test_why_the_reader_got_it_closes_the_rows(self, event_type):
        why = "No subscriber of group/repo can read it, so every admin got this. Add a subscriber on RT's page."

        rows = _rows(event_type, merge_request_urls=[MR_URL], why=why)

        assert rows == [*_rows(event_type), MR_ROW, Row("Why", why, wide=True)]
