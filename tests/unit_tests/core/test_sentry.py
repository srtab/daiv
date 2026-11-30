from contextlib import contextmanager

import pytest
import sentry_sdk
from langchain_core.tools import tool
from pydantic import BaseModel, ValidationError
from sentry_sdk.integrations._wsgi_common import _filter_headers

from core.sentry import before_send, data_collection

EVENT = {"event_id": "abc"}


class _Payload(BaseModel):
    count: int


@tool
def _count(count: int) -> int:
    """Return the count."""
    return count


@tool
def _count_from_bad_payload(count: int) -> int:
    """Build a payload from invalid data inside the tool body."""
    return _Payload.model_validate({"count": "many"}).count


def _hint(exc: BaseException) -> dict:
    return {"exc_info": (type(exc), exc, exc.__traceback__)}


async def test_drops_a_validation_error_on_the_tool_arguments():
    with pytest.raises(ValidationError) as info:
        await _count.ainvoke({"count": "many"})

    assert before_send(EVENT, _hint(info.value)) is None


async def test_keeps_a_validation_error_raised_inside_the_tool_body():
    with pytest.raises(ValidationError) as info:
        await _count_from_bad_payload.ainvoke({"count": 1})

    assert before_send(EVENT, _hint(info.value)) is EVENT


def test_keeps_a_validation_error_raised_outside_a_tool():
    with pytest.raises(ValidationError) as info:
        _Payload.model_validate({"count": "many"})

    assert before_send(EVENT, _hint(info.value)) is EVENT


def test_keeps_events_without_an_exception():
    assert before_send(EVENT, {}) is EVENT


@contextmanager
def _sentry_client(*, send_pii: bool):
    events = []
    client = sentry_sdk.Client(
        dsn="https://key@o0.ingest.sentry.io/0",
        default_integrations=False,
        auto_enabling_integrations=False,
        data_collection=data_collection(send_pii=send_pii),
        before_send=lambda event, hint: events.append(event),
    )
    try:
        with sentry_sdk.isolation_scope() as scope:
            scope.set_client(client)
            yield events
    finally:
        client.close()


def _clone(repository: str, gitlab_token: str) -> None:
    raise RuntimeError(f"cannot clone {repository} with a {len(gitlab_token)}-character token")


@pytest.mark.parametrize("send_pii", [False, True])
def test_filters_secrets_from_stack_frame_locals(send_pii):
    with _sentry_client(send_pii=send_pii) as events:
        try:
            _clone("srtab/daiv", "glpat-secret")
        except RuntimeError:
            sentry_sdk.capture_exception()

    frame_vars = events[0]["exception"]["values"][0]["stacktrace"]["frames"][-1]["vars"]
    assert frame_vars == {"repository": "'srtab/daiv'", "gitlab_token": "'[Filtered]'"}


@pytest.mark.parametrize(("send_pii", "client_ip"), [(False, "[Filtered]"), (True, "203.0.113.7")])
def test_sends_client_ip_headers_only_with_pii(send_pii, client_ip):
    with _sentry_client(send_pii=send_pii):
        headers = _filter_headers({"X-Forwarded-For": "203.0.113.7", "X-Real-IP": "203.0.113.7", "Accept": "*/*"})

    assert headers == {"X-Forwarded-For": client_ip, "X-Real-IP": client_ip, "Accept": "*/*"}
