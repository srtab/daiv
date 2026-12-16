import asyncio
import json
import signal
from types import ModuleType
from unittest.mock import AsyncMock, Mock

import django
from django.core.handlers.asgi import ASGIHandler
from django.db import connections
from django.http import HttpResponse
from django.urls import path

import httpx2
import pytest
from asgiref.sync import ThreadSensitiveContext, async_to_sync, markcoroutinefunction, sync_to_async
from mcp_api.server import mcp

import daiv
from accounts.models import APIKey
from automation.agent.mcp.client import list_tools
from tests.unit_tests.automation.agent.mcp.helpers import client_for

pytestmark = pytest.mark.django_db(transaction=True)

DAIV_TOOLS = {
    "submit_job",
    "get_job_status",
    "list_jobs",
    "list_repositories",
    "list_environments",
    "get_environment",
    "schedule_job",
    "list_scheduled_jobs",
}


def _client(app, token=None):
    return client_for(app, url="http://testserver/mcp", headers={"Authorization": f"Bearer {token}"} if token else None)


def _http(app):
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://testserver")


@pytest.fixture
async def api_key(member_user):
    _, raw_key = await APIKey.objects.create_key(member_user, name="asgi-key")
    return raw_key


@pytest.fixture
def asgi(monkeypatch):
    # Importing daiv.asgi re-runs django.setup(), and the test LOGGING then disables every existing logger.
    monkeypatch.setattr(django, "setup", lambda **kwargs: None)
    from daiv import asgi

    return asgi


@pytest.fixture
async def mcp_app(asgi, monkeypatch):
    monkeypatch.setattr(asgi, "_mcp_application", None)
    app = asgi._get_mcp_application()
    started, stop = asyncio.Event(), asyncio.Event()

    async def hold_lifespan():
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    # anyio needs the lifespan to exit in the task that entered it, but fixture setup and
    # teardown run in different tasks.
    lifespan = asyncio.create_task(hold_lifespan())
    await asyncio.wait([lifespan, asyncio.ensure_future(started.wait())], return_when=asyncio.FIRST_COMPLETED)
    if lifespan.done():
        lifespan.result()
    yield app
    stop.set()
    await lifespan


async def test_mcp_application_runs_stateless(mcp_app):
    assert mcp.session_manager.stateless is True


async def test_unauthenticated_request_is_rejected_with_resource_metadata(mcp_app):
    async with _http(mcp_app) as http:
        response = await http.post("/mcp", json={})

    assert response.status_code == 401
    assert "resource_metadata" in response.headers["www-authenticate"]


async def test_protected_resource_metadata_is_served(mcp_app):
    async with _http(mcp_app) as http:
        response = await http.get("/.well-known/oauth-protected-resource/mcp")

    assert response.status_code == 200
    assert response.json()["resource"].endswith("/mcp")


async def test_api_key_client_lists_the_daiv_tools(mcp_app, api_key):
    tools = await list_tools(_client(mcp_app, api_key))

    assert {tool.name for tool in tools} == DAIV_TOOLS


async def test_api_key_client_can_call_list_jobs(mcp_app, api_key):
    tools = await list_tools(_client(mcp_app, api_key))
    list_jobs = next(tool for tool in tools if tool.name == "list_jobs")

    message = await list_jobs.ainvoke({"id": "1", "name": "list_jobs", "args": {}, "type": "tool_call"})

    assert message.status != "error"
    assert json.loads(message.content[0]["text"]) == {"jobs": [], "next_cursor": None}


async def test_bad_token_is_rejected(mcp_app):
    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        await list_tools(_client(mcp_app, "not-a-key.secret"))

    assert exc_info.value.response.status_code == 401


async def test_server_info_reports_the_daiv_version(mcp_app, api_key):
    client = _client(mcp_app, api_key)

    async with client:
        assert client.server_info.version == daiv.__version__


@pytest.fixture
def exit_signal_handlers():
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.fixture
def live_work(monkeypatch):
    streams, supervisor = Mock(), Mock(shutdown=AsyncMock())
    monkeypatch.setattr("core.sse.open_streams", streams)
    monkeypatch.setattr("chat.api.runner.supervisor", supervisor)
    return streams, supervisor


class _Lifespan:
    """Plays the server's side of the lifespan protocol against ``daiv.asgi.application``, with a stand-in MCP app
    that records the messages it receives."""

    def __init__(self, asgi, monkeypatch):
        self.seen: list[str] = []
        self._messages: asyncio.Queue = asyncio.Queue()
        self._started = asyncio.Event()

        async def mcp_app(scope, receive, send):
            for reply in ("lifespan.startup.complete", "lifespan.shutdown.complete"):
                self.seen.append((await receive())["type"])
                await send({"type": reply})

        monkeypatch.setattr(asgi, "_get_mcp_application", lambda: mcp_app)
        self._app = asgi.application

    async def start(self):
        async def send(message):
            if message["type"] == "lifespan.startup.complete":
                self._started.set()

        self._messages.put_nowait({"type": "lifespan.startup"})
        self._task = asyncio.create_task(self._app({"type": "lifespan"}, self._messages.get, send))
        await self._started.wait()

    async def shut_down(self):
        self._messages.put_nowait({"type": "lifespan.shutdown"})
        await self._task


