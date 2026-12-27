from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import Base64Bytes, BaseModel, Field, SecretStr, computed_field, field_validator, model_validator


class StartSessionRequest(BaseModel):
    base_image: str | None = Field(default=None, description="The base image to start the session with.")
    dockerfile: str | None = Field(default=None, description="The Dockerfile to use to build the base image.")
    egress: EgressConfigRequest | None = Field(
        default=None, description="Egress policy + secrets; omit to run the session network-isolated."
    )
    memory_bytes: int | None = Field(default=None, description="Memory in bytes to be used for the session.")
    cpus: float | None = Field(default=None, description="CPUs to be used for the session.")
    environment: dict[str, str] | None = Field(
        default=None, description="Environment variables to set for the session."
    )
    docker: bool = Field(
        default=False,
        exclude_if=lambda docker: not docker,
        description="Run a Docker engine beside the session; left out of the request unless on.",
    )

    @classmethod
    @field_validator("base_image", "dockerfile")
    def validate_base_image_or_dockerfile(cls, v, values):
        if not v and not values.get("dockerfile"):
            raise ValueError("Either base_image or dockerfile must be provided. Both cannot be None.")
        return v


class RunCommandsRequest(BaseModel):
    commands: list[str] = Field(description="The commands to run in the session.")
    fail_fast: bool = Field(default=True, description="Whether to fail fast if any command fails.")
    timeout: int | None = Field(
        default=None,
        ge=0,
        description="Per-command timeout in seconds. None uses the sandbox default; 0 means no timeout.",
    )


class RunCommandResult(BaseModel):
    """
    The result of running a command in the sandbox.
    """

    command: str
    output: str = Field(
        description=(
            "The full stdout+stderr of the command, never truncated. Internal callers (e.g. the "
            "GitManager's `git diff`) parse this in-process and require it complete; only "
            "agent-facing tool results (the `bash` tool) are subject to the filesystem "
            "middleware's token-threshold eviction, which offloads oversized results to a file."
        )
    )
    exit_code: int
    timed_out: bool = Field(
        default=False,
        exclude=True,
        description="True when the sandbox killed the command at its timeout; `output` then holds what it printed.",
    )


class RunCommandsResponse(BaseModel):
    """
    The response from running commands in the sandbox.
    """

    results: list[RunCommandResult]


# --- /workspace file-op wire schemas -----------------------------------------
#
# Mirror of the daiv-sandbox ``Fs*`` schemas. Kept structurally identical (field
# names/types/defaults/constraints — NOT titles/descriptions, which the schema-drift
# CI test normalizes away) to the sandbox side so the schema-drift test
# (tests/unit_tests/core/sandbox/test_schema_consistency.py) passes.


class FsErrorCode(StrEnum):
    """Stable, machine-branchable fs error codes. Mirrors daiv-sandbox ``FsErrorCode``;
    the values (and their order, which the JSON-schema enum encodes) must match exactly."""

    INVALID_PATH = "invalid_path"
    NOT_FOUND = "not_found"
    NOT_A_DIRECTORY = "not_a_directory"
    IS_A_DIRECTORY = "is_a_directory"
    NOT_A_TEXT_FILE = "not_a_text_file"
    STRING_NOT_FOUND = "string_not_found"
    MULTIPLE_OCCURRENCES = "multiple_occurrences"
    ALREADY_EXISTS = "already_exists"
    TOO_LARGE = "too_large"
    INVALID_OFFSET = "invalid_offset"
    PERMISSION_DENIED = "permission_denied"
    EXEC_FAILED = "exec_failed"
    INVALID_PATTERN = "invalid_pattern"


class FsError(BaseModel):
    code: FsErrorCode = Field(description="Stable, machine-branchable error code.")
    message: str = Field(min_length=1, description="Human-readable hint the agent can act on.")


class FsLsRequest(BaseModel):
    path: str = Field(description="Absolute directory path under /workspace.")


class FsEntry(BaseModel):
    path: str = Field(description="Absolute path of the entry.")
    is_dir: bool = Field(description="Whether the entry is a directory.")


