import base64
import subprocess  # noqa: S404
from unittest.mock import AsyncMock

import httpx
import pytest
from deepagents.backends.protocol import FILE_NOT_FOUND

from automation.agent.workspace.sandbox_backend import DOWNLOAD_TOO_LARGE, _download_command, _download_response
from core.sandbox.schemas import (
    FsEditResponse,
    FsEntry,
    FsError,
    FsErrorCode,
    FsGlobResponse,
    FsGrepMatch,
    FsGrepResponse,
    FsLsResponse,
    FsReadResponse,
    FsWriteResponse,
    RunCommandResult,
    RunCommandsRequest,
    RunCommandsResponse,
)
from tests.unit_tests.conftest import sandbox_backend_on, unacquired_backend


def _err(code: FsErrorCode, message: str = "boom") -> FsError:
    """Build a structured sandbox error the way the wire now delivers it."""
    return FsError(code=code, message=message)


@pytest.fixture
def client():
    return AsyncMock()


@pytest.fixture
def backend(client):
    return sandbox_backend_on(client, "sid")


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("/workspace/repo/x.py", "/workspace/repo/x.py"),  # already sandbox-absolute → unchanged
        ("/workspace", "/workspace"),  # workspace root itself → unchanged
        ("/workspace/", "/workspace/"),  # trailing slash preserved (no longer collapsed to /workspace)
        ("/workspace/skills/s.md", "/workspace/skills/s.md"),  # other workspace root → unchanged
        ("/", "/workspace"),  # deepagents virtual root (path-less glob/grep/ls default) → workspace root
        ("", "/workspace"),  # empty → workspace root
        # Out-of-workspace paths pass straight through UNCHANGED — never re-homed under the repo root
        # (a dropped-prefix repo slip and a literal out-of-workspace path are indistinguishable here,
        # so the sandbox is left to reject them; see ``SandboxFileBackend._abs``).
        ("/daiv/slash_commands", "/daiv/slash_commands"),  # dropped-prefix repo slip
        (
            "/home/daiv-sandbox/.local/lib/python3.14/site-packages/dbt/impl.py",
            "/home/daiv-sandbox/.local/lib/python3.14/site-packages/dbt/impl.py",
        ),
        # The removed ``startswith("/workspace/")`` branch used to gate these; both must pass through
        # now and be rejected by the sandbox (a prefix collision is NOT in-workspace; a ``..`` segment
        # is normalised+rejected sandbox-side, never lexically collapsed here).
        ("/workspacefoo/x", "/workspacefoo/x"),  # prefix collision — not under /workspace
        ("/workspace/repo/../../etc", "/workspace/repo/../../etc"),  # '..' passed through, not collapsed
    ],
)
def test_abs_path_resolution(given, expected):
    """The only normalisation is the path-less default ("" / "/") → the workspace root. Every other
    path — including an out-of-workspace path or a dropped-prefix repo slip — passes through unchanged
    so the sandbox can accept it (when under /workspace) or reject it with ``invalid_path``."""
    be = unacquired_backend()
    assert be._abs(given) == expected
    assert be._rel("/workspace/repo/x.py") == "/workspace/repo/x.py"


async def test_calls_before_bind_raise():
    be = unacquired_backend()
    with pytest.raises(RuntimeError, match="not bound"):
        await be.als("/")


async def test_bound_backend_sends_absolute_paths_unchanged(client):
    be = sandbox_backend_on(client, "sid")
    client.fs_read.return_value = FsReadResponse(content="x", encoding="utf-8")
    await be.aread("/workspace/repo/pkg/mod.py")
    assert client.fs_read.call_args.args[0] == "sid"
    assert client.fs_read.call_args.args[1].path == "/workspace/repo/pkg/mod.py"


async def test_awrite_sends_absolute_path(backend, client):
    client.fs_write.return_value = FsWriteResponse()
    result = await backend.awrite("/workspace/tmp/foo.txt", "hello\n")
    sent = client.fs_write.call_args.args[1]
    assert sent.path == "/workspace/tmp/foo.txt"
    assert sent.content == b"hello\n"
    assert result.error is None and result.path == "/workspace/tmp/foo.txt"


async def test_aread_returns_filedata(backend, client):
    client.fs_read.return_value = FsReadResponse(content="hi", encoding="utf-8")
    result = await backend.aread("/workspace/repo/foo.txt")
    assert result.error is None
    assert result.file_data["content"] == "hi"
    assert result.file_data["encoding"] == "utf-8"


async def test_aread_not_found_maps_to_does_not_exist(backend, client):
    client.fs_read.return_value = FsReadResponse(error=_err(FsErrorCode.NOT_FOUND, "/workspace/repo/x does not exist"))
    result = await backend.aread("/workspace/repo/missing.txt")
    assert result.file_data is None
    assert "does not exist" in result.error


async def test_aread_directory_tells_agent_to_use_ls(backend, client):
    """Reading a directory used to silently return an arbitrary inner file's bytes; the sandbox now
    reports ``is_a_directory`` and DAIV must route the agent to the listing tool."""
    client.fs_read.return_value = FsReadResponse(error=_err(FsErrorCode.IS_A_DIRECTORY, "is a directory"))
    result = await backend.aread("/workspace/repo/pkg")
    assert result.file_data is None
    assert "is a directory" in result.error and "ls" in result.error