async def test_an_exit_signal_stops_live_work_then_reaches_the_servers_handler(
    asgi, monkeypatch, exit_signal_handlers, live_work
):
    streams, supervisor = live_work
    server_got: list[int] = []
    signal.signal(signal.SIGTERM, lambda signum, frame: server_got.append(signum))
    lifespan = _Lifespan(asgi, monkeypatch)
    await lifespan.start()

    signal.raise_signal(signal.SIGTERM)
    await asyncio.sleep(0)

    assert server_got == [signal.SIGTERM]
    streams.close_all.assert_called_once_with()
    supervisor.interrupt_all.assert_called_once_with()
    await lifespan.shut_down()


async def test_lifespan_shutdown_waits_for_interrupted_runs_before_the_mcp_app_shuts_down(
    asgi, monkeypatch, exit_signal_handlers, live_work
):
    streams, supervisor = live_work
    lifespan = _Lifespan(asgi, monkeypatch)
    supervisor.shutdown.side_effect = lambda timeout: lifespan.seen.append("chat runs ended")
    await lifespan.start()

    await lifespan.shut_down()

    assert lifespan.seen == ["lifespan.startup", "chat runs ended", "lifespan.shutdown"]
    streams.close_all.assert_called_once_with()


async def test_a_signal_left_to_its_default_action_is_not_chained(asgi, monkeypatch, exit_signal_handlers, live_work):
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    lifespan = _Lifespan(asgi, monkeypatch)
    await lifespan.start()

    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    await lifespan.shut_down()


class _Request:
    """One GET to ``daiv.asgi.application`` that records whether its thread still holds the connection it opened."""

    def __init__(self, asgi, settings, monkeypatch):
        self.holds_connection: bool | None = None
        self.disconnected = asyncio.Event()
        self._app = asgi.application
        self._asgi = asgi
        self._settings = settings
        self._monkeypatch = monkeypatch

    def open_connection(self):
        connection = connections["default"]
        connection.ensure_connection()
        self._monkeypatch.setattr(connection, "close", self._connection_closed)
        self.holds_connection = True

    def _connection_closed(self):
        self.holds_connection = False

    def serve_with(self, view):
        urls = ModuleType("urls")
        urls.urlpatterns = [path("", view)]
        self._settings.ROOT_URLCONF, self._settings.MIDDLEWARE = urls, []
        self._monkeypatch.setattr(self._asgi, "django_application", ASGIHandler())

    async def get(self, url_path="/", send=None):
        body = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            if body:
                return body.pop()
            await self.disconnected.wait()
            return {"type": "http.disconnect"}

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "path": url_path,
            "query_string": b"",
            "headers": [],
        }
        await self._app(scope, receive, send or AsyncMock())


async def test_a_disconnect_during_the_hand_over_to_async_code_still_closes_the_connection(asgi, settings, monkeypatch):
    request = _Request(asgi, settings, monkeypatch)
    loop = asyncio.get_running_loop()

    async def client_disconnects():
        request.disconnected.set()
        for _ in range(50):  # Django drops the view and sends request_finished, all before the view's bridge starts
            await asyncio.sleep(0)

    async def nothing():
        pass

    def entering_the_bridge():
        asyncio.run_coroutine_threadsafe(client_disconnects(), loop).result(timeout=5)
        return nothing()

    def view(http_request):
        async_to_sync(markcoroutinefunction(entering_the_bridge))()
        request.open_connection()
        return HttpResponse()

    request.serve_with(view)
    await request.get()

    assert request.holds_connection is False


@pytest.mark.parametrize("url_path", ["/", "/mcp"])
async def test_a_request_started_in_another_ones_context_closes_its_connection(asgi, settings, monkeypatch, url_path):
    request = _Request(asgi, settings, monkeypatch)
    answering, other_ended = asyncio.Event(), asyncio.Event()

    def view(http_request):
        request.open_connection()
        return HttpResponse()

    async def mcp_app(scope, receive, send):
        await sync_to_async(request.open_connection)()
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def send(message):
        answering.set()
        await other_ended.wait()

    request.serve_with(view)
    monkeypatch.setattr(asgi, "_get_mcp_application", lambda: mcp_app)
    async with ThreadSensitiveContext():
        served = asyncio.create_task(request.get(url_path, send))
        await asyncio.wait_for(answering.wait(), timeout=5)
    other_ended.set()
    await served

    assert request.holds_connection is False
