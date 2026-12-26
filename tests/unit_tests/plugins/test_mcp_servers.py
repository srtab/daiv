from __future__ import annotations

import json

import pytest
from plugins.manifest import MANIFEST_PATH, Manifest
from plugins.mcp_servers import PluginMcpServer

from core.ssrf import parse_network
from tests.unit_tests.plugins.helpers import plugin_json, read, skill

OPTION = {"type": "string", "title": "T", "description": "D"}
URL = "https://mcp.example.com/mcp"


@pytest.fixture
def allow_networks(monkeypatch):
    def allow(*networks: str) -> None:
        monkeypatch.setattr(
            "core.ssrf.site_settings.allowed_internal_networks", tuple(map(parse_network, networks)), raising=False
        )

    allow()
    return allow


def server(**fields) -> dict:
    return {"type": "http", "url": URL} | fields


def manifest_of(options: tuple[str, ...] = (), **servers) -> Manifest:
    return read(plugin_json(name="devkit", mcpServers=servers, userConfig=dict.fromkeys(options, OPTION)))


def skip_reason(declared, options: tuple[str, ...] = ()) -> str:
    manifest = manifest_of(options, docs=declared)
    assert manifest.servers == {}
    [part] = manifest.skipped
    assert (part.kind, part.name, part.path) == ("mcp_server", "docs", MANIFEST_PATH)
    return str(part.reason)


class TestSupported:
    @pytest.mark.parametrize(("kind", "transport"), [("http", "http"), ("streamable-http", "http"), ("sse", "sse")])
    def test_http_and_sse_servers_are_parts(self, kind, transport):
        manifest = manifest_of(docs=server(type=kind))

        assert manifest.skipped == ()
        assert manifest.servers == {"docs": PluginMcpServer(transport, URL)}

    def test_keeps_the_url_and_the_headers_as_the_plugin_writes_them(self):
        url = "https://${user_config.host}/${CLAUDE_PLUGIN_ROOT}/mcp"
        headers = {"Authorization": "Bearer ${user_config.token}"}

        manifest = manifest_of(("host", "token"), docs=server(url=url, headers=headers))

        assert manifest.servers["docs"] == PluginMcpServer("http", url, headers)

    def test_a_server_survives_storage_with_its_manifests_digest(self):
        manifest = manifest_of(docs=server(headers={"X-Team": "a"}))
        stored = Manifest.from_dict(json.loads(json.dumps(manifest.as_dict())))
        assert stored == manifest
        assert stored.digest == manifest.digest

    def test_a_manifest_without_servers_is_stored_as_before_plugins_had_them(self):
        [part] = read({"skills/a/SKILL.md": skill()}).as_dict()["parts"]
        assert "server" not in part

    def test_a_server_is_neither_listed_to_the_model_nor_counted_in_tokens(self):
        manifest = manifest_of(docs=server())
        assert not manifest.lists_parts
        assert manifest.tokens == 0
        assert manifest.prompts == []