async def test_als_returns_paths_unchanged(backend, client):
    client.fs_ls.return_value = FsLsResponse(
        entries=[FsEntry(path="/workspace/sub", is_dir=True), FsEntry(path="/workspace/f.py", is_dir=False)]
    )
    result = await backend.als("/workspace")
    paths = {(e["path"], e["is_dir"]) for e in result.entries}
    assert ("/workspace/sub", True) in paths and ("/workspace/f.py", False) in paths
    assert client.fs_ls.call_args.args[1].path == "/workspace"


async def test_als_empty_directory_is_not_an_error(backend, client):
    """An existing-but-empty directory (no error, empty list) must read as genuinely empty, NOT as
    an error — only ``not_found`` means absent."""
    client.fs_ls.return_value = FsLsResponse(entries=[])
    result = await backend.als("/workspace/repo/empty")
    assert result.error is None
    assert result.entries == []


async def test_als_missing_directory_surfaces_not_found(backend, client):
    """Absence is now distinct from emptiness: a missing path is surfaced as an error so the agent
    learns the path is wrong instead of concluding the directory is empty."""
    client.fs_ls.return_value = FsLsResponse(entries=[], error=_err(FsErrorCode.NOT_FOUND, "does not exist"))
    result = await backend.als("/workspace/repo/typo")
    assert result.entries is None
    assert result.error is not None and "does not exist" in result.error


async def test_agrep_returns_match_paths_unchanged(backend, client):
    client.fs_grep.return_value = FsGrepResponse(matches=[FsGrepMatch(path="/workspace/a.py", line=2, text="x")])
    result = await backend.agrep("x", path="/workspace", glob=None)
    assert result.matches[0]["path"] == "/workspace/a.py"
    assert result.matches[0]["line"] == 2


async def test_agrep_ignore_case_sends_re2_inline_flag(backend, client):
    client.fs_grep.return_value = FsGrepResponse(matches=[])
    await backend.agrep("TODO", path="/workspace", ignore_case=True)
    request = client.fs_grep.call_args.args[1]
    assert request.pattern == "(?i)TODO"
    await backend.agrep("TODO", path="/workspace")
    assert client.fs_grep.call_args.args[1].pattern == "TODO"


async def test_agrep_no_match_is_not_an_error(backend, client):
    """No match (empty list, no error) is a genuine zero-results outcome, not a failure."""
    client.fs_grep.return_value = FsGrepResponse(matches=[])
    result = await backend.agrep("nope", path="/workspace", glob=None)
    assert result.error is None
    assert result.matches == []


async def test_agrep_no_match_with_regex_looking_pattern_does_not_hint_here(backend, client):
    """The literal-semantics hint deliberately does NOT live at this level: the composite
    treats a sub-backend GrepResult.error as a backend failure and would suppress real
    matches from sibling backends. A zero-match here stays a clean empty result; the hint
    fires on the aggregate result."""
    client.fs_grep.return_value = FsGrepResponse(matches=[])
    result = await backend.agrep("get_catalog|list_relations", path="/workspace", glob=None)
    assert result.error is None
    assert result.matches == []


async def test_aedit_success_and_error_passthrough(backend, client):
    client.fs_edit.return_value = FsEditResponse(occurrences=2)
    ok = await backend.aedit("/workspace/repo/a.py", "old", "new", replace_all=True)
    assert ok.error is None and ok.occurrences == 2
    # string_not_found carries actionable retry guidance in `message`; it must pass through verbatim.
    client.fs_edit.return_value = FsEditResponse(
        error=_err(FsErrorCode.STRING_NOT_FOUND, "old string not found; check whitespace and the trailing newline")
    )
    bad = await backend.aedit("/workspace/repo/a.py", "nope", "x")
    assert bad.error is not None and "trailing newline" in bad.error


async def test_als_propagates_error(backend, client):
    client.fs_ls.return_value = FsLsResponse(entries=[], error=_err(FsErrorCode.PERMISSION_DENIED, "permission denied"))
    result = await backend.als("/workspace")
    assert result.entries is None
    assert result.error is not None and "permission denied" in result.error


async def test_agrep_propagates_error(backend, client):
    """A real sandbox failure passes through verbatim — even for a regex-looking pattern, the
    literal-semantics hint must never replace a genuine error (grep never ran)."""
    client.fs_grep.return_value = FsGrepResponse(matches=[], error=_err(FsErrorCode.EXEC_FAILED, "grep failed"))
    result = await backend.agrep("foo|bar", path="/workspace", glob=None)
    assert result.matches is None
    assert result.error is not None and "grep failed" in result.error
    assert "LITERAL" not in result.error


async def test_agrep_keeps_the_matches_that_come_with_an_error(backend, client):
    client.fs_grep.return_value = FsGrepResponse(
        matches=[FsGrepMatch(path="/workspace/a.py", line=n, text="x") for n in (1, 2)],
        error=_err(FsErrorCode.EXEC_FAILED, "skipped 1 file that could not be read"),
    )
    result = await backend.agrep("x", path="/workspace", max_count=1)
    assert [m["line"] for m in result.matches] == [1]
    assert result.error == "Grep 'x': skipped 1 file that could not be read"


