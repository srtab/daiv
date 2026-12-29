from __future__ import annotations

import pytest
from plugins.models import Plugin
from plugins.signals import plugin_renamed
from sessions.models import EventKind, EventState, InboxEvent, Session, SessionOrigin

from tests.unit_tests.plugins.helpers import install_for_everyone, plugin_json
from tests.unit_tests.sessions.inbox.conftest import chat_payload, make_event

pytestmark = pytest.mark.django_db

BEFORE = {"plugin_overrides": {"a": "off", "b": "on"}, "mcp_overrides": {"plugin:a:docs": "off", "mine": "on"}}
AFTER = {"plugin_overrides": {"b": "off"}, "mcp_overrides": {"plugin:b:docs": "off", "mine": "on"}}
JOB = {"prompt": "p", "trigger_type": SessionOrigin.MCP_JOB}


def make_session(thread_id: str, **fields) -> Session:
    return Session.objects.create(thread_id=thread_id, origin=SessionOrigin.CHAT, repo_id="group/repo", **fields)


@pytest.fixture
def rename(admin_user):
    plugin = install_for_everyone(admin_user, plugin_json(name="b"))
    return lambda: plugin_renamed.send(sender=Plugin, plugin=plugin, old_name="a")


def test_a_session_keeps_its_switches_and_its_place_in_the_list(rename):
    changed, other = make_session("s1", **BEFORE), make_session("s2", plugin_overrides={"c": "off"})
    active_at = changed.last_active_at

    rename()

    changed.refresh_from_db()
    assert {field: getattr(changed, field) for field in AFTER} == AFTER
    assert changed.last_active_at == active_at
    other.refresh_from_db()
    assert other.plugin_overrides == {"c": "off"}


@pytest.mark.parametrize("field", BEFORE)
def test_a_session_with_switches_of_one_kind_keeps_them(rename, field):
    session = make_session("s1", **{field: BEFORE[field]})
    rename()
    session.refresh_from_db()
    assert {name: getattr(session, name) for name in AFTER} == dict.fromkeys(AFTER, {}) | {field: AFTER[field]}


@pytest.mark.parametrize("state", [EventState.PENDING, EventState.TAKEN])
def test_what_waits_in_a_session_without_switches_keeps_its_own(rename, state):
    session = make_session("s1")
    message = make_event(session, EventKind.CHAT_MESSAGE, state=state, payload=chat_payload(message_id="m", **BEFORE))
    job = make_event(
        session,
        EventKind.MERGE_REQUEST_JOB,
        state=state,
        payload=JOB | {"mcp_switches": {"plugin:a:docs": False, "plugin:b:docs": True}},
    )

    rename()

    message.refresh_from_db()
    job.refresh_from_db()
    assert message.payload == chat_payload(message_id="m", **AFTER)
    assert job.payload == JOB | {"mcp_switches": {"plugin:b:docs": False}}


def test_a_handled_message_stays_as_it_was(rename):
    payload = chat_payload(**BEFORE)
    make_event(make_session("s1"), EventKind.CHAT_MESSAGE, state=EventState.HANDLED, payload=payload)
    rename()
    assert InboxEvent.objects.get().payload == payload
