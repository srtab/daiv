import base64
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest
from pydantic import SecretStr


@pytest.fixture
def fake_settings():
    """Patch core.sandbox.client.settings and site_settings to avoid DB access."""
    with (
        patch("core.sandbox.client.settings") as core_settings_patch,
        patch("core.sandbox.client.site_settings") as site_settings_patch,
    ):
        url_mock = MagicMock()
        url_mock.unicode_string.return_value = "http://sandbox.test/"
        core_settings_patch.SANDBOX_URL = url_mock
        site_settings_patch.sandbox_api_key = SecretStr("fake-key")
        site_settings_patch.sandbox_timeout = 10
        yield


@pytest.fixture
def mock_post(monkeypatch):
    """Capture every httpx.AsyncClient.post call; default reply is 200 OK with no body.

    Set ``status`` and ``json_body`` to customise the next reply.
    """
    state: dict = {"status": 200, "json_body": None, "client_ids": []}

    async def fake_post(self, url, **kwargs):
        state["url"] = url
        state["kwargs"] = kwargs
        state["client_ids"].append(id(self))
        return httpx.Response(state["status"], json=state["json_body"], request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return state


@pytest.fixture
def mock_put(monkeypatch):
    """Capture httpx.AsyncClient.put; default reply is 204 No Content. Set ``status`` to customise."""
    state: dict = {"status": 204}

    async def fake_put(self, url, **kwargs):
        state["url"] = url
        state["kwargs"] = kwargs
        return httpx.Response(state["status"], request=httpx.Request("PUT", url))

    monkeypatch.setattr(httpx.AsyncClient, "put", fake_put)
    return state


async def test_seed_session_posts_repo_archive(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient

    async with DAIVSandboxClient() as client:
        await client.seed_session("sid-123", repo_archive=b"tar-bytes")

    assert mock_post["url"] == "session/sid-123/seed/"
    field_name, (filename, content, content_type) = next(iter(mock_post["kwargs"]["files"].items()))
    assert field_name == "repo_archive"
    assert content == b"tar-bytes"
    assert content_type == "application/octet-stream"


async def test_seed_session_posts_both_archives(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient

    async with DAIVSandboxClient() as client:
        await client.seed_session("sid", repo_archive=b"r", skills_archive=b"s")

    files = mock_post["kwargs"]["files"]
    assert set(files.keys()) == {"repo_archive", "skills_archive"}
    assert files["repo_archive"][1] == b"r"
    assert files["skills_archive"][1] == b"s"


async def test_seed_session_skills_only(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient

    async with DAIVSandboxClient() as client:
        await client.seed_session("sid", skills_archive=b"s")

    assert set(mock_post["kwargs"]["files"].keys()) == {"skills_archive"}


async def test_seed_session_treats_409_as_already_seeded(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient

    mock_post["status"] = 409
    mock_post["json_body"] = {"detail": "Session already seeded"}
    async with DAIVSandboxClient() as client:
        await client.seed_session("sid-123", repo_archive=b"tar")


async def test_seed_sends_repos_archive(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient

    mock_post["json_body"] = {"seeded": ["repo", "repos"]}
    async with DAIVSandboxClient() as client:
        result = await client.seed_session("sid", repo_archive=b"r", repos_archive=b"x")

    assert result is None
    files = mock_post["kwargs"]["files"]
    assert set(files) == {"repo_archive", "repos_archive"}
    assert files["repos_archive"][1] == b"x"


async def test_seed_raises_when_sandbox_ignored_repos_archive(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient, SandboxCapabilityError

    mock_post["status"] = 204
    async with DAIVSandboxClient() as client:
        with pytest.raises(SandboxCapabilityError):
            await client.seed_session("sid", repo_archive=b"r", repos_archive=b"x")


async def test_seed_raises_when_repos_missing_from_seeded(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient, SandboxCapabilityError

    mock_post["json_body"] = {"seeded": ["repo"]}
    async with DAIVSandboxClient() as client:
        with pytest.raises(SandboxCapabilityError):
            await client.seed_session("sid", repo_archive=b"r", repos_archive=b"x")


async def test_seed_without_repos_archive_accepts_204(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient

    mock_post["status"] = 204
    async with DAIVSandboxClient() as client:
        await client.seed_session("sid", repo_archive=b"r")


async def test_seed_409_is_still_a_noop_with_repos_archive(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient

    mock_post["status"] = 409
    mock_post["json_body"] = {"detail": "Session already seeded"}
    async with DAIVSandboxClient() as client:
        await client.seed_session("sid", repo_archive=b"r", repos_archive=b"x")


async def test_connection_pool_reused_across_calls_in_one_block(fake_settings, mock_post):
    """One ``async with`` block must reuse a single httpx.AsyncClient across N calls."""
    from core.sandbox.client import DAIVSandboxClient

    async with DAIVSandboxClient() as client:
        await client.seed_session("sid", repo_archive=b"a")
        await client.seed_session("sid", repo_archive=b"b")
        await client.seed_session("sid", repo_archive=b"c")

    assert len(mock_post["client_ids"]) == 3
    assert len(set(mock_post["client_ids"])) == 1, "expected the same httpx.AsyncClient to handle all three calls"


async def test_open_bounds_connection_pool(fake_settings, monkeypatch):
    """open() must cap the pool below httpx's default (100) so one long run can't exhaust fds."""
    from core.sandbox.client import SANDBOX_CONNECTION_LIMITS, DAIVSandboxClient

    captured: dict = {}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def aclose(self):
            pass

    monkeypatch.setattr("core.sandbox.client.httpx.AsyncClient", FakeAsyncClient)

    client = DAIVSandboxClient()
    await client.open()
    await client.close()

    assert captured["limits"] is SANDBOX_CONNECTION_LIMITS
    assert SANDBOX_CONNECTION_LIMITS.max_connections is not None
    assert SANDBOX_CONNECTION_LIMITS.max_connections < 100


async def test_double_open_raises(fake_settings):
    """Re-entering an already-open client would leak the previous httpx.AsyncClient."""
    from core.sandbox.client import DAIVSandboxClient

    client = DAIVSandboxClient()
    await client.open()
    try:
        with pytest.raises(RuntimeError, match="already open"):
            await client.open()
    finally:
        await client.close()


async def test_call_before_open_raises(fake_settings):
    """Calling a method on a never-opened client raises (it is a programmer error to skip ``open()``)."""
    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import RunCommandsRequest

    client = DAIVSandboxClient()
    with pytest.raises(RuntimeError, match="not open"):
        await client.run_commands("sid", RunCommandsRequest(commands=["echo"], fail_fast=True))


async def test_run_commands_with_a_timeout_waits_for_every_command_to_time_out(fake_settings, mock_post):
    """The HTTP call outlasts the commands, so the sandbox, not the client, ends a long command."""
    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import RunCommandsRequest

    mock_post["json_body"] = {"results": []}
    async with DAIVSandboxClient() as client:
        await client.run_commands("sid", RunCommandsRequest(commands=["a", "b"], timeout=300))

    assert mock_post["kwargs"]["timeout"] == 660


async def test_run_commands_without_a_timeout_uses_the_client_timeout(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import RunCommandsRequest

    mock_post["json_body"] = {"results": []}
    async with DAIVSandboxClient() as client:
        await client.run_commands("sid", RunCommandsRequest(commands=["a"]))

    assert mock_post["kwargs"]["timeout"] is httpx.USE_CLIENT_DEFAULT


async def test_fs_write_posts_to_fs_write(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import FsWriteRequest

    mock_post["json_body"] = {"ok": True, "error": None}
    async with DAIVSandboxClient() as client:
        resp = await client.fs_write(
            "sid-1", FsWriteRequest(path="/workspace/a.txt", content=base64.b64encode(b"hi"), mode=0o644)
        )
    assert mock_post["url"] == "session/sid-1/fs/write"
    assert resp.ok is True


async def test_fs_read_parses_response(fake_settings, mock_post):
    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import FsReadRequest

    mock_post["json_body"] = {"content": "hello", "encoding": "utf-8", "error": None}
    async with DAIVSandboxClient() as client:
        resp = await client.fs_read("sid-1", FsReadRequest(path="/workspace/a.txt"))
    assert mock_post["url"] == "session/sid-1/fs/read"
    assert resp.content == "hello" and resp.encoding == "utf-8"


async def test_fs_response_parses_structured_error(fake_settings, mock_post):
    """A structured ``error`` deserialises into ``FsError`` with a branchable ``code`` and a
    message, and ``ok`` is derived to False."""
    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import FsErrorCode, FsWriteRequest

    mock_post["json_body"] = {"error": {"code": "already_exists", "message": "target exists"}}
    async with DAIVSandboxClient() as client:
        resp = await client.fs_write(
            "sid-1", FsWriteRequest(path="/workspace/a.txt", content=base64.b64encode(b"hi"), mode=0o644)
        )
    assert resp.error is not None
    assert resp.error.code is FsErrorCode.ALREADY_EXISTS
    assert resp.error.message == "target exists"
    assert resp.ok is False


@pytest.mark.parametrize(
    ("method_name", "make_request", "json_body", "expected_url"),
    [
        ("fs_ls", lambda s: s.FsLsRequest(path="/workspace/d"), {"entries": [], "error": None}, "session/sid/fs/ls"),
        (
            "fs_grep",
            lambda s: s.FsGrepRequest(pattern="x", path="/workspace/d"),
            {"matches": [], "error": None},
            "session/sid/fs/grep",
        ),
        (
            "fs_glob",
            lambda s: s.FsGlobRequest(pattern="*.py", path="/workspace/d"),
            {"matches": [], "error": None},
            "session/sid/fs/glob",
        ),
        (
            "fs_edit",
            lambda s: s.FsEditRequest(path="/workspace/a", old="a", new="b"),
            {"occurrences": 1, "error": None},
            "session/sid/fs/edit",
        ),
    ],
)
async def test_fs_methods_post_to_expected_url(
    fake_settings, mock_post, method_name, make_request, json_body, expected_url
):
    """Pin the endpoint string of every fs_* method so a wrong route (e.g. fs/edit→fs/update)
    is caught — the backend tests use a mock client and wouldn't notice."""
    from core.sandbox import schemas
    from core.sandbox.client import DAIVSandboxClient

    mock_post["json_body"] = json_body
    async with DAIVSandboxClient() as client:
        await getattr(client, method_name)("sid", make_request(schemas))
    assert mock_post["url"] == expected_url


async def test_session_exists_true_on_204():
    from core.sandbox.client import DAIVSandboxClient

    client = DAIVSandboxClient()
    client._client = Mock()
    client._client.get = AsyncMock(return_value=Mock(status_code=204, raise_for_status=Mock()))
    assert await client.session_exists("sid") is True
    client._client.get.assert_awaited_once_with("session/sid/")


async def test_session_exists_false_on_404():
    from core.sandbox.client import DAIVSandboxClient

    client = DAIVSandboxClient()
    client._client = Mock()
    client._client.get = AsyncMock(return_value=Mock(status_code=404))
    assert await client.session_exists("sid") is False


async def test_session_exists_raises_on_non_404_error():
    """A transient sandbox error (e.g. 500) must propagate, not be treated as "session gone" —
    the caller falls back to a cold create only on a real HTTP error, never silently discards a
    live session on a blip."""
    from core.sandbox.client import DAIVSandboxClient

    client = DAIVSandboxClient()
    client._client = Mock()
    err = httpx.HTTPStatusError("boom", request=httpx.Request("GET", "x"), response=httpx.Response(500))
    client._client.get = AsyncMock(return_value=Mock(status_code=500, raise_for_status=Mock(side_effect=err)))
    with pytest.raises(httpx.HTTPStatusError):
        await client.session_exists("sid")


async def test_close_session_default_stops_via_force_false():
    from core.sandbox.client import DAIVSandboxClient

    client = DAIVSandboxClient()
    client._client = Mock()
    client._client.delete = AsyncMock(return_value=Mock(raise_for_status=Mock()))
    await client.close_session("sid")
    client._client.delete.assert_awaited_once_with("session/sid/", params={"force": False})


async def test_close_session_force_removes():
    from core.sandbox.client import DAIVSandboxClient

    client = DAIVSandboxClient()
    client._client = Mock()
    client._client.delete = AsyncMock(return_value=Mock(raise_for_status=Mock()))
    await client.close_session("sid", force=True)
    client._client.delete.assert_awaited_once_with("session/sid/", params={"force": True})


def _status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://sandbox.test/session/sid/fs/grep")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError(str(status_code), request=request, response=response)


def test_transient_sandbox_status_includes_busy_409():
    """409 "Session is busy" is per-session lock contention — the op never ran, so a retry once the
    lock frees is safe. It must be classified transient, alongside the timeout/rate-limit/5xx family."""
    from core.sandbox.client import TRANSIENT_SANDBOX_STATUS

    assert 409 in TRANSIENT_SANDBOX_STATUS
    assert {408, 425, 429, 500, 502, 503, 504} <= TRANSIENT_SANDBOX_STATUS


@pytest.mark.parametrize("status", [408, 409, 425, 429, 500, 502, 503, 504])
def test_is_transient_sandbox_error_true_for_retryable_status(status: int):
    from core.sandbox.client import is_transient_sandbox_error

    assert is_transient_sandbox_error(_status_error(status)) is True


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 501])
def test_is_transient_sandbox_error_false_for_permanent_status(status: int):
    from core.sandbox.client import is_transient_sandbox_error

    assert is_transient_sandbox_error(_status_error(status)) is False


def test_is_transient_sandbox_error_true_for_request_error_with_no_response():
    """A RequestError carries no response (timeout/connection blip), so it is always transient."""
    from core.sandbox.client import is_transient_sandbox_error

    assert is_transient_sandbox_error(httpx.ConnectError("refused")) is True


async def test_start_session_sends_egress_with_plaintext_secret(fake_settings, httpx_mock):
    import json

    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import EgressConfigRequest, StartSessionRequest

    httpx_mock.add_response(json={"session_id": "s1"})
    req = StartSessionRequest(
        base_image="python:3.14",
        egress=EgressConfigRequest.from_stored(
            {"default": "deny", "rules": [{"host": "gitlab.com", "inject": "tok"}]},
            {"tok": {"header": "PRIVATE-TOKEN", "value": "supersecret"}},
        ),
    )
    async with DAIVSandboxClient() as client:
        assert await client.start_session(req) == "s1"
    body = httpx_mock.get_requests()[0].read().decode()
    assert "supersecret" in body  # plaintext reached the wire
    assert "**********" not in body  # not the SecretStr mask
    # The egress block is rebuilt by hand (model_dump masks SecretStr); assert the wire SHAPE, not
    # just substring presence, so a key typo (e.g. "head" for "header") is caught.
    egress = json.loads(body)["egress"]
    assert egress["secrets"]["tok"] == {"header": "PRIVATE-TOKEN", "value": "supersecret"}
    assert egress["policy"]["default"] == "deny"
    assert egress["policy"]["rules"][0] == {
        "host": "gitlab.com",
        "methods": ["*"],
        "inject": "tok",
        "path_prefix": None,
    }


async def test_start_session_sends_policy_only_egress_with_empty_secrets(fake_settings, httpx_mock):
    """An allow-all / no-credential policy serialises with an empty ``secrets`` map (a common shape)."""
    import json

    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import EgressConfigRequest, StartSessionRequest

    httpx_mock.add_response(json={"session_id": "s1"})
    req = StartSessionRequest(
        base_image="python:3.14", egress=EgressConfigRequest.from_stored({"default": "allow", "rules": []}, {})
    )
    async with DAIVSandboxClient() as client:
        assert await client.start_session(req) == "s1"
    egress = json.loads(httpx_mock.get_requests()[0].read().decode())["egress"]
    assert egress["secrets"] == {}
    assert egress["policy"]["default"] == "allow"
    assert egress["policy"]["rules"] == []


@pytest.mark.parametrize("docker", [True, False], ids=["on", "off"])
async def test_start_session_names_docker_only_when_it_is_on(fake_settings, httpx_mock, docker):
    """An older sandbox service, which does not know the field, must still accept the request."""
    import json

    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import StartSessionRequest

    httpx_mock.add_response(json={"session_id": "s1"})
    async with DAIVSandboxClient() as client:
        await client.start_session(StartSessionRequest(base_image="python:3.14", docker=docker))

    body = json.loads(httpx_mock.get_requests()[0].read())
    assert ("docker" in body) is docker


async def test_update_egress_puts_wire_egress(fake_settings, mock_put):
    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import EgressConfigRequest, EgressPolicy, EgressRule

    egress = EgressConfigRequest(
        policy=EgressPolicy(default="deny", rules=[EgressRule(host="github.com", methods=["*"])])
    )
    async with DAIVSandboxClient() as client:
        await client.update_egress("sid", egress)

    assert mock_put["url"] == "session/sid/egress/"
    assert mock_put["kwargs"]["json"] == egress.to_wire()


async def test_update_egress_sends_plaintext_secret(fake_settings, httpx_mock):
    import json

    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import EgressConfigRequest

    # Inspect the raw wire bytes (like test_start_session_sends_egress_with_plaintext_secret) so this
    # guards the actual serialisation, not just to_wire()'s return value.
    httpx_mock.add_response(status_code=204)
    egress = EgressConfigRequest.from_stored(
        {"default": "deny", "rules": [{"host": "gitlab.com", "inject": "tok"}]},
        {"tok": {"header": "PRIVATE-TOKEN", "value": "supersecret"}},
    )
    async with DAIVSandboxClient() as client:
        await client.update_egress("sid", egress)

    body = httpx_mock.get_requests()[0].read().decode()
    assert "supersecret" in body  # plaintext reached the wire
    assert "**********" not in body  # not the SecretStr mask (guards a model_dump regression)
    wire = json.loads(body)
    assert wire["secrets"]["tok"] == {"header": "PRIVATE-TOKEN", "value": "supersecret"}
    assert wire["policy"]["default"] == "deny"


async def test_update_egress_raises_on_error(fake_settings, mock_put):
    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import EgressConfigRequest, EgressPolicy

    mock_put["status"] = 404
    egress = EgressConfigRequest(policy=EgressPolicy(default="allow"))
    async with DAIVSandboxClient() as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.update_egress("sid", egress)


def _response(method: str, status: int, json_body=None) -> httpx.Response:
    return httpx.Response(status, json=json_body, request=httpx.Request(method, "http://sandbox.test/"))


def _open_client(**calls):
    from core.sandbox.client import DAIVSandboxClient

    client = DAIVSandboxClient()
    client._client = Mock()
    for name, response in calls.items():
        setattr(client._client, name, AsyncMock(return_value=response))
    return client


_START_BODY = {
    "started": True,
    "profile": "restored",
    "restored_urls": ["http://localhost:5173/login"],
    "devtools_port": 39222,
    "browser_ws_path": "/devtools/browser/abc",
}


async def test_get_capabilities_reads_the_service_answer():
    client = _open_client(get=_response("GET", 200, {"browser": True}))
    capabilities = await client.get_capabilities()
    assert capabilities.browser is True
    client._client.get.assert_awaited_once_with("-/capabilities/", timeout=5)


async def test_get_capabilities_treats_a_service_without_the_endpoint_as_no_browser():
    client = _open_client(get=_response("GET", 404))
    assert (await client.get_capabilities()).browser is False


async def test_get_capabilities_raises_on_other_errors():
    client = _open_client(get=_response("GET", 500))
    with pytest.raises(httpx.HTTPStatusError):
        await client.get_capabilities()


async def test_get_version_reads_the_service_answer():
    client = _open_client(get=_response("GET", 200, {"version": "v0.6.1"}))
    assert (await client.get_version()).version == "v0.6.1"
    client._client.get.assert_awaited_once_with("-/version/", timeout=5)


async def test_get_version_is_empty_from_a_service_without_the_endpoint():
    client = _open_client(get=_response("GET", 404))
    assert (await client.get_version()).version == ""


async def test_get_version_raises_on_other_errors():
    client = _open_client(get=_response("GET", 500))
    with pytest.raises(httpx.HTTPStatusError):
        await client.get_version()


async def test_get_node_status_reads_the_runtime_and_clock_warning_and_ignores_the_rest():
    body = {"node": "n1", "sessions": 2, "clocksource": "hpet", "runtime": "runc", "clock_warning": "clock is hpet"}
    client = _open_client(get=_response("GET", 200, body))

    status = await client.get_node_status()

    assert (status.runtime, status.clock_warning) == ("runc", "clock is hpet")
    client._client.get.assert_awaited_once_with("-/node/", timeout=5)


async def test_get_node_status_is_empty_from_a_service_without_the_endpoint():
    client = _open_client(get=_response("GET", 404))
    status = await client.get_node_status()
    assert (status.runtime, status.clock_warning) == ("", "")


async def test_get_node_status_raises_on_a_node_that_cannot_answer():
    client = _open_client(get=_response("GET", 503))
    with pytest.raises(httpx.HTTPStatusError):
        await client.get_node_status()


async def test_start_browser_sends_the_request_and_archive_as_multipart():
    from core.sandbox.schemas import BrowserStartRequest

    client = _open_client(post=_response("POST", 200, _START_BODY))
    request = BrowserStartRequest(memory_bytes=256 << 20, cpus=0.5, extension_sha256="b" * 64)

    response = await client.start_browser("sid", request, b"zip-bytes")

    assert response.profile == "restored"
    assert response.restored_urls == ["http://localhost:5173/login"]
    url = client._client.post.await_args.args[0]
    files = client._client.post.await_args.kwargs["files"]
    assert url == "session/sid/browser/"
    assert files["request"][0] is None
    assert BrowserStartRequest.model_validate_json(files["request"][1]) == request
    assert files["extension_archive"][1:] == (b"zip-bytes", "application/zip")


async def test_start_browser_omits_the_archive_when_none_is_given():
    from core.sandbox.schemas import BrowserStartRequest

    client = _open_client(post=_response("POST", 200, _START_BODY))
    await client.start_browser(
        "sid", BrowserStartRequest(memory_bytes=256 << 20, cpus=1, extension_sha256="c" * 64), None
    )
    assert set(client._client.post.await_args.kwargs["files"]) == {"request"}


async def test_start_browser_raises_on_a_non_2xx_answer():
    from core.sandbox.schemas import BrowserStartRequest

    client = _open_client(post=_response("POST", 503, {"detail": "browser not ready"}))
    with pytest.raises(httpx.HTTPStatusError):
        await client.start_browser(
            "sid", BrowserStartRequest(memory_bytes=256 << 20, cpus=1, extension_sha256="c" * 64), None
        )


@pytest.mark.parametrize("force", [False, True])
async def test_stop_browser_passes_force_and_reads_the_answer(force):
    client = _open_client(
        delete=_response("DELETE", 200, {"saved_urls": ["http://localhost:3000/"], "oom_killed": True})
    )

    response = await client.stop_browser("sid", force=force)

    assert response.saved_urls == ["http://localhost:3000/"]
    assert response.oom_killed is True
    client._client.delete.assert_awaited_once_with("session/sid/browser/", params={"force": force})


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("http://sandbox.test/", "ws://sandbox.test/session/sid/browser/cdp"),
        ("http://sandbox:8000", "ws://sandbox:8000/session/sid/browser/cdp"),
        ("https://sandbox.example/api/v1/", "wss://sandbox.example/api/v1/session/sid/browser/cdp"),
    ],
)
def test_browser_cdp_url_follows_the_base_url(fake_settings, base, expected):
    from core.sandbox.client import DAIVSandboxClient

    client = DAIVSandboxClient()
    client.url = base
    assert client.browser_cdp_url("sid") == expected


def test_auth_headers_carry_the_api_key(fake_settings):
    from core.sandbox.client import DAIVSandboxClient

    assert DAIVSandboxClient().auth_headers() == {"X-API-KEY": "fake-key"}