async def test_aglob_returns_paths_and_propagates_error(backend, client):
    client.fs_glob.return_value = FsGlobResponse(matches=[FsEntry(path="/workspace/a.py", is_dir=False)])
    ok = await backend.aglob("*.py", path="/workspace")
    assert ok.error is None
    assert ok.matches[0]["path"] == "/workspace/a.py"
    assert client.fs_glob.call_args.args[1].path == "/workspace"
    client.fs_glob.return_value = FsGlobResponse(matches=[], error=_err(FsErrorCode.NOT_A_DIRECTORY, "not a directory"))
    bad = await backend.aglob("[", path="/workspace/a.py")
    assert bad.matches is None and bad.error is not None and "not a directory" in bad.error


async def test_aglob_marks_matches_that_come_with_an_error_as_incomplete(backend, client):
    client.fs_glob.return_value = FsGlobResponse(
        matches=[FsEntry(path="/workspace/a.py", is_dir=False)],
        error=_err(FsErrorCode.EXEC_FAILED, "skipped 1 directory that could not be read, such as /workspace/locked"),
    )
    result = await backend.aglob("**/*.py", path="/workspace")
    assert [m["path"] for m in result.matches] == ["/workspace/a.py"]
    assert result.error is None
    assert result.truncated is True
    assert result.truncation_reason == "unreadable"


async def test_invalid_path_is_a_recoverable_tool_error_not_a_crash(backend, client):
    """Malformed / out-of-workspace paths now come back as HTTP 200 with ``invalid_path`` (they used to
    be HTTP 400 for ls/grep/glob). DAIV must surface them as a recoverable tool-result error (never
    raise) and route the agent to /workspace or the bash tool rather than echo the raw server text."""
    client.fs_ls.return_value = FsLsResponse(
        entries=[], error=_err(FsErrorCode.INVALID_PATH, "path must be under /workspace")
    )
    result = await backend.als("/etc/passwd")
    assert result.entries is None
    assert result.error is not None and "/workspace" in result.error and "bash" in result.error


async def test_awrite_already_exists_routes_to_edit(backend, client):
    """write_file is create-only; an existing target returns ``already_exists`` and the agent should
    be told to use edit_file instead."""
    client.fs_write.return_value = FsWriteResponse(error=_err(FsErrorCode.ALREADY_EXISTS, "already exists"))
    r = await backend.awrite("/workspace/repo/a.txt", "x")
    assert r.path is None
    assert "Failed to write file" in r.error and "already exists" in r.error and "edit_file" in r.error


async def test_awrite_failure_passes_through_message(backend, client):
    client.fs_write.return_value = FsWriteResponse(error=_err(FsErrorCode.EXEC_FAILED, "disk full"))
    r = await backend.awrite("/workspace/repo/a.txt", "x")
    assert r.path is None and "disk full" in r.error


async def test_aupload_files_ok_and_failure(backend, client):
    client.fs_write.return_value = FsWriteResponse()
    ok = await backend.aupload_files([("/workspace/skills/a.txt", b"x")])
    assert ok[0].path == "/workspace/skills/a.txt" and ok[0].error is None
    assert client.fs_write.call_args.args[1].path == "/workspace/skills/a.txt"
    client.fs_write.return_value = FsWriteResponse(error=_err(FsErrorCode.EXEC_FAILED, "disk full"))
    bad = await backend.aupload_files([("/workspace/skills/a.txt", b"x")])
    assert bad[0].error is not None and "disk full" in bad[0].error


def _run_result(exit_code: int = 0, output: str = "") -> RunCommandResult:
    return RunCommandResult(command="download", output=output, exit_code=exit_code)


def _encoded(content: bytes, *, noise: str = "") -> str:
    return f"{noise}__DAIV_DOWNLOAD__\n{base64.encodebytes(content).decode()}"


async def test_adownload_files_decodes_base64_from_one_command_batch(backend, client):
    client.run_commands.return_value = RunCommandsResponse(
        results=[
            _run_result(output=_encoded(b"a\r\nb\n")),
            _run_result(output=_encoded(b"\x00\x01")),
            _run_result(output=_encoded(b"")),
        ]
    )

    out = await backend.adownload_files(["/workspace/tmp/a.csv", "/workspace/tmp/b.bin", "/workspace/tmp/empty.md"])

    assert [r.content for r in out] == [b"a\r\nb\n", b"\x00\x01", b""]
    assert all(r.error is None for r in out)
    sent = client.run_commands.call_args.args[1]
    assert len(sent.commands) == 3 and sent.fail_fast is False
    client.fs_read.assert_not_called()


async def test_adownload_files_ignores_shell_noise_before_the_marker(backend, client):
    noise = "bash: warning: setlocale: LC_ALL: cannot change locale (pt_PT.UTF-8)\n"
    client.run_commands.return_value = RunCommandsResponse(
        results=[_run_result(output=_encoded(b"<h1>x</h1>", noise=noise))]
    )

    (out,) = await backend.adownload_files(["/workspace/tmp/r.html"])

    assert out.content == b"<h1>x</h1>"


@pytest.mark.parametrize("output", ["aGk=", "__DAIV_DOWNLOAD__\nnot base64!"])
async def test_adownload_files_rejects_output_it_cannot_decode_strictly(backend, client, caplog, output):
    client.run_commands.return_value = RunCommandsResponse(results=[_run_result(output=output)])

    (out,) = await backend.adownload_files(["/workspace/tmp/r.html"])

    assert out.content is None
    assert "undecodable" in out.error
    assert "Sandbox download of '/workspace/tmp/r.html' failed" in caplog.text


