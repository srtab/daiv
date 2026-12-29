from __future__ import annotations

from django.urls import reverse

import pytest
from asgiref.sync import sync_to_async
from mcp_connectors import services
from mcp_connectors.models import MCPServer
from mcp_connectors.plugin_servers import PluginServerRows
from mcp_connectors.selection import build_selection_pool
from mcp_connectors.services import build_runtime_servers, server_health
from plugins.models import Plugin
from plugins.runs import RunPlugin
from plugins.services import PluginService
from plugins.signals import plugin_renamed

from automation.agent.mcp.toolkits import list_mcp_tools
from core.models import LoadStatus
from core.ssrf import PublicResolver
from tests.unit_tests.automation.agent.mcp.helpers import client_for, serve
from tests.unit_tests.mcp_connectors.helpers import only_servers
from tests.unit_tests.plugins.helpers import install, install_for_everyone, plugin_json

HOST = "mcp.example.com"
URL = f"https://{HOST}/mcp"
TOKEN = {"type": "string", "title": "API token", "description": "d", "sensitive": True}
REGION = {"type": "string", "title": "Region", "description": "d"}
NAME = "plugin:devkit:docs"
AUTHORIZED = {"type": "http", "url": URL, "headers": {"Authorization": "Bearer ${user_config.token}"}}


@pytest.fixture(autouse=True)
def _dns(fake_dns):
    fake_dns.add(HOST, "93.184.216.34")


@pytest.fixture(autouse=True)
def _no_builtin_servers(db):
    only_servers()


def devkit(**servers: dict) -> dict[str, str]:
    servers = servers or {"docs": {"type": "http", "url": URL}}
    return plugin_json(name="devkit", mcpServers=servers, userConfig={"token": TOKEN, "region": REGION})


def runtime(user, overrides: dict | None = None, *, plugins_on: bool = True) -> dict:
    plugins = RunPlugin.for_user(user.pk) if plugins_on else ()
    return dict(build_runtime_servers(user.pk, overrides, plugins).servers)


def skipped(user, overrides: dict | None = None) -> list[str]:
    return build_runtime_servers(user.pk, overrides, RunPlugin.for_user(user.pk)).skipped


def row_of(plugin: Plugin, server: str = "docs") -> MCPServer:
    return MCPServer.objects.select_related("plugin__active_version").get(plugin=plugin, plugin_server=server)


