from __future__ import annotations

import json

import pytest

from tests.unit_tests.migrated_database import migrate_to, migrate_to_latest

IMPORT = ("mcp_servers", "0002_import_legacy_json")
BEFORE_MATERIALIZING = ("mcp_servers", "0003_mcpserver_mcp_tool_filter_items_required_when_mode_set")


def _populate_config_file(tmp_path, monkeypatch, payload: dict) -> str:
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps(payload))
    monkeypatch.setenv("MCP_SERVERS_CONFIG_FILE", str(path))
    return str(path)


@pytest.fixture
def import_servers(migrate_from_empty):
    """Run the import on an empty database, then every later migration, so the live model reads its rows."""

    def _import():
        migrate_from_empty(IMPORT)
        migrate_to_latest("mcp_servers")

    return _import


def test_import_creates_rows_from_json(import_servers, tmp_path, monkeypatch):
    _populate_config_file(
        tmp_path,
        monkeypatch,
        {
            "mcpServers": {
                "demo": {
                    "type": "http",
                    "url": "http://demo.test/mcp",
                    "headers": {"X-Token": "${API_TOKEN}", "X-Plain": "no-ref-here"},
                    "toolFilter": {"mode": "allow", "list": ["search", "list"]},
                }
            }
        },
    )

    import_servers()

    from mcp_connectors.models import MCPServer

    obj = MCPServer.objects.get(name="demo")
    assert obj.transport == "http"
    assert obj.url == "http://demo.test/mcp"
    assert obj.tool_filter_mode == "allow"
    assert obj.tool_filter_items == ["search", "list"]
    assert obj.headers == [
        {"name": "X-Token", "mode": "env_ref", "value": "API_TOKEN"},
        {"name": "X-Plain", "mode": "literal", "value": "no-ref-here"},
    ]


def test_import_is_idempotent(migrate_from_empty, tmp_path, monkeypatch):
    _populate_config_file(tmp_path, monkeypatch, {"mcpServers": {"demo": {"type": "http", "url": "http://demo.test"}}})
    migrate_from_empty(IMPORT)
    # noop_reverse leaves the row, and the import skips existing names, so there is still exactly 1.
    migrate_to(("mcp_servers", "0001_initial"))
    migrate_to_latest("mcp_servers")

    from mcp_connectors.models import MCPServer

    assert MCPServer.objects.filter(name="demo").count() == 1


def test_import_normalizes_invalid_legacy_name(import_servers, tmp_path, monkeypatch, caplog):
    """Legacy keys with underscores/uppercase are normalized to a valid slug on import.
    Importing them verbatim (``objects.create`` bypasses validators) would create a row the
    edit form can never re-save, since ``name`` is re-validated against MCP_NAME_RE on save."""
    _populate_config_file(
        tmp_path, monkeypatch, {"mcpServers": {"My_Server": {"type": "http", "url": "http://d.test"}}}
    )
    with caplog.at_level("WARNING"):
        import_servers()

    from mcp_connectors.constants import MCP_NAME_RE
    from mcp_connectors.models import MCPServer

    obj = MCPServer.objects.get(source="custom")
    assert obj.name == "my-server"
    assert MCP_NAME_RE.match(obj.name)  # the crux: the row is now re-savable through the edit form
    assert obj.url == "http://d.test"
    assert "Renaming legacy MCP server" in caplog.text


def test_import_skips_unnormalizable_legacy_name(import_servers, tmp_path, monkeypatch, caplog):
    """A legacy key that yields nothing valid after normalization is skipped loudly rather
    than creating a row that violates the slug validator."""
    _populate_config_file(tmp_path, monkeypatch, {"mcpServers": {"___": {"type": "http", "url": "http://d.test"}}})
    with caplog.at_level("WARNING"):
        import_servers()

    from mcp_connectors.models import MCPServer

    assert MCPServer.objects.filter(source="custom").count() == 0
    assert "cannot be normalized" in caplog.text