@pytest.mark.parametrize(
    ("exit_code", "expected"),
    [(3, "is_directory"), (4, FILE_NOT_FOUND), (5, "permission_denied"), (6, DOWNLOAD_TOO_LARGE)],
)
async def test_adownload_files_maps_actionable_exit_codes(backend, client, caplog, exit_code, expected):
    client.run_commands.return_value = RunCommandsResponse(results=[_run_result(exit_code=exit_code)])

    (out,) = await backend.adownload_files(["/workspace/tmp/x"])

    assert out.content is None
    assert out.error == expected
    assert "Sandbox download" not in caplog.text


@pytest.mark.parametrize(("exit_code", "expected"), [(124, "timed out"), (127, "exit 127")])
async def test_adownload_files_logs_sandbox_side_failures(backend, client, caplog, exit_code, expected):
    client.run_commands.return_value = RunCommandsResponse(results=[_run_result(exit_code=exit_code)])

    (out,) = await backend.adownload_files(["/workspace/tmp/x"])

    assert expected in out.error
    assert "Sandbox download of '/workspace/tmp/x' failed" in caplog.text


async def test_adownload_files_rejects_paths_outside_workspace_without_a_command(backend, client):
    out = await backend.adownload_files(["/etc/passwd", "/workspace/../etc/passwd", "/workspace"])

    assert [r.error for r in out] == ["invalid_path"] * 3
    client.run_commands.assert_not_called()


async def test_adownload_files_reports_missing_results(backend, client, caplog):
    client.run_commands.return_value = RunCommandsResponse(results=[_run_result(output=_encoded(b"a"))])

    first, second = await backend.adownload_files(["/workspace/tmp/a", "/workspace/tmp/b"])

    assert first.content == b"a"
    assert "no result" in second.error
    assert "'/workspace/tmp/b' failed" in caplog.text


async def test_adownload_files_propagates_transport_error(backend, client):
    client.run_commands.side_effect = httpx.ConnectError("boom")

    with pytest.raises(httpx.ConnectError):
        await backend.adownload_files(["/workspace/tmp/x"])


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"no trailing newline",
        b"crlf\r\nline\r\n",
        b"\x89PNG\x00\xff",
        "".join(f"{i}\n" for i in range(3000)).encode(),
    ],
)
def test_download_command_round_trips_exact_bytes_through_a_posix_shell(tmp_path, content):
    target = tmp_path / "it's a file.txt"
    target.write_bytes(content)

    proc = subprocess.run(["/bin/sh", "-c", _download_command(str(target), 1_000_000)], capture_output=True, text=True)  # noqa: S603

    result = _run_result(exit_code=proc.returncode, output=proc.stdout + proc.stderr)
    assert _download_response(str(target), result).content == content


@pytest.mark.parametrize(
    ("make", "expected"), [("missing", FILE_NOT_FOUND), ("dir", "is_directory"), ("big", DOWNLOAD_TOO_LARGE)]
)
def test_download_command_classifies_non_files(tmp_path, make, expected):
    target = tmp_path / "entry"
    if make == "dir":
        target.mkdir()
    elif make == "big":
        target.write_bytes(b"x" * 65)

    proc = subprocess.run(["/bin/sh", "-c", _download_command(str(target), 64)], capture_output=True, text=True)  # noqa: S603

    assert _download_response(str(target), _run_result(exit_code=proc.returncode)).error == expected


@pytest.mark.parametrize(
    ("code", "needle"),
    [
        (FsErrorCode.NOT_FOUND, "does not exist"),
        (FsErrorCode.IS_A_DIRECTORY, "ls"),
        (FsErrorCode.NOT_A_DIRECTORY, "read_file"),
        (FsErrorCode.ALREADY_EXISTS, "edit_file"),
        (FsErrorCode.NOT_A_TEXT_FILE, "text file"),
        (FsErrorCode.INVALID_PATH, "bash"),  # out-of-workspace path → route to the bash tool
    ],
)
async def test_error_codes_get_distinct_actionable_hints(backend, client, code, needle):
    """Each routing-relevant code maps to its own actionable hint — they must not collapse into one
    generic 'operation failed' message."""
    client.fs_ls.return_value = FsLsResponse(entries=[], error=_err(code, "server message"))
    result = await backend.als("/workspace/x")
    assert needle in result.error


@pytest.mark.parametrize(
    "code", [FsErrorCode.STRING_NOT_FOUND, FsErrorCode.INVALID_OFFSET, FsErrorCode.EXEC_FAILED, FsErrorCode.TOO_LARGE]
)
async def test_unrouted_codes_pass_server_message_through(backend, client, code):
    """Codes without a DAIV routing hint surface the server's message verbatim (it already carries
    the actionable detail: retry hints, the bad offset, the underlying failure)."""
    client.fs_read.return_value = FsReadResponse(error=_err(code, "very specific server detail"))
    result = await backend.aread("/workspace/x")
    assert "very specific server detail" in result.error


def _http_status_error(status_code: int, detail: str | None = None):
    import httpx

    request = httpx.Request("POST", "http://sandbox:8000/session/sid/fs/ls")
    response = httpx.Response(status_code, json={"detail": detail} if detail is not None else {}, request=request)
    return httpx.HTTPStatusError(f"{status_code}", request=request, response=response)