class FsLsResponse(BaseModel):
    entries: list[FsEntry] = Field(default_factory=list, description="Directory entries (empty on error).")
    error: FsError | None = Field(default=None, description="Structured error; null on success.")


class FsReadRequest(BaseModel):
    path: str = Field(description="Absolute file path under /workspace.")
    offset: int = Field(default=0, ge=0, description="0-indexed start line (text files only).")
    limit: int = Field(default=2000, ge=1, description="Maximum number of lines (text files only).")


class FsReadResponse(BaseModel):
    content: str | None = Field(
        default=None,
        description=(
            "File content (utf-8 text or base64 binary). For an empty file this is a human-readable "
            "sentinel string (with encoding 'utf-8'), not the file's bytes."
        ),
    )
    encoding: Literal["utf-8", "base64"] | None = Field(
        default=None, description="Encoding of `content`: 'utf-8' for text, 'base64' for binary."
    )
    total_lines: int | None = Field(
        default=None,
        description=(
            "Total source lines in the file. Text reads only; null for binary reads, the empty-file "
            "sentinel, and every error."
        ),
    )
    end_line: int | None = Field(
        default=None,
        description=(
            "1-indexed last *complete* source line in `content`. Text reads only. Equals the request's "
            "`offset` (an empty window) when the page's first line alone exceeds the response byte cap, "
            "so the page holds no complete line — expected, not a bug."
        ),
    )
    truncated: bool = Field(
        default=False,
        description=(
            "True when the body was cut by the response byte cap; `content` then ends with a partial "
            "line followed by a multi-line truncation banner, both past `end_line`."
        ),
    )
    error: FsError | None = Field(default=None, description="Structured error; null on success.")


class FsGrepRequest(BaseModel):
    pattern: str = Field(description="Regular expression to search for (RE2 syntax).")
    path: str = Field(description="Absolute directory/file path under /workspace.")
    glob: str | None = Field(default=None, description="Optional filename glob to restrict the search.")
    exclude: list[str] = Field(
        default_factory=list,
        description="Directory basenames/globs to prune from the search (extends the server defaults).",
    )


class FsGrepMatch(BaseModel):
    path: str = Field(description="Absolute path of the matching file.")
    line: int = Field(description="1-indexed line number of the match.")
    text: str = Field(description="Text of the matching line.")


class FsGrepResponse(BaseModel):
    matches: list[FsGrepMatch] = Field(
        default_factory=list,
        description="Matches found. With an error, those from the files that could be read; empty if none.",
    )
    truncated: bool = Field(
        default=False, description="True when matches were capped server-side; narrow the search to see the rest."
    )
    error: FsError | None = Field(default=None, description="Structured error; null on success.")


class FsGlobRequest(BaseModel):
    pattern: str = Field(description="Glob pattern (supports *, **, ?, [abc]).")
    path: str = Field(description="Absolute base directory under /workspace.")
    exclude: list[str] = Field(
        default_factory=list,
        description="Directory basenames/globs to prune from the search (extends the server defaults).",
    )


class FsGlobResponse(BaseModel):
    matches: list[FsEntry] = Field(
        default_factory=list,
        description="Matching entries. With an error, those from the directories that could be read; empty if none.",
    )
    error: FsError | None = Field(default=None, description="Structured error; null on success.")


class FsWriteRequest(BaseModel):
    path: str = Field(description="Absolute file path under /workspace.")
    content: Base64Bytes = Field(description="Base64-encoded full file content.")
    mode: int = Field(default=0o644, ge=0, le=0o7777, description="POSIX mode bits to set on the file.")


class FsWriteResponse(BaseModel):
    error: FsError | None = Field(default=None, description="Structured error; null on success.")

    # ``ok`` is derived, not stored, and serialization-only: daiv branches on ``error`` directly
    # (nothing reads ``resp.ok``), and Pydantic omits computed fields from the *validation* schema —
    # which is exactly why this matches the sandbox dump the drift test pins. Kept only for wire
    # parity with daiv-sandbox; do not reintroduce ``if resp.ok`` checks in the client/backend.
    @computed_field(description="True on success; derived from `error` (success ⇔ no error).")
    @property
    def ok(self) -> bool:
        return self.error is None