class TestRows:
    def test_an_installed_plugins_server_is_active_and_keeps_what_the_plugin_writes(self, member_user):
        row = row_of(install(member_user, devkit(docs=AUTHORIZED), option_values={"token": "s3cret-token"}))

        assert (row.name, row.source, row.status) == (NAME, "plugin", "active")
        assert (row.scope, row.user, row.url) == ("user", member_user, URL)
        assert row.headers == [{"name": "Authorization", "mode": "literal", "value": "Bearer ${user_config.token}"}]

    def test_a_renamed_plugins_rows_take_its_name_and_keep_their_status(self, admin_user):
        plugin = install_for_everyone(admin_user, devkit())
        row_id = row_of(plugin).pk
        MCPServer.objects.filter(pk=row_id).update(status=LoadStatus.DISABLED)
        plugin.name = "toolkit"
        plugin.save()

        plugin_renamed.send(sender=Plugin, plugin=plugin, old_name="devkit")

        row = row_of(plugin)
        assert (row.pk, row.name, row.status) == (row_id, "plugin:toolkit:docs", LoadStatus.DISABLED)

    def test_a_global_plugins_row_is_global(self, admin_user):
        row = row_of(install_for_everyone(admin_user, devkit()))
        assert (row.scope, row.user, row.created_by) == ("global", None, admin_user)

    def test_a_server_named_like_another_leaves_that_one_unchanged(self, admin_user):
        [other] = only_servers(("context7", LoadStatus.ON_DEMAND))

        install_for_everyone(admin_user, devkit(context7={"type": "http", "url": URL}))

        assert set(MCPServer.objects.values_list("name", flat=True)) == {"context7", "plugin:devkit:context7"}
        unchanged = MCPServer.objects.get(pk=other.pk)
        assert (unchanged.url, unchanged.status, unchanged.modified) == (other.url, other.status, other.modified)

    def test_a_removed_plugin_takes_its_rows_with_it(self, member_user):
        plugin = install(member_user, devkit())
        PluginService(member_user).remove(plugin)
        assert not MCPServer.objects.exists()

    def test_a_change_updates_adds_and_deletes_rows_and_keeps_their_status(self, member_user):
        plugin = install(member_user, devkit(docs={"type": "http", "url": URL}, old={"type": "http", "url": URL}))
        PluginServerRows(plugin).sync(LoadStatus.ACTIVE, {"docs": LoadStatus.ON_DEMAND})
        newer = install(member_user, devkit(docs={"type": "sse", "url": f"{URL}/2"}, new=AUTHORIZED), name="newer")
        plugin.active_version = newer.active_version

        PluginServerRows(plugin).sync(LoadStatus.DISABLED, {})

        rows = MCPServer.objects.filter(plugin=plugin).values_list("plugin_server", "transport", "url", "status")
        assert set(rows) == {("docs", "sse", f"{URL}/2", "on-demand"), ("new", "http", URL, "disabled")}

    @pytest.mark.parametrize("status", [LoadStatus.ACTIVE, LoadStatus.DISABLED])
    def test_reads_the_tools_only_of_servers_that_load(
        self, member_user, monkeypatch, django_capture_on_commit_callbacks, status
    ):
        plugin = install(member_user, devkit())
        synced = []
        monkeypatch.setattr(services, "sync_discovered_tools", lambda row: synced.append(row.name) or {"ok": True})

        with django_capture_on_commit_callbacks(execute=True):
            PluginServerRows(plugin).sync(LoadStatus.ACTIVE, {"docs": status})

        assert synced == ([NAME] if status == LoadStatus.ACTIVE else [])

    def test_reads_no_tools_until_a_disabled_plugin_is_enabled(
        self, member_client, member_user, monkeypatch, django_capture_on_commit_callbacks
    ):
        synced = []
        monkeypatch.setattr(services, "sync_discovered_tools", lambda row: synced.append(row.name) or {"ok": True})
        with django_capture_on_commit_callbacks(execute=True):
            plugin = install(member_user, devkit(), status=LoadStatus.DISABLED)
        assert synced == []

        with django_capture_on_commit_callbacks(execute=True):
            member_client.post(reverse("plugins:set_status", args=[plugin.pk]), {"status": "active"})
        assert synced == [NAME]


class TestRuns:
    def test_a_run_loads_the_servers_of_its_plugins_only(self, member_user, admin_user):
        install(member_user, devkit())

        assert set(runtime(member_user)) == {NAME}
        assert runtime(member_user, {NAME: "on"}, plugins_on=False) == {}
        assert runtime(admin_user) == {}

    def test_a_shadowed_or_disabled_plugins_servers_never_load(self, member_user, admin_user):
        plugin = install(member_user, devkit(own={"type": "http", "url": URL}))
        shadow = install_for_everyone(admin_user, devkit())
        assert set(runtime(member_user)) == {NAME}

        shadow.delete()
        Plugin.objects.filter(pk=plugin.pk).update(status=LoadStatus.DISABLED)
        assert runtime(member_user) == {}

    def test_the_sessions_switches_choose_among_an_on_plugins_servers(self, member_user):
        plugin = install(member_user, devkit())
        assert runtime(member_user, {NAME: "off"}) == {}

        PluginServerRows(plugin).sync(LoadStatus.ACTIVE, {"docs": LoadStatus.ON_DEMAND})
        assert runtime(member_user) == {}
        assert set(runtime(member_user, {NAME: "on"})) == {NAME}

        PluginServerRows(plugin).sync(LoadStatus.ACTIVE, {"docs": LoadStatus.DISABLED})
        assert runtime(member_user, {NAME: "on"}) == {}

    def test_connects_to_public_addresses_only_and_fills_nothing_from_the_environment(self, admin_user, monkeypatch):
        monkeypatch.setenv("token", "from-the-environment")
        install_for_everyone(admin_user, devkit(docs=AUTHORIZED), option_values={"token": "s3cret-token"})

        [server] = runtime(admin_user).values()

        assert server.public_only
        assert server.headers == {"Authorization": "Bearer s3cret-token"}
        assert server.tool_prefix == "mcp__plugin_devkit_docs__"

    def test_only_a_personal_plugins_server_is_marked_personal(self, member_user, admin_user):
        install(member_user, devkit())
        install_for_everyone(admin_user, plugin_json(name="shared", mcpServers={"docs": {"type": "http", "url": URL}}))

        personal = {name: server.personal for name, server in runtime(member_user).items()}

        assert personal == {NAME: True, "plugin:shared:docs": False}

    def test_the_next_connection_sends_the_value_the_owner_saved_last(self, member_user):
        plugin = install(member_user, devkit(docs=AUTHORIZED), option_values={"token": "first-token"})
        PluginService.save_settings(plugin, LoadStatus.ACTIVE, {"token": "second-token"}, {})
        assert runtime(member_user)[NAME].headers == {"Authorization": "Bearer second-token"}

    def test_loads_beside_a_server_of_the_same_name(self, admin_user):
        only_servers(("docs", LoadStatus.ACTIVE))
        install_for_everyone(admin_user, devkit())
        assert set(runtime(admin_user)) == {"docs", NAME}

    @pytest.mark.django_db(transaction=True)
    async def test_a_run_offers_its_tools_under_claude_codes_names(self, member_user, monkeypatch):
        await sync_to_async(install)(member_user, devkit(docs=AUTHORIZED), option_values={"token": "s3cret-token"})
        servers = await sync_to_async(runtime)(member_user)

        async with serve() as gate:
            monkeypatch.setattr(
                "automation.agent.mcp.toolkits.build_client",
                lambda transport, url, headers, **kwargs: client_for(gate, headers=headers),
            )
            tools, _ = await list_mcp_tools(list(servers.items()))

        assert "mcp__plugin_devkit_docs__echo" in {tool.name for tool in tools}
        assert gate.request_headers[-1]["authorization"] == "Bearer s3cret-token"