async def test_busy_409_degrades_to_a_soft_retryable_error_not_a_crash(backend, client):
    """The reported failure: two grep tool calls run concurrently against one session, the sandbox
    serializes them on its per-session lock and the loser gets 409 "Session is busy". That op never
    ran, so it must surface as a soft, retryable tool result — never propagate and abort the run."""
    client.fs_grep.side_effect = _http_status_error(409, "Session is busy")
    result = await backend.agrep("slash_command", path="/workspace", glob=None)
    assert result.matches is None
    assert result.error is not None
    assert result.error.startswith("Grep 'slash_command':") and "retry" in result.error


async def test_grep_outside_workspace_passes_path_through_and_is_rejected(backend, client):
    """Regression: grepping an installed package under the sandbox home
    (``/home/daiv-sandbox/.local/...``) returned the misleading "does not exist" because the path was
    silently re-homed under the repo root ("/workspace/repo/home/...", which does not exist). The path
    must now reach the sandbox UNCHANGED so it is rejected as ``invalid_path``, and the agent is pointed
    at the bash tool for files outside /workspace — not told the file is absent."""
    client.fs_grep.return_value = FsGrepResponse(
        error=_err(FsErrorCode.INVALID_PATH, "path must be under one of ('/workspace',), got: ...")
    )
    out_of_workspace = "/home/daiv-sandbox/.local/lib/python3.14/site-packages/dbt/adapters/base/impl.py"
    result = await backend.agrep("catalog|filter", path=out_of_workspace, glob=None)
    # Sent unchanged — not rewritten to /workspace/repo/home/...
    assert client.fs_grep.call_args.args[1].path == out_of_workspace
    # Honest, actionable error — not the misleading "does not exist": it names /workspace and routes
    # the agent to the bash tool for files outside it.
    assert result.error is not None
    assert "does not exist" not in result.error
    assert "/workspace" in result.error and "bash" in result.error


@pytest.mark.parametrize("status", [408, 409, 429, 500, 503])
async def test_transient_http_error_degrades_to_retry_hint(backend, client, status, caplog):
    """A retryable status (lock contention, timeout, rate-limit, transient 5xx) becomes a soft
    'retry once' result on an agent-facing op rather than crashing the run, logged at WARNING (not
    ERROR) so a routine, recoverable contention doesn't surface as a tracked error."""
    client.fs_ls.side_effect = _http_status_error(status)
    with caplog.at_level("WARNING", logger="daiv.tools"):
        result = await backend.als("/workspace/repo")
    assert result.entries is None
    assert result.error is not None and "retry" in result.error
    fs_records = [r for r in caplog.records if r.name == "daiv.tools"]
    assert any(r.levelname == "WARNING" for r in fs_records) and not any(r.levelname == "ERROR" for r in fs_records)
    assert "transport failure" in caplog.text


@pytest.mark.parametrize("status", [401, 403, 404, 422])
async def test_permanent_http_error_tells_agent_tools_unavailable(backend, client, status, caplog):
    """A non-retryable status (auth, session-gone, bad-request) becomes a soft 'tools unavailable'
    result so the model can wind down gracefully, instead of the run aborting with a stack trace.
    Logged at ERROR (with traceback) so the genuine fault still reaches the logs / Sentry rather than
    vanishing into a tool message."""
    client.fs_read.side_effect = _http_status_error(status, "nope")
    with caplog.at_level("ERROR", logger="daiv.tools"):
        result = await backend.aread("/workspace/repo/x.py")
    assert result.file_data is None
    assert result.error is not None and "unavailable" in result.error
    assert any(r.levelname == "ERROR" and r.name == "daiv.tools" for r in caplog.records)
    assert "transport failure" in caplog.text


async def test_transport_error_with_no_response_is_transient(backend, client):
    """A transport error with no HTTP response at all (timeout/connection blip) is transient — the
    op did not run, so the agent is told to retry once."""
    import httpx

    client.fs_glob.side_effect = httpx.ConnectError("connection refused")
    result = await backend.aglob("**/*.py")
    assert result.matches is None and result.error is not None and "retry" in result.error


async def test_write_busy_409_degrades_to_retry_hint(backend, client):
    """write_file keeps its own per-op prefix and never raises on a busy-409."""
    client.fs_write.side_effect = _http_status_error(409, "Session is busy")
    result = await backend.awrite("/workspace/repo/new.py", "x")
    assert result.path is None
    assert result.error is not None and result.error.startswith("Failed to write file") and "retry" in result.error


async def test_edit_busy_409_degrades_to_retry_hint(backend, client):
    client.fs_edit.side_effect = _http_status_error(409, "Session is busy")
    result = await backend.aedit("/workspace/repo/a.py", "old", "new")
    assert result.path is None
    assert result.error is not None and result.error.startswith("Error editing file") and "retry" in result.error


async def test_run_commands_forwards_to_client(backend, client):
    client.run_commands.return_value = RunCommandsResponse(
        results=[RunCommandResult(command="echo hi", output="hi", exit_code=0)]
    )
    result = await backend.run_commands(["echo hi", "ls"], fail_fast=False)

    assert result.results[0].output == "hi"
    # Forwarded under the bound session id, as a RunCommandsRequest carrying the list + fail_fast.
    assert client.run_commands.call_args.args[0] == "sid"
    sent = client.run_commands.call_args.args[1]
    assert isinstance(sent, RunCommandsRequest)
    assert sent.commands == ["echo hi", "ls"]
    assert sent.fail_fast is False
    assert sent.timeout is None


