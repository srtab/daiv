from __future__ import annotations

from django.template.loader import render_to_string

import pytest
from mcp_connectors.icons import ServerIcon, resolve_icon
from mcp_connectors.models import MCPServer


def test_own_https_icon_wins():
    icon = resolve_icon(name="linear", url="https://mcp.linear.app/mcp", own_icon="https://x.test/i.png")
    assert icon == ServerIcon(src="https://x.test/i.png")


def test_own_data_image_icon_wins():
    assert resolve_icon(name="a", url="https://a.test", own_icon="data:image/png;base64,AA").src.startswith(
        "data:image/"
    )


@pytest.mark.parametrize("bad", ["http://x.test/i.png", "javascript:alert(1)", "data:text/html,hi"])
def test_unsafe_own_icon_is_ignored(bad):
    assert resolve_icon(name="zzz", url="https://zzz.test", own_icon=bad) == ServerIcon(letter="Z")


@pytest.mark.parametrize(
    ("url", "brand"),
    [
        ("https://mcp.linear.app/mcp", "linear"),
        ("https://mcp.notion.com/mcp", "notion"),
        ("https://mcp.figma.com/mcp", "figma"),
        ("https://mcp.sentry.dev/mcp?x=1", "sentry"),
        ("https://mcp.atlassian.com/v1/sse", "atlassian"),
        ("https://api.githubcopilot.com/mcp/", "github"),
    ],
)
def test_brand_by_host_beats_name(url, brand):
    assert resolve_icon(name="tickets", url=url) == ServerIcon(brand=brand)


@pytest.mark.parametrize(
    ("name", "brand"),
    [("grafana", "grafana"), ("postgres-ro", "postgresql"), ("gitlab", "gitlab"), ("jira-cloud", "jira")],
)
def test_brand_by_name_prefix(name, brand):
    assert resolve_icon(name=name, url="http://internal:8000/mcp") == ServerIcon(brand=brand)


def test_letter_fallback():
    assert resolve_icon(name="context7", url="https://mcp.context7.com/mcp") == ServerIcon(letter="C")


def test_display_icon_uses_the_server_fields():
    server = MCPServer(name="notion-docs", url="http://internal/mcp", icon="")
    assert server.display_icon == ServerIcon(brand="notion")
    server.icon = "https://internal/i.png"
    assert server.display_icon == ServerIcon(src="https://internal/i.png")


def test_template_renders_each_kind():
    def render(icon):
        return render_to_string("mcp_connectors/_server_icon.html", {"icon": icon, "size": "size-5"}).strip()

    assert (
        render(ServerIcon(src="https://x.test/i.png"))
        == '<img src="https://x.test/i.png" alt="" loading="lazy" class="size-5">'
    )
    assert "core/img/icons/linear.svg" in render(ServerIcon(brand="linear"))
    assert render(ServerIcon(letter="Z")) == "Z"