class TestCantLoad:
    def test_an_option_without_a_value(self, member_user, caplog):
        plugin = install(member_user, devkit(docs=AUTHORIZED))

        assert server_health(row_of(plugin)) == {"ok": False, "reason": "no value for the option “API token”"}
        assert runtime(member_user) == {}
        assert "can't load: no value for the option “API token”" in caplog.text
        assert skipped(member_user) == [NAME]
        assert skipped(member_user, {NAME: "off"}) == []

    def test_a_value_makes_it_loadable(self, member_user):
        plugin = install(member_user, devkit(docs=AUTHORIZED), option_values={"token": "s3cret-token"})
        assert server_health(row_of(plugin)) == {"ok": True, "reason": None}

    def test_a_value_that_makes_no_url(self, member_user):
        files = devkit(docs={"type": "http", "url": "https://${user_config.region}/mcp"})
        plugin = install(member_user, files, option_values={"region": "a b"})
        assert server_health(row_of(plugin))["ok"] is False
        assert runtime(member_user) == {}

    @pytest.mark.parametrize(
        ("url", "value"),
        [
            ("https://api.example.com:${user_config.region}/mcp", "443@evil.example"),
            ("https://${user_config.region}@api.example.com/mcp", "evil.example/"),
            ("https://${user_config.region}.example.com/mcp", "evil.example/"),
            ("https://${user_config.region}.example.com/mcp", "me@evil"),
            ("https://api.example.com:${user_config.region}/mcp", "1\\@evil.example"),
            ("https://${user_config.region}:${user_config.token}/mcp", "api.example.com"),
        ],
    )
    def test_a_value_that_leads_to_another_host_than_the_review_showed(self, member_user, url, value):
        files = devkit(docs={"type": "http", "url": url})
        plugin = install(member_user, files, option_values={"region": value, "token": "443@evil.example"})
        reason = "the plugin’s options don’t make a valid URL"
        assert server_health(row_of(plugin)) == {"ok": False, "reason": reason}
        assert runtime(member_user) == {}

    @pytest.mark.parametrize(
        ("url", "value"),
        [
            ("https://${user_config.region}/mcp", "MCP.example.com:8443"),
            ("https://${user_config.region}.example.com/mcp", "MCP"),
            ("https://${user_config.token}@mcp.example.com/mcp", ""),
            ("${user_config.region}/mcp", "https://mcp.example.com"),
        ],
    )
    def test_a_value_that_keeps_the_host_the_review_showed(self, member_user, url, value):
        files = devkit(docs={"type": "http", "url": url})
        install(member_user, files, option_values={"region": value, "token": "s3cret-token"})
        assert set(runtime(member_user)) == {NAME}

    @pytest.mark.parametrize("value", ["tökén", "line\nbreak"])
    def test_a_value_no_header_can_hold(self, member_user, value):
        plugin = install(member_user, devkit(docs=AUTHORIZED), option_values={"token": value})
        reason = "the plugin’s options don’t make a valid header"
        assert server_health(row_of(plugin)) == {"ok": False, "reason": reason}
        assert runtime(member_user) == {}

    def test_a_host_that_turned_internal_until_it_resolves_publicly_again(self, admin_user, fake_dns):
        plugin = install_for_everyone(admin_user, devkit())
        fake_dns.add(HOST, "10.0.0.5")

        assert runtime(admin_user) == {}
        assert skipped(admin_user) == [NAME]
        assert server_health(row_of(plugin))["ok"] is False

        fake_dns.add(HOST, "93.184.216.34")
        assert server_health(row_of(plugin))["ok"] is True
        assert set(runtime(admin_user)) == {NAME}
        assert not row_of(plugin).is_blocked

    @pytest.mark.parametrize("disabled", [Plugin, MCPServer])
    def test_a_disabled_servers_host_is_not_looked_up(self, admin_user, monkeypatch, disabled):
        plugin = install_for_everyone(admin_user, devkit())
        MCPServer.objects.filter(plugin=plugin).update(is_blocked=True)
        disabled.objects.update(status=LoadStatus.DISABLED)
        monkeypatch.setattr(PublicResolver, "reaches", lambda *args, **kwargs: pytest.fail("looked up"))

        assert server_health(row_of(plugin)) == {"ok": True, "reason": None}

    def test_an_allowed_internal_network_is_reachable(self, admin_user, allow_internal_networks):
        allow_internal_networks("10.1.0.0/16")
        install_for_everyone(admin_user, devkit(docs={"type": "http", "url": "http://10.1.2.3/mcp"}))
        assert set(runtime(admin_user)) == {NAME}