class FsEditRequest(BaseModel):
    path: str = Field(description="Absolute file path under /workspace.")
    old: str = Field(description="Exact substring to replace.")
    new: str = Field(description="Replacement string.")
    replace_all: bool = Field(default=False, description="Replace every occurrence.")


class FsEditResponse(BaseModel):
    occurrences: int | None = Field(default=None, description="Number of replacements made.")
    error: FsError | None = Field(default=None, description="Structured error; null on success.")


class FsDeleteRequest(BaseModel):
    path: str = Field(description="Absolute file path under /workspace.")


class FsDeleteResponse(BaseModel):
    removed: bool = Field(
        default=False,
        description="True if a file was actually removed; False if it was already absent. "
        "Meaningful only on success (`error is None`); unspecified when `error` is set.",
    )
    error: FsError | None = Field(default=None, description="Structured error; null on success.")

    # See ``FsWriteResponse.ok``: derived, serialization-only, kept solely for wire parity.
    @computed_field(description="True on success; derived from `error` (success ⇔ no error).")
    @property
    def ok(self) -> bool:
        return self.error is None


# --- Browser wire schemas -----------------------------------------------------


class SandboxCapabilities(BaseModel):
    browser: bool = Field(default=False, description="Whether the service can run a browser beside a session.")
    docker: bool = Field(default=False, description="Whether the service can run a Docker engine beside a session.")


class SandboxVersion(BaseModel):
    version: str = Field(description="The service's version, such as 'v1.0.0', or a build's label, such as 'sha-…'.")


class SandboxNodeStatus(BaseModel):
    runtime: str = Field(default="", description="The container runtime the answering node starts sessions with.")
    clock_warning: str = Field(default="", description="Why the node's clock may be wrong; empty when it is not.")


class BrowserStartRequest(BaseModel):
    memory_bytes: int = Field(
        ge=256 << 20, description="Memory limit of the browser container, in bytes; at least 256 MiB."
    )
    cpus: float = Field(ge=0.25, description="CPU limit of the browser container; at least 0.25.")
    extension_sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="sha256 of the Stagehand extension archive; the archive is cached under this digest.",
    )


class BrowserStartResponse(BaseModel):
    started: bool = Field(description="False when the browser was already running and nothing was started.")
    profile: Literal["empty", "restored", "reset"] = Field(
        description=(
            "'empty' on the browser container's first start; 'reset' when its profile could not be read or the "
            "container was recreated after a removal the service did not initiate or after a forced stop; "
            "'restored' otherwise."
        )
    )
    restored_urls: list[str] = Field(default_factory=list, description="Tabs re-opened from the profile, in order.")
    devtools_port: int = Field(description="The browser-local DevTools port, for the extension's CDP URL.")
    browser_ws_path: str = Field(description="The browser's DevTools WebSocket path, '/devtools/browser/<guid>'.")


class BrowserStopResponse(BaseModel):
    saved_urls: list[str] = Field(default_factory=list, description="Tab URLs saved to the profile, in order.")
    oom_killed: bool = Field(default=False, description="Whether the container was killed for memory before stop.")


# --- Egress proxy wire schemas -----------------------------------------------
#
# Mirror of the daiv-sandbox ``Egress*`` schemas; kept structurally identical so the
# schema-drift test (test_schema_consistency.py) passes. ``value`` is ``SecretStr`` for
# log redaction — the client sends the plaintext via ``get_secret_value()``.


def _reject_crlf(value: str, label: str) -> None:
    """Reject CR/LF in a value that becomes an HTTP host/header on the wire (header-injection guard)."""
    if "\r" in value or "\n" in value:
        raise ValueError(f"{label} must not contain CR or LF")