async def test_run_commands_forwards_the_timeout(backend, client):
    client.run_commands.return_value = RunCommandsResponse(results=[])
    await backend.run_commands(["pytest"], fail_fast=True, timeout=120)

    assert client.run_commands.call_args.args[1].timeout == 120


async def test_run_commands_before_bind_raises():
    be = unacquired_backend()
    with pytest.raises(RuntimeError, match="not bound"):
        await be.run_commands(["echo hi"], fail_fast=True)


async def test_run_commands_propagates_transport_error(backend, client):
    # Unlike the bash tool, the backend is a raising pass-through; graceful degradation
    # is the caller's job. A transport error must NOT be swallowed here.
    client.run_commands.side_effect = RuntimeError("boom")
    with pytest.raises(RuntimeError, match="boom"):
        await backend.run_commands(["echo hi"], fail_fast=True)


def test_backend_does_not_advertise_execution():
    """SandboxFileBackend must NOT be a deepagents SandboxBackendProtocol.

    deepagents' FilesystemMiddleware always registers an `execute` tool, gated only at call
    time on `supports_execution(backend)`. Implementing the protocol would make that ungated
    tool live, bypassing daiv's _check_command_policy (and would break the read-only explore
    subagent, which combines _permissions with this backend). Command execution must stay on
    the policy-gated `bash` tool. See the design spec's "Rejected alternative".
    """
    from deepagents.backends.protocol import SandboxBackendProtocol
    from deepagents.middleware.filesystem import supports_execution

    be = sandbox_backend_on(AsyncMock(), "sid")
    assert not isinstance(be, SandboxBackendProtocol)
    assert supports_execution(be) is False


class TestSandboxGrepTruncation:
    def _bound_backend(self, fs_grep_response):
        from unittest.mock import AsyncMock

        client = AsyncMock()
        client.fs_grep = AsyncMock(return_value=fs_grep_response)
        return sandbox_backend_on(client, "sess-1")

    async def test_truncated_response_sets_the_flag_without_a_synthetic_match(self):
        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsGrepMatch, FsGrepResponse

        resp = FsGrepResponse(
            matches=[FsGrepMatch(path=f"{REPO_PATH}/f{i}.py", line=1, text="x") for i in range(3)], truncated=True
        )
        backend = self._bound_backend(resp)

        result = await backend.agrep("x", path=REPO_PATH)

        assert result.error is None
        # deepagents 0.7 renders its own truncation guidance from `truncated`, so the note is no
        # longer smuggled through a synthetic match's `path` to survive `files_with_matches`.
        assert result.truncated is True
        assert len(result.matches) == 3, "every returned match must be a real file"
        assert all(m["path"].startswith(REPO_PATH) for m in result.matches)

    async def test_untruncated_response_has_no_note(self):
        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsGrepMatch, FsGrepResponse

        resp = FsGrepResponse(matches=[FsGrepMatch(path=f"{REPO_PATH}/a.py", line=1, text="x")], truncated=False)
        backend = self._bound_backend(resp)

        result = await backend.agrep("x", path=REPO_PATH)

        assert len(result.matches) == 1
        assert result.truncated is False

    async def test_max_count_trims_and_flags_truncation(self):
        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsGrepMatch, FsGrepResponse

        resp = FsGrepResponse(
            matches=[FsGrepMatch(path=f"{REPO_PATH}/f{i}.py", line=1, text="x") for i in range(5)], truncated=False
        )
        backend = self._bound_backend(resp)

        result = await backend.agrep("x", path=REPO_PATH, max_count=2)

        assert len(result.matches) == 2
        assert result.truncated is True, "trimming on this side must still be reported as truncation"
        assert all(not m["path"].startswith("(grep results truncated") for m in result.matches)

    async def test_invalid_pattern_error_maps_to_model_hint(self):
        """The sandbox returns `invalid_pattern`; the backend must rewrite it to the actionable hint
        (this is the production path — daiv doesn't validate the regex itself for the sandbox)."""
        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsError, FsErrorCode, FsGrepResponse

        resp = FsGrepResponse(error=FsError(code=FsErrorCode.INVALID_PATTERN, message="invalid regular expression"))
        backend = self._bound_backend(resp)

        result = await backend.agrep("foo(", path=REPO_PATH)

        assert not result.matches
        assert result.error is not None
        assert result.error.startswith("Grep 'foo(': ")
        assert "not a valid regular expression" in result.error
        assert "escape regex metacharacters" in result.error