def test_env_ref_only_for_exact_dollar_brace_match(import_servers, tmp_path, monkeypatch, caplog):
    """Mixed strings like ``Bearer ${TOKEN}`` must stay literal — the new model can't preserve the prefix."""
    _populate_config_file(
        tmp_path,
        monkeypatch,
        {
            "mcpServers": {
                "demo": {
                    "type": "http",
                    "url": "http://demo.test",
                    "headers": {"Authorization": "Bearer ${API_TOKEN}", "X-Pure": "${PURE_VAR}"},
                }
            }
        },
    )
    with caplog.at_level("WARNING"):
        import_servers()

    from mcp_connectors.models import MCPServer

    obj = MCPServer.objects.get(name="demo")
    headers_by_name = {h["name"]: h for h in obj.headers}
    assert headers_by_name["Authorization"] == {
        "name": "Authorization",
        "mode": "literal",
        "value": "Bearer ${API_TOKEN}",
    }
    assert headers_by_name["X-Pure"] == {"name": "X-Pure", "mode": "env_ref", "value": "PURE_VAR"}
    assert "Authorization" in caplog.text


def test_missing_file_is_silent(import_servers, tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_SERVERS_CONFIG_FILE", str(tmp_path / "missing.json"))
    import_servers()

    from mcp_connectors.models import MCPServer

    assert MCPServer.objects.filter(source="custom").count() == 0


def test_malformed_json_aborts_migration(import_servers, tmp_path, monkeypatch, caplog):
    """Unreadable/corrupt legacy config must fail the migration loudly, not silently
    drop every custom server with only a log line as evidence (this is the one-shot,
    non-reversible import — nothing else ever re-reads the file)."""
    path = tmp_path / "mcp.json"
    path.write_text("{not valid json")
    monkeypatch.setenv("MCP_SERVERS_CONFIG_FILE", str(path))
    with caplog.at_level("ERROR"), pytest.raises(json.JSONDecodeError):
        import_servers()

    assert "Failed to read MCP servers config" in caplog.text


def test_unexpected_parse_error_propagates(import_servers, tmp_path, monkeypatch):
    """A bug during parsing (not a legacy-config validation issue) must fail the
    migration loudly instead of being misreported as bad legacy config."""
    _populate_config_file(tmp_path, monkeypatch, {"mcpServers": {}})
    monkeypatch.setattr(
        "automation.agent.mcp.schemas.UserMcpServersConfig.model_validate",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(RuntimeError):
        import_servers()


def test_schema_validation_failure_logs_and_returns(import_servers, tmp_path, monkeypatch, caplog):
    # websocket isn't a valid transport
    _populate_config_file(tmp_path, monkeypatch, {"mcpServers": {"demo": {"type": "websocket", "url": "ws://x"}}})
    with caplog.at_level("ERROR"):
        import_servers()

    from mcp_connectors.models import MCPServer

    assert MCPServer.objects.filter(source="custom").count() == 0
    assert "Invalid MCP servers config" in caplog.text


def test_empty_filter_list_normalized_to_none_survives_constraint(import_servers, tmp_path, monkeypatch, caplog):
    """A legacy non-'none' filter mode with an empty list must be normalized to 'none' on
    import, otherwise applying the 0003 check constraint would abort the migration."""
    _populate_config_file(
        tmp_path,
        monkeypatch,
        {
            "mcpServers": {
                "demo": {"type": "http", "url": "http://demo.test", "toolFilter": {"mode": "allow", "list": []}}
            }
        },
    )
    # Applying the constraint migration must not raise (the row is now mode='none').
    with caplog.at_level("WARNING"):
        import_servers()

    from mcp_connectors.models import MCPServer

    obj = MCPServer.objects.get(name="demo")
    assert obj.tool_filter_mode == "none"
    assert obj.tool_filter_items == []
    assert "importing as 'none'" in caplog.text


def test_default_fallback_syntax_logs_warning(import_servers, tmp_path, monkeypatch, caplog):
    _populate_config_file(
        tmp_path,
        monkeypatch,
        {
            "mcpServers": {
                "demo": {"type": "http", "url": "http://demo.test", "headers": {"X-Tok": "${API:-default-value}"}}
            }
        },
    )
    with caplog.at_level("WARNING"):
        import_servers()

    from mcp_connectors.models import MCPServer

    obj = MCPServer.objects.get(name="demo")
    assert obj.headers == [{"name": "X-Tok", "mode": "env_ref", "value": "API"}]
    assert "default-value" in caplog.text  # warned about dropped fallback


@pytest.fixture
def historical(migrate_from_empty):
    """The server model at 0003, on an empty table."""
    return migrate_from_empty(BEFORE_MATERIALIZING).get_model("mcp_servers", "MCPServer")


def _create_placeholder(historical, name: str, *, enabled: bool = True):
    historical.objects.create(name=name, source="builtin", transport="http", url=f"builtin://{name}", enabled=enabled)


def test_0004_placeholder_gets_effective_env_url_and_legacy_filter(historical, monkeypatch):
    _create_placeholder(historical, "sentry", enabled=True)
    monkeypatch.setenv("MCP_SENTRY_URL", "http://mcp-sentry:8000/mcp")
    migrate_to_latest("mcp_servers")

    from mcp_connectors.models import MCPServer

    row = MCPServer.objects.get(name="sentry")
    assert row.url == "http://mcp-sentry:8000/mcp"
    assert row.status == "active"  # enabled=True preserved by 0004, backfilled to status by 0009
    assert row.transport == "http"
    assert row.tool_filter_mode == "allow"
    assert "search_issue" in row.tool_filter_items  # legacy stdio name
    assert "find_teams" in row.tool_filter_items
    assert row.description  # non-empty


def test_0004_none_kill_switch_maps_to_remote_default_disabled(historical, monkeypatch):
    _create_placeholder(historical, "sentry", enabled=True)
    # The literal string "None" is the old kill switch (pydantic env_parse_none_str).
    monkeypatch.setenv("MCP_SENTRY_URL", "None")
    migrate_to_latest("mcp_servers")

    from mcp_connectors.models import MCPServer

    row = MCPServer.objects.get(name="sentry")
    assert row.url.startswith("https://mcp.sentry.dev/mcp")
    assert row.status == "disabled"
    assert "search_issues" in row.tool_filter_items  # hosted-endpoint name
    assert "search_issue" not in row.tool_filter_items


def test_0004_preserves_disabled_flag(historical, monkeypatch):
    _create_placeholder(historical, "context7", enabled=False)
    monkeypatch.setenv("MCP_CONTEXT7_URL", "http://mcp_context7:8000/mcp")
    migrate_to_latest("mcp_servers")

    from mcp_connectors.models import MCPServer

    row = MCPServer.objects.get(name="context7")
    assert row.url == "http://mcp_context7:8000/mcp"
    assert row.status == "disabled"


def test_0004_skips_already_materialized_rows(historical, monkeypatch):
    historical.objects.create(
        name="sentry", source="builtin", transport="http", url="https://my-bridge.internal/mcp", enabled=True
    )
    monkeypatch.setenv("MCP_SENTRY_URL", "http://mcp_sentry:8000/mcp")
    migrate_to_latest("mcp_servers")

    from mcp_connectors.models import MCPServer

    row = MCPServer.objects.get(name="sentry")
    assert row.url == "https://my-bridge.internal/mcp"  # untouched


def test_0004_missing_rows_are_not_created(historical):
    migrate_to_latest("mcp_servers")

    from mcp_connectors.models import MCPServer

    assert MCPServer.objects.count() == 0  # fresh install: the post_migrate upsert seeds instead