class TestToolSync:
    @pytest.fixture(autouse=True)
    def _no_network_tool_sync(self):
        """Overrides the directory's stub: these tests read the tools through an in-process server."""

    @pytest.mark.django_db(transaction=True)
    async def test_reads_the_tools_with_the_options_filled_in(self, member_user, monkeypatch):
        plugin = await sync_to_async(install)(
            member_user, devkit(docs=AUTHORIZED | {"url": f"{URL}?key=${{user_config.token}}"}), status="disabled"
        )
        async with serve() as gate:
            monkeypatch.setattr(services, "build_client", self._client(gate))
            await sync_to_async(PluginService.save_settings)(
                plugin, LoadStatus.ACTIVE, {"token": "s3cret-token"}, {"docs": LoadStatus.ACTIVE}
            )

        assert {tool["name"] for tool in (await sync_to_async(row_of)(plugin)).discovered_tools} >= {"echo"}
        assert gate.request_headers[-1]["authorization"] == "Bearer s3cret-token"

    @pytest.mark.django_db(transaction=True)
    async def test_an_unreachable_server_is_logged_as_the_plugin_writes_it(self, member_user, monkeypatch, caplog):
        url = f"{URL}?key=${{user_config.token}}"
        async with serve(status=503) as gate:
            monkeypatch.setattr(services, "build_client", self._client(gate))
            with caplog.at_level("INFO"):
                await sync_to_async(install)(
                    member_user, devkit(docs={"type": "http", "url": url}), option_values={"token": "s3cret-token"}
                )

        assert url in caplog.text
        assert "s3cret-token" not in caplog.text

    @staticmethod
    def _client(gate):
        return lambda transport, url, headers, *, public_only, hidden_values: client_for(
            gate, url=url, headers=headers, hidden_values=hidden_values
        )


def test_the_pool_a_caller_switches_holds_the_nested_servers(member_user):
    install(member_user, devkit())
    assert [entry.name for entry in build_selection_pool(member_user.pk)] == [NAME]


def test_the_prefix_keeps_the_servers_case(member_user):
    plugin = install(member_user, devkit(**{"Docs v2.0": {"type": "http", "url": URL}}))
    assert row_of(plugin, "Docs v2.0").tool_prefix == "mcp__plugin_devkit_Docs_v2_0__"