class TestSkipped:
    @pytest.mark.parametrize(
        ("declared", "reason"),
        [
            ("x", "it must hold a JSON object"),
            ({"command": "node"}, "Only HTTP and SSE MCP servers are supported"),
            (server(type=["http"]), "Only HTTP and SSE MCP servers are supported"),
            ({"url": URL}, "It has a URL but no type"),
            (server(headersHelper="./token.sh"), "DAIV doesn’t run header helpers"),
            ({"type": "http"}, "“url” is missing"),
            (server(url=3), "“url” must be a string"),
            (server(url="ftp://example.com"), "“url” must be a URL"),
            (server(url="mcp.example.com/mcp"), "“url” must be a URL"),
            (server(url="https://"), "“url” must be a URL"),
            (server(url="https://example.com:port/"), "“url” must be a URL"),
            (server(url="https://example.com/a b"), "“url” must be a URL"),
            (server(url="https://example.com\\@evil.test/"), "“url” must be a URL"),
            (server(url="https://exa\u202emple.com/"), "“url” must be a URL"),
            (server(url="${CLAUDE_PLUGIN_ROOT}/mcp"), "“url” must be a URL"),
            (server(url="https://example.com/" + "x" * 2048), "“url” is longer than 2048 characters"),
            (server(headers=["a"]), "“headers” must be an object"),
            (server(headers={"X": 1}), "“headers.X” must be a string"),
            (server(headers={"X": "a\r\nY: b"}), "“headers.X” has a value Claude Code doesn’t accept"),
            (server(headers={"X\n": "a"}), "“headers” has a value Claude Code doesn’t accept"),
        ],
    )
    def test_skips_a_server_daiv_can_not_load(self, declared, reason):
        assert skip_reason(declared) == reason

    @pytest.mark.parametrize(
        ("fields", "name"),
        [
            ({"url": "https://example.com/${HOME}"}, "HOME"),
            ({"headers": {"Authorization": "Bearer ${GITHUB_PERSONAL_ACCESS_TOKEN}"}}, "GITHUB_PERSONAL_ACCESS_TOKEN"),
            ({"headers": {"X": "${CLAUDE_PLUGIN_DATA}"}}, "CLAUDE_PLUGIN_DATA"),
            ({"headers": {"X": "${TOKEN:-none}"}}, "TOKEN:-none"),
            ({"headers": {"X": "${user_config.undeclared}"}}, "user_config.undeclared"),
        ],
    )
    def test_skips_a_server_that_uses_a_variable_daiv_does_not_fill(self, fields, name):
        assert skip_reason(server(**fields), ("token",)) == f"Uses ${{{name}}}, which DAIV doesn’t fill"

    @pytest.mark.parametrize(
        "host",
        [
            "localhost",
            "LOCALHOST.",
            "app.localhost",
            "127.0.0.1",
            "127.1",
            "2130706433",
            "10.0.0.5",
            "[::1]",
            "[fd00::1]",
        ],
    )
    def test_skips_a_host_daiv_may_not_reach(self, allow_networks, host):
        assert skip_reason(server(url=f"http://user@{host}:8000/mcp")) == "Connects only to public addresses"

    def test_an_address_in_an_allowed_internal_network_is_a_part(self, allow_networks):
        allow_networks("10.1.0.0/16")
        manifest = manifest_of(near=server(url="http://10.1.2.3/mcp"), far=server(url="http://10.2.0.1/mcp"))
        assert list(manifest.servers) == ["near"]
        assert [part.name for part in manifest.skipped] == ["far"]

    def test_loopback_stays_out_whatever_the_allowed_networks(self, allow_networks):
        allow_networks("127.0.0.0/8")
        assert skip_reason(server(url="http://localhost/mcp")) == "Connects only to public addresses"
        assert skip_reason(server(url="http://127.0.0.1/mcp")) == "Connects only to public addresses"

    @pytest.mark.parametrize("host", ["8.8.8.8", "mcp_server", "db.internal"])
    def test_a_public_address_and_a_name_are_parts(self, allow_networks, host):
        assert manifest_of(docs=server(url=f"https://{host}/mcp")).servers["docs"].host == host


class TestNames:
    def test_keeps_the_name_as_the_plugin_writes_it(self):
        assert list(manifest_of(**{"Docs v2": server()}).servers) == ["Docs v2"]

    @pytest.mark.parametrize(
        ("name", "reason"),
        [
            (" ", "the name “” holds a space or a character that Claude Code doesn’t allow"),
            ("a\u202eb", "the name “a\u202eb” holds a space or a character that Claude Code doesn’t allow"),
            ("x" * 65, "the name is longer than 64 characters"),
        ],
    )
    def test_skips_a_name_it_can_not_show_or_store(self, name, reason):
        manifest = manifest_of(**{name: server()})
        assert manifest.servers == {}
        assert [str(part.reason) for part in manifest.skipped] == [reason]

    def test_skips_a_server_whose_tools_would_take_anothers_names(self):
        manifest = manifest_of(**{"my docs": server(), "my.docs": server()})
        assert list(manifest.servers) == ["my docs"]
        assert [str(part.reason) for part in manifest.skipped] == ["Another part is already named my.docs"]


class TestHost:
    @pytest.mark.parametrize(
        ("url", "host", "option"),
        [
            ("https://mcp.example.com/${user_config.path}", "mcp.example.com", ""),
            ("https://MCP.example.com:8443/mcp", "mcp.example.com", ""),
            ("https://me:${user_config.token}@mcp.example.com/", "mcp.example.com", ""),
            ("https://mcp.example.com:${user_config.port}/", "mcp.example.com", ""),
            ("https://[2606:4700::1111]:443/", "2606:4700::1111", ""),
            ("https://${user_config.host}/mcp", "", "host"),
            ("https://${user_config.team}.example.com/mcp", "${user_config.team}.example.com", ""),
            ("${user_config.url}/mcp", "", "url"),
        ],
    )
    def test_says_where_the_server_is_or_which_option_does(self, url, host, option):
        declared = PluginMcpServer.read(server(url=url), ("path", "token", "port", "host", "team", "url"))
        assert (declared.host, declared.host_option) == (host, option)