class TestSandboxReadPagination:
    """`SandboxFileBackend.aread` maps the sandbox's reported line window onto deepagents'
    read-window fields, so the middleware's pagination notice is server-side truth rather than a
    count of the returned text (which would also count the truncation banner's rows)."""

    def _bound_backend(self, fs_read_response):
        from unittest.mock import AsyncMock

        client = AsyncMock()
        client.fs_read = AsyncMock(return_value=fs_read_response)
        return sandbox_backend_on(client, "sess-1")

    async def test_mid_file_page_reports_the_exact_remainder(self):
        """The header names the window and carries the total, so the exact number of lines left is
        derivable — which only the sandbox's `total_lines` makes possible.

        deepagents 0.7.19 replaced the `_remaining_lines_notice` prose ("250 lines remaining from
        offset 150") with structured `_window_fields` header fields that state the window, the
        total, and the resume offset. The exact remainder is now encoded as
        `total_lines - next_offset` rather than spelled out, so both the fields and the derivable
        remainder are asserted.
        """
        from deepagents.middleware.filesystem import _window_fields

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        content = "".join(f"line {i}\n" for i in range(101, 151))
        backend = self._bound_backend(FsReadResponse(content=content, encoding="utf-8", total_lines=400, end_line=150))

        result = await backend.aread(f"{REPO_PATH}/f.py", offset=100, limit=50)

        assert result.start_line == 101
        assert result.end_line == 150
        assert result.total_lines == 400
        assert result.next_offset == 150
        fields = _window_fields(result)
        assert "lines 101-150 of 400" in fields
        assert "next offset 150" in fields
        assert result.total_lines - result.next_offset == 250

    async def test_final_page_emits_no_notice(self):
        from deepagents.middleware.filesystem import _window_fields

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        content = "".join(f"line {i}\n" for i in range(351, 401))
        backend = self._bound_backend(FsReadResponse(content=content, encoding="utf-8", total_lines=400, end_line=400))

        result = await backend.aread(f"{REPO_PATH}/f.py", offset=350, limit=50)

        assert result.end_line == 400
        assert result.next_offset is None, "the window reached EOF"
        # A final page advertises no resume offset: `_window_fields` emits only the span.
        assert _window_fields(result) == ["lines 351-400 of 400"]

    async def test_file_length_that_is_an_exact_multiple_of_limit_has_no_next_offset(self):
        """A window ending exactly at `total_lines` is EOF, not a full page — advertising a resume
        offset here would name an offset the next read rejects as invalid."""
        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        content = "".join(f"line {i}\n" for i in range(1, 101))
        backend = self._bound_backend(FsReadResponse(content=content, encoding="utf-8", total_lines=100, end_line=100))

        result = await backend.aread(f"{REPO_PATH}/f.py", offset=0, limit=100)

        assert result.end_line == 100
        assert result.next_offset is None

    async def test_byte_capped_page_resumes_at_the_partial_line(self):
        """A capped page ends mid-line and carries a banner. The window must exclude both, so the
        resume offset points *at* the partial line and re-reads it whole."""
        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        # The banner text is illustrative; `aread` never parses `content`.
        content = "".join(f"line {i}\n" for i in range(1, 98)) + "line 98 is cut he"
        content += "\n\n[Output truncated: exceeded the 512000-byte read limit.]"
        backend = self._bound_backend(
            FsReadResponse(content=content, encoding="utf-8", total_lines=400, end_line=97, truncated=True)
        )

        result = await backend.aread(f"{REPO_PATH}/f.py", offset=0, limit=100)

        assert result.start_line == 1
        assert result.end_line == 97, "the banner rows and the cut line are not source lines"
        assert result.total_lines == 400
        assert result.next_offset == 97, "0-indexed 97 is 1-indexed line 98 — the line that was cut"

    async def test_byte_capped_single_huge_line_carries_no_window(self, caplog):
        """A page whose first line alone exceeds the byte cap holds zero complete lines. deepagents
        cannot express an empty window, so the model gets none — and no resume offset, which is a
        dead end worth an operator warning."""
        import logging

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        backend = self._bound_backend(
            FsReadResponse(content="x" * 100, encoding="utf-8", total_lines=1, end_line=0, truncated=True)
        )

        with caplog.at_level(logging.WARNING, logger="daiv.tools"):
            result = await backend.aread(f"{REPO_PATH}/f.py", offset=0, limit=100)

        assert result.start_line is None
        assert result.end_line is None
        assert result.total_lines is None
        assert result.next_offset is None
        assert "no complete line" in caplog.text

    async def test_binary_read_carries_no_window(self):
        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        backend = self._bound_backend(FsReadResponse(content="Zm9vYmFy", encoding="base64"))

        result = await backend.aread(f"{REPO_PATH}/img.png", offset=0, limit=100)

        assert result.start_line is None
        assert result.end_line is None
        assert result.next_offset is None

    async def test_empty_file_sentinel_carries_no_window(self):
        """The sandbox returns a sentinel string (not the file's bytes) for an empty file; it is not
        file content, so it is not line-windowed."""
        from deepagents.middleware.filesystem import EMPTY_CONTENT_WARNING

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        backend = self._bound_backend(FsReadResponse(content=EMPTY_CONTENT_WARNING, encoding="utf-8"))

        result = await backend.aread(f"{REPO_PATH}/empty.py", offset=0, limit=1)

        assert result.start_line is None
        assert result.end_line is None
        assert result.next_offset is None

    async def test_sandbox_without_line_metadata_drops_the_window_and_warns(self, caplog):
        """A sandbox predating the wire fields returns them unset. Losing the notice is acceptable;
        guessing a window is not — but the version skew must be visible to operators."""
        import logging

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        content = "".join(f"line {i}\n" for i in range(1, 101))
        backend = self._bound_backend(FsReadResponse(content=content, encoding="utf-8"))

        with caplog.at_level(logging.WARNING, logger="daiv.tools"):
            result = await backend.aread(f"{REPO_PATH}/f.py", offset=0, limit=100)

        assert result.start_line is None
        assert result.end_line is None
        assert result.total_lines is None
        assert result.next_offset is None
        assert "no read-window metadata" in caplog.text

    @pytest.mark.parametrize(
        ("response_kwargs", "expected"),
        [({}, "no read-window metadata"), ({"total_lines": 9999, "end_line": 9000}, "outside the requested window")],
        ids=["version-skew", "malformed-window"],
    )
    async def test_read_faults_are_reported_once_per_run(self, caplog, response_kwargs, expected):
        """Every cause here is systematic — a version skew or a sandbox arithmetic slip repeats on
        every read — and each ERROR is a Sentry event, so one per run is the whole point."""
        import logging

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        content = "".join(f"line {i}\n" for i in range(1, 11))
        backend = self._bound_backend(FsReadResponse(content=content, encoding="utf-8", **response_kwargs))

        with caplog.at_level(logging.WARNING, logger="daiv.tools"):
            for _ in range(5):
                await backend.aread(f"{REPO_PATH}/f.py", offset=0, limit=100)

        assert caplog.text.count(expected) == 1

    async def test_total_lines_below_end_line_degrades_instead_of_raising(self, caplog):
        """deepagents' `ReadResult` rejects this pair outright, and `aread` is called unguarded, so
        passing it through would abort the run over a sandbox arithmetic slip."""
        import logging

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        content = "".join(f"line {i}\n" for i in range(101, 151))
        backend = self._bound_backend(FsReadResponse(content=content, encoding="utf-8", total_lines=120, end_line=150))

        with caplog.at_level(logging.ERROR, logger="daiv.tools"):
            result = await backend.aread(f"{REPO_PATH}/f.py", offset=100, limit=50)

        assert result.file_data is not None, "the content still reaches the model"
        assert result.total_lines is None, "an impossible total is dropped, not clamped"
        assert result.next_offset == 150
        assert "total_lines=120 below end_line=150" in caplog.text

    async def test_end_line_past_the_requested_window_drops_the_window(self, caplog):
        """`end_line` cannot exceed `offset + limit`. Trusting a larger one hands the model a resume
        offset past source lines it was never shown."""
        import logging

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        content = "".join(f"line {i}\n" for i in range(1, 11))
        backend = self._bound_backend(
            FsReadResponse(content=content, encoding="utf-8", total_lines=9999, end_line=9000)
        )

        with caplog.at_level(logging.ERROR, logger="daiv.tools"):
            result = await backend.aread(f"{REPO_PATH}/f.py", offset=0, limit=100)

        assert result.next_offset is None
        assert result.start_line is None
        assert "outside the requested window" in caplog.text

    async def test_window_over_empty_content_drops_the_window(self, caplog):
        """A window with no text behind it would page the model forward over lines it never read."""
        import logging

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        backend = self._bound_backend(FsReadResponse(content="", encoding="utf-8", total_lines=400, end_line=150))

        with caplog.at_level(logging.ERROR, logger="daiv.tools"):
            result = await backend.aread(f"{REPO_PATH}/f.py", offset=100, limit=50)

        assert result.start_line is None
        assert result.next_offset is None
        assert "over empty content" in caplog.text

    async def test_page_of_one_blank_line_keeps_its_window(self, caplog):
        import logging

        backend = self._bound_backend(FsReadResponse(content="", encoding="utf-8", total_lines=3, end_line=2))

        with caplog.at_level(logging.WARNING, logger="daiv.tools"):
            result = await backend.aread("/workspace/repo/f.py", offset=1, limit=1)

        assert (result.start_line, result.end_line, result.total_lines, result.next_offset) == (2, 2, 3, 2)
        assert caplog.text == ""

    async def test_negative_offset_reads_from_the_first_line(self, backend, client):
        client.fs_read.return_value = FsReadResponse(content="a", encoding="utf-8", total_lines=3, end_line=1)

        result = await backend.aread("/workspace/repo/f.py", offset=-5, limit=1)

        assert client.fs_read.call_args.args[1].offset == 0
        assert (result.start_line, result.next_offset) == (1, 1)

    @pytest.mark.parametrize("limit", [0, -1])
    async def test_read_of_no_lines_is_flagged_without_asking_the_sandbox(self, backend, client, limit):
        result = await backend.aread("/workspace/repo/f.py", limit=limit)

        assert result.no_lines_requested
        assert result.error is None
        client.fs_read.assert_not_called()

    async def test_window_without_a_total_still_advertises_a_resume_offset(self):
        """Half-populated metadata must not read as EOF: an over-advertised offset self-corrects on
        the next read, a missing one silently drops the rest of the file."""
        from deepagents.middleware.filesystem import _window_fields

        from automation.agent.constants import REPO_PATH
        from core.sandbox.schemas import FsReadResponse

        content = "".join(f"line {i}\n" for i in range(1, 51))
        backend = self._bound_backend(FsReadResponse(content=content, encoding="utf-8", end_line=50))

        result = await backend.aread(f"{REPO_PATH}/f.py", offset=0, limit=100)

        assert result.total_lines is None
        assert result.next_offset == 50
        # Without a total, `_window_fields` still advertises the resume offset so the
        # rest of the file is not silently dropped.
        fields = _window_fields(result)
        assert "lines 1-50" in fields
        assert "next offset 50" in fields