class EgressRule(BaseModel):
    host: str = Field(description="Destination host glob (e.g. 'github.com', '*.githubusercontent.com').")
    methods: list[str] = Field(default_factory=lambda: ["*"], description="Allowed HTTP methods, or ['*'] for any.")
    inject: str | None = Field(default=None, description="Name of the secret whose header is injected for this host.")
    path_prefix: str | None = Field(
        default=None,
        description=(
            "Request path prefix this rule is limited to, matched on whole path segments "
            "(e.g. '/group/app.git'); None matches every path."
        ),
    )

    @field_validator("path_prefix", mode="after")
    @classmethod
    def _path_prefix_safe(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if (
            not value.startswith("/")
            or value.endswith("/")
            or any(c.isspace() or ord(c) < 0x20 or c in "?#" for c in value)
        ):
            raise ValueError(
                "path_prefix must start with '/', not end with '/', and contain no whitespace, "
                "control characters, '?' or '#'"
            )
        return value

    @field_validator("methods", mode="after")
    @classmethod
    def _upper(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("methods must not be empty; use ['*'] to allow all methods")
        return [m.upper() for m in value]

    @field_validator("host", mode="after")
    @classmethod
    def _host_safe(cls, value: str) -> str:
        # Enforced on the type, not just the form: from_stored() and with_platform_credentials() build
        # rules outside the form, so a blank host or a CR/LF-smuggled host must be rejected here too.
        _reject_crlf(value, "host")
        host = value.strip()
        if not host:
            raise ValueError("host must not be blank")
        return host


class EgressSecret(BaseModel):
    header: str = Field(description="Header name to set (e.g. 'Authorization', 'PRIVATE-TOKEN').")
    value: SecretStr = Field(description="Header value; redacted in logs/repr.")

    @field_validator("header", mode="after")
    @classmethod
    def _header_safe(cls, value: str) -> str:
        # Header-injection guard at the parse boundary, covering from_stored() (drifted row) and
        # with_platform_credentials() too — not only the form's clean_egress_json.
        _reject_crlf(value, "header name")
        if not value.strip():
            raise ValueError("header name must not be blank")
        return value

    @field_validator("value", mode="after")
    @classmethod
    def _value_safe(cls, value: SecretStr) -> SecretStr:
        _reject_crlf(value.get_secret_value(), "header value")
        return value


class EgressPolicy(BaseModel):
    default: Literal["deny", "allow"] = Field(default="deny", description="Reachability for unlisted hosts.")
    intercept: Literal["all", "credentialed"] = Field(
        default="all", description="'all' MITMs every reachable host; 'credentialed' MITMs only inject hosts."
    )
    rules: list[EgressRule] = Field(default_factory=list)


class EgressConfigRequest(BaseModel):
    policy: EgressPolicy = Field(default_factory=EgressPolicy)
    secrets: dict[str, EgressSecret] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _injects_resolve(self) -> EgressConfigRequest:
        for rule in self.policy.rules:
            if rule.inject is not None and rule.inject not in self.secrets:
                raise ValueError(f"rule for host {rule.host!r} references unknown secret {rule.inject!r}")
        return self

    @classmethod
    def from_stored(cls, policy: dict, secrets: dict) -> EgressConfigRequest:
        """Build a wire request from a stored ``egress_policy`` dict + decrypted ``egress_secrets`` dict.

        Single source of truth for how persisted egress config maps onto the wire schemas (including
        the inject-resolves invariant). Raises ``pydantic.ValidationError`` / ``TypeError`` / ``ValueError``
        on a malformed stored shape; callers decide how to react (reject on save vs. fail-closed at runtime).
        """
        return cls(
            policy=EgressPolicy.model_validate(policy), secrets={name: EgressSecret(**s) for name, s in secrets.items()}
        )

    def to_wire(self) -> dict:
        """Serialise this request for the ``POST /session/`` ``egress`` block with **plaintext** secrets.

        ``model_dump`` masks ``SecretStr`` (sending the mask would break credential injection at the
        sidecar), so each secret value is unwrapped here via ``get_secret_value()``. This is the single
        place that maps the typed request onto the wire shape — the client calls it instead of
        hand-building the dict, so any new field added to ``EgressPolicy``/``EgressRule`` flows through
        ``policy`` automatically rather than being silently dropped.
        """
        return {
            "policy": self.policy.model_dump(mode="json"),
            "secrets": {
                name: {"header": s.header, "value": s.value.get_secret_value()} for name, s in self.secrets.items()
            },
        }


StartSessionRequest.model_rebuild()
