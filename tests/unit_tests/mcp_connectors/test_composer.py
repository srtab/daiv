"""``ComposerTools`` and the menu it feeds, ``_tools_menu.html``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

import pytest
from bs4 import BeautifulSoup
from mcp_connectors import composer
from mcp_connectors.composer import ComposerTools
from mcp_connectors.models import MCPServer
from plugins.models import Plugin

from core.models import LoadStatus
from tests.unit_tests.mcp_connectors.helpers import make_server, only_servers
from tests.unit_tests.plugins.helpers import install, install_for_everyone, plugin_json, skill

if TYPE_CHECKING:
    from collections.abc import Sequence

pytestmark = pytest.mark.django_db

ABSENT_TOKEN = [{"name": "X-Token", "mode": "env_ref", "value": "ABSENT_TOKEN"}]


@pytest.fixture(autouse=True)
def _only_the_servers_a_test_makes(monkeypatch):
    only_servers()
    monkeypatch.delenv("ABSENT_TOKEN", raising=False)


def _personal(name: str, owner, **kwargs) -> MCPServer:
    return make_server(name, scope=MCPServer.Visibility.USER, user=owner, **kwargs)


def _filtered_server(**kwargs) -> MCPServer:
    return make_server(
        "filtered",
        discovered_tools=[
            {"name": "loaded_read", "description": "", "read_only": True},
            {"name": "switched_off_read", "description": "", "read_only": True},
            {"name": "switched_off_write", "description": "", "read_only": False},
        ],
        tools_synced_at=timezone.now(),
        tool_filter_mode=MCPServer.FilterMode.ALLOW,
        tool_filter_items=["loaded_read"],
        **kwargs,
    )


def _menu(*servers: MCPServer, viewer, plugins: Sequence[Plugin] = (), **context) -> BeautifulSoup:
    html = render_to_string(
        "mcp_connectors/_tools_menu.html",
        {
            **ComposerTools(servers, plugins, viewer=viewer).context([], []),
            "subtitle": "What a change affects",
            **context,
        },
    )
    return BeautifulSoup(html, "html.parser")


def _row(menu: BeautifulSoup, name: str):
    return menu.find("span", string=name).find_parent(class_="tools-menu__row")


def test_groups_split_the_servers_that_load_by_default_from_the_on_demand_ones(member_user):
    on_demand = MCPServer.Status.ON_DEMAND
    servers = [
        make_server("sentry"),
        make_server("atlas", headers=ABSENT_TOKEN),
        make_server("grafana", status=on_demand),
        _personal("context7", member_user),
        _personal("a-notes", member_user, status=on_demand),
    ]

    groups = ComposerTools(servers, [], viewer=member_user).groups()

    assert [(group.label, group.is_default) for group in groups] == [("On by default", True), ("On demand", False)]
    assert [[row.name for row in group.rows] for group in groups] == [
        ["context7", "sentry", "atlas"],
        ["a-notes", "grafana"],
    ]


@pytest.mark.parametrize(("status", "label"), [("active", "On by default"), ("on-demand", "On demand")])
def test_an_empty_group_is_absent(member_user, status, label):
    tools = ComposerTools([make_server("sentry", status=status)], [], viewer=member_user)

    assert [group.label for group in tools.groups()] == [label]


def test_the_health_of_a_server_is_read_once(member_user, monkeypatch):
    read = []
    monkeypatch.setattr(composer, "server_health", lambda server: read.append(server.name) or {"ok": True})
    tools = ComposerTools([make_server("sentry"), make_server("grafana")], [], viewer=member_user)

    tools.server_payload()
    tools.groups()

    assert read == ["sentry", "grafana"]


def test_the_payload_holds_only_what_the_scripts_read(member_user):
    server = make_server(
        "annotated",
        icon="https://x.test/i.png",
        tools_synced_at=timezone.now(),
        discovered_tools=[
            {"name": "search_issues", "description": "", "read_only": True},
            {"name": "create_issue", "description": "", "read_only": False},
            {"name": "legacy", "description": "", "read_only": None},
        ],
    )

    assert ComposerTools([server], [], viewer=member_user).server_payload() == [
        {
            "name": "annotated",
            "icon": "https://x.test/i.png",
            "available": True,
            "is_default": True,
            "synced": True,
            "read_only_tools": ["search_issues"],
        }
    ]


def test_a_member_learns_that_a_global_server_cannot_load_and_never_why(member_user):
    server = make_server("broken", description="internal ops server", headers=ABSENT_TOKEN)

    (row,) = ComposerTools([server], [], viewer=member_user).server_payload()
    menu = _menu(server, viewer=member_user)

    assert row["available"] is False
    for shown in (str(row), str(menu)):
        assert "ABSENT_TOKEN" not in shown
        assert "internal ops server" not in shown
    broken = _row(menu, "broken")
    assert broken.select_one(".tools-menu__meta--warn").string == "Can’t load. Ask an admin to check its credentials."
    assert broken.select_one("a, input") is None


@pytest.mark.parametrize("personal", [False, True])
def test_whoever_manages_a_server_that_cannot_load_gets_a_link_to_fix_it(member_user, admin_user, personal):
    viewer = member_user if personal else admin_user
    server = (
        _personal("broken", viewer, headers=ABSENT_TOKEN) if personal else make_server("broken", headers=ABSENT_TOKEN)
    )

    broken = _row(_menu(server, viewer=viewer), "broken")

    assert broken.select_one(".tools-menu__meta--warn").string == "Can’t load. Check its credentials."
    assert broken.a["href"] == reverse("mcp_connectors:detail", args=[server.pk])
    assert (broken.a.string, broken.a["aria-label"], broken.a["target"]) == ("Fix", "Fix broken", "_blank")
    assert broken.select_one("input") is None


def _tools_label(server, viewer) -> str:
    return ComposerTools([server], [], viewer=viewer).groups()[0].rows[0].tools_label


def test_a_member_sees_only_the_tools_of_a_global_server_that_load(member_user):
    server = _filtered_server()
    (row,) = ComposerTools([server], [], viewer=member_user).server_payload()

    assert _tools_label(server, member_user) == "MCP server · 1 tool"
    assert row["read_only_tools"] == ["loaded_read"]
    assert "switched_off" not in str(row)


def test_an_admin_sees_what_the_filter_of_a_global_server_leaves(admin_user):
    server = _filtered_server()
    (row,) = ComposerTools([server], [], viewer=admin_user).server_payload()

    assert _tools_label(server, admin_user) == "MCP server · 1 of 3 tools"
    assert row["read_only_tools"] == ["loaded_read", "switched_off_read"]


def test_an_owner_sees_what_the_filter_of_their_own_server_leaves(member_user):
    server = _filtered_server(scope=MCPServer.Visibility.USER, user=member_user)

    assert _tools_label(server, member_user) == "MCP server · 1 of 3 tools"


def test_a_filter_that_hides_nothing_goes_unmentioned(admin_user):
    server = _filtered_server()
    server.tool_filter_items = [tool["name"] for tool in server.discovered_tools]

    assert _tools_label(server, admin_user) == "MCP server · 3 tools"


def test_a_server_never_synced_says_so_and_keeps_its_switch(admin_user):
    menu = _menu(make_server("wiki"), viewer=admin_user)

    wiki = _row(menu, "wiki")
    assert wiki.select_one(".tools-menu__meta").string == "Tools not synced yet"
    assert wiki.select_one("input[role=switch]") is not None


def test_a_row_switches_its_server_from_anywhere_on_it(member_user):
    row = _row(_menu(make_server("sentry"), viewer=member_user), "sentry")

    assert row.name == "label"
    switch = row.select_one("input[role=switch]")
    assert (switch[":checked"], switch["@change"]) == ("isMcpOn('sentry')", "toggleMcp('sentry')")
    assert "@keydown.enter.prevent" in switch.attrs


def test_the_menu_is_wired_to_its_state(member_user):
    menu = _menu(make_server("sentry"), make_server("grafana", status="on-demand"), viewer=member_user)
    shown_when = {button.string: button["x-show"] for button in menu.select(".tools-menu__foot button")}

    trigger = menu.select_one(".composer-trigger")
    assert trigger["@click.stop"] == "toggleToolsMenu()"
    assert trigger.select_one("span[x-text]")["x-text"] == "toolsOnCount"
    assert menu.select_one(".tools-menu-anchor")["@keydown.escape.window.capture"] == "closeToolsMenu()"
    assert menu.select_one(".tools-menu__close")["@click"] == "closeToolsMenu()"
    assert shown_when == {"Turn all off": "toolsCanClear", "Back to defaults": "toolsDirty"}
    groups = [group["x-show"] for group in menu.select(".tools-menu__group")]
    assert groups == ["toolsGroupMatches(true)", "toolsGroupMatches(false)"]
    no_match = menu.find("p", string="Nothing matches")
    assert no_match["x-show"] == "!toolsGroupMatches(true) && !toolsGroupMatches(false)"


def test_only_a_personal_server_is_tagged(member_user):
    menu = _menu(make_server("sentry"), _personal("notes", member_user), viewer=member_user)

    assert _row(menu, "notes").select_one(".tools-menu__tag").string == "Personal"
    assert _row(menu, "sentry").select_one(".tools-menu__tag") is None


def test_the_icon_is_the_one_the_mcp_servers_page_shows(member_user):
    servers = [make_server("own", icon="https://x.test/i.png"), make_server("sentry"), make_server("wiki")]
    menu = _menu(*servers, viewer=member_user)

    assert _row(menu, "own").img["src"] == "https://x.test/i.png"
    assert "icons/sentry.svg" in str(_row(menu, "sentry").select_one(".tools-menu__tile"))
    assert _row(menu, "wiki").select_one(".tools-menu__tile").get_text(strip=True) == "W"


@pytest.mark.parametrize(("count", "filterable"), [(8, False), (9, True)])
def test_the_filter_shows_only_past_eight_servers(member_user, count, filterable):
    menu = _menu(*(make_server(f"server-{n}") for n in range(count)), viewer=member_user)

    assert bool(menu.select_one(".tools-menu__filter input")) is filterable


def test_no_server_means_no_trigger(member_user):
    assert _menu(viewer=member_user).get_text(strip=True) == ""
    assert _menu(viewer=member_user).find() is None


def test_the_subtitle_can_follow_the_page(member_user):
    server = make_server("sentry")
    plain = _menu(server, viewer=member_user).select_one("#tools-menu-subtitle")
    switching = _menu(server, viewer=member_user, alt_subtitle="Elsewhere", alt_when="handsOff").select_one(
        "#tools-menu-subtitle"
    )

    assert [(span.string, span.get("x-show")) for span in plain.select("span")] == [("What a change affects", None)]
    assert [(span.string, span.get("x-show")) for span in switching.select("span")] == [
        ("What a change affects", "!(handsOff)"),
        ("Elsewhere", "handsOff"),
    ]


ONE_SKILL = {"skills/go/SKILL.md": skill()}


def _pool(user) -> list[Plugin]:
    return list(Plugin.objects.pool_for(user.pk))


def test_plugins_and_servers_share_one_list_sorted_by_name(member_user, admin_user):
    on_demand = LoadStatus.ON_DEMAND
    install_for_everyone(admin_user, ONE_SKILL, name="devkit")
    install_for_everyone(admin_user, ONE_SKILL, name="off", status=LoadStatus.DISABLED)
    install(member_user, ONE_SKILL, name="notes")
    install(member_user, ONE_SKILL, name="zeal", status=on_demand)
    servers = [
        make_server("grafana"),
        make_server("atlas", headers=ABSENT_TOKEN),
        make_server("jira", status=on_demand),
    ]

    groups = ComposerTools(servers, _pool(member_user), viewer=member_user).groups()

    assert [[row.name for row in group.rows] for group in groups] == [
        ["devkit", "grafana", "notes", "atlas"],
        ["jira", "zeal"],
    ]


def test_a_plugin_row_shows_what_loads_whose_it_is_and_its_own_switch(member_user, admin_user):
    files = {f"skills/s{n}/SKILL.md": skill() for n in range(3)} | {"commands/go.md": "Go", "hooks/hooks.json": "{}"}
    install_for_everyone(admin_user, files | plugin_json(name="devkit"), name="devkit")
    install(member_user, ONE_SKILL, name="notes")
    menu = _menu(viewer=member_user, plugins=_pool(member_user))

    devkit, notes = _row(menu, "devkit"), _row(menu, "notes")
    assert devkit.select_one(".tools-menu__meta").string == "3 skills · 1 command"
    assert (devkit.select_one(".tools-menu__tag"), notes.select_one(".tools-menu__tag").string) == (None, "Personal")
    switch = devkit.select_one("input[role=switch]")
    assert (switch[":checked"], switch["@change"]) == ("isPluginOn('devkit')", "togglePlugin('devkit')")
    assert "@keydown.enter.prevent" in switch.attrs


def test_a_plugin_that_loads_nothing_is_only_in_the_catalog(member_user):
    install(member_user, plugin_json(name="hooks"), name="hooks")
    tools = ComposerTools([], _pool(member_user), viewer=member_user)

    assert tools.plugin_payload() == [{"name": "hooks", "available": False, "is_default": True}]
    assert tools.groups() == []
    assert _menu(viewer=member_user, plugins=_pool(member_user)).find() is None


def test_only_the_admins_plugin_is_listed_under_a_shared_name(member_user, admin_user):
    install(member_user, ONE_SKILL, name="devkit")
    install_for_everyone(admin_user, ONE_SKILL, name="devkit", status=LoadStatus.ON_DEMAND)

    context = ComposerTools.chat_context(member_user, plugin_overrides={"devkit": "on", "gone": "on"})

    (row,) = [row for group in context["tools_groups"] for row in group.rows]
    assert (row.name, row.is_personal) == ("devkit", False)
    assert context["plugins_selected"] == ["devkit"]


def test_the_filter_counts_plugins_too(member_user):
    for number in range(5):
        install(member_user, ONE_SKILL, name=f"plugin-{number}")
    servers = [make_server(f"server-{number}") for number in range(4)]

    menu = _menu(*servers, viewer=member_user, plugins=_pool(member_user))
    fewer = _menu(*servers[1:], viewer=member_user, plugins=_pool(member_user))

    assert menu.select_one(".tools-menu__filter input")["placeholder"] == "Filter by name…"
    assert fewer.select_one(".tools-menu__filter input") is None


def test_the_head_links_both_settings_pages(member_user):
    head = _menu(make_server("sentry"), viewer=member_user).select_one(".tools-menu__head")

    assert head.h2.string == "Tools"
    assert [(link.get_text(strip=True), link["href"], link["target"]) for link in head.select("a")] == [
        ("Plugins", reverse("plugins:list"), "_blank"),
        ("MCP servers", reverse("mcp_connectors:list"), "_blank"),
    ]
