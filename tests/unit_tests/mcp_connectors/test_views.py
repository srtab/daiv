from __future__ import annotations

import re
from unittest.mock import AsyncMock

from django.contrib.messages import get_messages
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

import pytest
from bs4 import BeautifulSoup
from mcp_connectors.models import MCPServer

from accounts.models import Role
from core.models import Provider, ProviderType
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.htmltree import ElementStack
from tests.unit_tests.plugins.helpers import install, install_for_everyone, plugin_json
from tests.unit_tests.translation_stub import ON_MEANINGS, catalog


def _global(name="g1"):
    return MCPServer.objects.create(
        name=name, scope=MCPServer.Visibility.GLOBAL, transport=MCPServer.Transport.HTTP, url="https://g.test/mcp"
    )


def _user_server(user, name="u1"):
    return MCPServer.objects.create(
        name=name,
        scope=MCPServer.Visibility.USER,
        user=user,
        transport=MCPServer.Transport.HTTP,
        url="https://u.test/mcp",
    )


def _create_post_data(name="srv", url="https://srv.test/mcp"):
    """Minimal valid create/edit POST body (with the empty headers formset management
    form). Deliberately has NO 'scope' key: scope is derived from the URL route, never
    from POST data. Add or override keys with ``| {...}``."""
    return {
        "name": name,
        "description": "",
        "transport": "http",
        "url": url,
        "status": "active",
        "tool_filter_mode": "none",
        "tool_filter_items": "",
        "headers-TOTAL_FORMS": "0",
        "headers-INITIAL_FORMS": "0",
        "headers-MIN_NUM_FORMS": "0",
        "headers-MAX_NUM_FORMS": "50",
    }


@pytest.mark.django_db
def test_list_requires_login(client):
    resp = client.get(reverse("mcp_connectors:list"))
    # Anonymous: redirected to login (default LoginRequiredMixin behavior)
    assert resp.status_code in (302, 403)


# --- Permission matrix tests ---


@pytest.mark.django_db
def test_member_sees_list_now(member_client):
    resp = member_client.get(reverse("mcp_connectors:list"))
    assert resp.status_code == 200  # was 403 before this feature


@pytest.mark.django_db
def test_member_can_create_personal_server(member_client, member_user):
    resp = member_client.post(
        reverse("mcp_connectors:create"),
        data={
            "name": "mine",
            "description": "",
            "transport": "http",
            "url": "https://u.test/mcp",
            "status": "active",
            "tool_filter_mode": "none",
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )
    assert resp.status_code == 302
    obj = MCPServer.objects.get(name="mine")
    assert obj.scope == MCPServer.Visibility.USER and obj.user_id == member_user.id


@pytest.mark.django_db
def test_member_can_open_a_global_servers_page(member_client):
    g = _global()
    resp = member_client.get(reverse("mcp_connectors:detail", args=[g.pk]))
    assert resp.status_code == 200


@pytest.mark.django_db
def test_member_gets_404_for_another_members_server(member_client, admin_user):
    other = _user_server(admin_user, name="theirs")
    resp = member_client.get(reverse("mcp_connectors:detail", args=[other.pk]))
    assert resp.status_code == 404
    assert b"theirs" not in resp.content


@pytest.mark.django_db
def test_admin_can_delete_member_server(admin_client, member_user):
    s = _user_server(member_user)
    resp = admin_client.post(reverse("mcp_connectors:delete", args=[s.pk]))
    assert resp.status_code == 302
    assert not MCPServer.objects.filter(pk=s.pk).exists()


@pytest.mark.django_db
def test_admin_can_open_a_member_servers_page(admin_client, member_user):
    s = _user_server(member_user)
    resp = admin_client.get(reverse("mcp_connectors:detail", args=[s.pk]))
    assert resp.status_code == 200


# The page's POST re-derives the object via ``scoped_get`` on its own code path (not the
# GET path, and distinct from the ``manageable_get`` path the toggle/delete/refresh
# tests cover), so the authorization must be asserted for the mutating verb too — a
# regression guarding only GET would let the write through. Each asserts the row is
# untouched, not just the status code.


@pytest.mark.django_db
def test_member_cannot_edit_global_via_post(member_client):
    g = _global(name="glob")
    data = _create_post_data(name="glob", url="https://changed.test/mcp")
    resp = member_client.post(reverse("mcp_connectors:detail", args=[g.pk]), data=data)
    assert resp.status_code == 403
    g.refresh_from_db()
    assert g.url == "https://g.test/mcp"  # write did not land


@pytest.mark.django_db
def test_member_cannot_edit_other_users_server_via_post(member_client, admin_user):
    other = _user_server(admin_user, name="theirs")
    data = _create_post_data(name="theirs", url="https://changed.test/mcp")
    resp = member_client.post(reverse("mcp_connectors:detail", args=[other.pk]), data=data)
    assert resp.status_code == 404
    other.refresh_from_db()
    assert other.url == "https://u.test/mcp"  # write did not land


@pytest.mark.django_db
def test_admin_cannot_edit_member_server_via_post(admin_client, member_user):
    s = _user_server(member_user, name="members-own")
    data = _create_post_data(name="members-own", url="https://changed.test/mcp")
    resp = admin_client.post(reverse("mcp_connectors:detail", args=[s.pk]), data=data)
    assert resp.status_code == 404  # oversight = manage only, not edit
    s.refresh_from_db()
    assert s.url == "https://u.test/mcp"  # write did not land


@pytest.mark.django_db
def test_another_admin_edits_a_service_accounts_server_and_rt_keeps_it(
    client, admin_user, django_user_model, service_account
):
    s = _user_server(service_account, name="rt-tracker")
    s.created_by = admin_user
    s.save()
    client.force_login(
        django_user_model.objects.create_user(username="admin2", email="admin2@test.com", role=Role.ADMIN)
    )
    data = _create_post_data(name="rt-tracker", url="https://srv.test/mcp")
    resp = client.post(reverse("mcp_connectors:detail", args=[s.pk]), data=data)
    assert resp.status_code == 302
    s.refresh_from_db()
    assert s.url == "https://srv.test/mcp"
    assert s.user_id == service_account.pk


@pytest.mark.django_db
def test_admin_edit_of_a_service_accounts_server_refuses_an_env_ref_header(admin_client, service_account):
    s = _user_server(service_account, name="rt-tracker")
    s.headers = [{"name": "Authorization", "mode": "literal", "value": "rt-secret"}]
    s.save()
    url = reverse("mcp_connectors:detail", args=[s.pk])

    assert 'value="env_ref"' not in admin_client.get(url).content.decode()
    data = _create_post_data(name="rt-tracker") | {
        "headers-TOTAL_FORMS": "1",
        "headers-0-name": "Authorization",
        "headers-0-mode": "env_ref",
        "headers-0-value": "HOST_SECRET",
    }
    resp = admin_client.post(url, data=data)

    assert resp.status_code == 400
    s.refresh_from_db()
    assert s.headers == [{"name": "Authorization", "mode": "literal", "value": "rt-secret"}]


@pytest.mark.django_db
def test_member_gets_403_for_a_service_accounts_server(member_client, service_account):
    s = _user_server(service_account, name="rt-tracker")
    url = reverse("mcp_connectors:detail", args=[s.pk])
    assert member_client.get(url).status_code == 403
    resp = member_client.post(url, data=_create_post_data(name="rt-tracker", url="https://changed.test/mcp"))
    assert resp.status_code == 403
    s.refresh_from_db()
    assert s.url == "https://u.test/mcp"


# --- Create view tests ---


@pytest.mark.django_db
def test_create_get_renders_form(client, admin_user):
    client.force_login(admin_user)
    resp = client.get(reverse("mcp_connectors:create"))
    assert resp.status_code == 200
    assert b'name="name"' in resp.content


@pytest.mark.django_db
def test_create_get_transport_control_has_no_blank_option(client, admin_user):
    """``MCPServer.transport`` has no model default, so Django's ``formfield()`` injects a blank
    ``('', '---------')`` choice; the transport select offers only the real ones."""
    client.force_login(admin_user)
    resp = client.get(reverse("mcp_connectors:create"))
    assert resp.status_code == 200
    select = re.search(r'<select name="transport".*?</select>', resp.content.decode(), re.S).group(0)
    assert re.findall(r'<option value="([^"]*)"', select) == [value for value, _label in MCPServer.Transport.choices]


@pytest.mark.django_db
def test_create_get_exposes_add_header_affordance(client, admin_user):
    """The Headers section must ship an empty-form template + an add-row control.

    With ``extra=0`` and no initial rows, the create form renders zero header
    forms; without an ``empty_form`` template and an "Add header" button the
    section is permanently blank and uneditable.
    """
    client.force_login(admin_user)
    resp = client.get(reverse("mcp_connectors:create"))
    assert resp.status_code == 200
    # The empty-form template JS clones to create new rows.
    assert b"headers-__prefix__-name" in resp.content
    # A user-visible control to add a header row.
    assert b"Add header" in resp.content


@pytest.mark.django_db
def test_cancel_link_is_scope_aware(admin_client):
    def cancel_href(query=""):
        body = admin_client.get(reverse("mcp_connectors:create") + query).content.decode()
        return re.search(r'<a href="([^"]*)"[^>]*>Cancel</a>', body).group(1)

    assert cancel_href() == reverse("mcp_connectors:list")
    assert cancel_href("?scope=global") == reverse("mcp_connectors:list") + "?scope=global"


@pytest.mark.django_db
def test_edit_custom_updates_fields(client, admin_user):
    obj = MCPServer.objects.create(name="ed", transport="http", url="http://old.test")
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:detail", args=[obj.pk]),
        data={
            "name": "ed",
            "transport": "http",
            "url": "http://new.test",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )
    assert resp.status_code == 302
    obj.refresh_from_db()
    assert obj.url == "http://new.test"


@pytest.mark.django_db
def test_edit_get_renders_existing_headers_blanked_and_marked(client, admin_user):
    """Edit GET renders each stored header as a server-rendered (``data-initial``)
    row with the header name shown, and blanks the literal value so the stored
    secret is never echoed into the HTML. A blanked literal value input carries a
    "Keep existing value" placeholder so the empty box reads as "stored", not "unset".
    An ``env_ref`` value is not a secret: it is shown verbatim and gets no such
    placeholder.
    """
    obj = MCPServer.objects.create(
        name="hdrs",
        transport="http",
        url="http://x.test",
        headers=[
            {"name": "Authorization", "mode": "literal", "value": "Bearer super-secret"},
            {"name": "X-Env", "mode": "env_ref", "value": "MY_TOKEN"},
        ],
    )
    client.force_login(admin_user)
    resp = client.get(reverse("mcp_connectors:detail", args=[obj.pk]))
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "data-initial" in body  # server-rendered row marker the JS remove() relies on
    assert "Authorization" in body
    assert "Bearer super-secret" not in body  # literal value blanked, not leaked
    # The blanked literal advertises that a value is stored; the env_ref name shows verbatim.
    assert "Keep existing value" in body
    assert "MY_TOKEN" in body
    # The placeholder lands on a header value input (the blanked literal), and only there:
    # the env_ref value input, which shows its name, is not marked.
    value_inputs = re.findall(r"<input[^>]*\bname=\"headers-\d+-value\"[^>]*>", body)
    assert len(value_inputs) == 2
    assert sum("Keep existing value" in tag for tag in value_inputs) == 1
    # Header values are secret-ish: browser autofill/save is disabled on every value input.
    assert all('autocomplete="off"' in tag for tag in value_inputs)


@pytest.mark.django_db
def test_edit_post_adds_removes_and_preserves_headers(client, admin_user):
    """The edit round-trip through the view: a blank literal preserves the stored
    (encrypted) value, a DELETE'd row is dropped, and a new row is added — all in
    one POST with INITIAL_FORMS>0. This is the primary user story of the change.
    """
    obj = MCPServer.objects.create(
        name="rt",
        transport="http",
        url="http://rt.test",
        headers=[
            {"name": "Authorization", "mode": "literal", "value": "keep-secret"},
            {"name": "X-Old", "mode": "literal", "value": "drop-me"},
        ],
    )
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:detail", args=[obj.pk]),
        data={
            "name": "rt",
            "transport": "http",
            "url": "http://rt.test",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
            "headers-TOTAL_FORMS": "3",
            "headers-INITIAL_FORMS": "2",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
            # index 0: existing literal, blank value → preserve stored secret
            "headers-0-name": "Authorization",
            "headers-0-mode": "literal",
            "headers-0-value": "",
            # index 1: existing header marked for deletion → dropped
            "headers-1-name": "X-Old",
            "headers-1-mode": "literal",
            "headers-1-value": "",
            "headers-1-DELETE": "on",
            # index 2: brand-new added row → persisted
            "headers-2-name": "X-New",
            "headers-2-mode": "literal",
            "headers-2-value": "fresh",
        },
    )
    assert resp.status_code == 302
    obj.refresh_from_db()
    assert obj.headers == [
        {"name": "Authorization", "mode": "literal", "value": "keep-secret"},
        {"name": "X-New", "mode": "literal", "value": "fresh"},
    ]


@pytest.mark.django_db
def test_edit_builtin_full_form_persists(client, admin_user):
    obj = MCPServer.objects.create(
        name="bi", source=MCPServer.Source.BUILTIN, transport="http", url="https://mcp.sentry.dev/mcp"
    )
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:detail", args=[obj.pk]),
        data={
            "name": "bi",
            "description": "repointed at on-prem bridge",
            "transport": "http",
            "url": "https://bridge.internal/mcp",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )
    assert resp.status_code == 302
    obj = MCPServer.objects.get(name="bi")
    assert obj.url == "https://bridge.internal/mcp"
    assert obj.description == "repointed at on-prem bridge"
    assert obj.source == MCPServer.Source.BUILTIN  # source untouched


@pytest.mark.django_db
def test_edit_builtin_rename_rejected(client, admin_user):
    obj = MCPServer.objects.create(
        name="bi", source=MCPServer.Source.BUILTIN, transport="http", url="https://mcp.sentry.dev/mcp"
    )
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:detail", args=[obj.pk]),
        data={
            "name": "renamed",
            "transport": "http",
            "url": "https://mcp.sentry.dev/mcp",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )
    assert resp.status_code == 400
    assert MCPServer.objects.filter(name="bi").exists()


@pytest.mark.django_db
def test_delete_get_renders_confirm(client, admin_user):
    obj = MCPServer.objects.create(name="delc", transport="http", url="http://x.test")
    client.force_login(admin_user)
    resp = client.get(reverse("mcp_connectors:delete", args=[obj.pk]))
    assert resp.status_code == 200
    assert b"delc" in resp.content


@pytest.mark.django_db
def test_delete_custom_succeeds(client, admin_user):
    obj = MCPServer.objects.create(name="del", transport="http", url="http://x.test")
    client.force_login(admin_user)
    resp = client.post(reverse("mcp_connectors:delete", args=[obj.pk]))
    assert resp.status_code == 302
    assert not MCPServer.objects.filter(name="del").exists()


@pytest.mark.django_db
def test_delete_builtin_redirects_with_error(client, admin_user):
    obj = MCPServer.objects.create(name="bi", source=MCPServer.Source.BUILTIN, transport="http", url="builtin://bi")
    client.force_login(admin_user)
    resp = client.post(reverse("mcp_connectors:delete", args=[obj.pk]))
    assert resp.status_code == 302
    assert MCPServer.objects.filter(name="bi").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "post"])
def test_builtin_delete_redirects_to_its_page(admin_client, method):
    obj = MCPServer.objects.create(name="bi2", source=MCPServer.Source.BUILTIN, transport="http", url="builtin://bi2")
    resp = getattr(admin_client, method)(reverse("mcp_connectors:delete", args=[obj.pk]), follow=True)
    assert resp.redirect_chain[-1][0] == reverse("mcp_connectors:detail", args=[obj.pk])
    assert "Built-in MCP servers cannot be deleted." in [str(m) for m in resp.context["messages"]]


@pytest.mark.django_db
def test_set_status_cycles_through_values(client, admin_user):
    obj = MCPServer.objects.create(name="t", transport="http", url="http://x.test", status=MCPServer.Status.ACTIVE)
    client.force_login(admin_user)
    resp = client.post(reverse("mcp_connectors:set_status", args=[obj.pk]), {"status": "disabled"})
    assert resp.status_code == 302
    obj.refresh_from_db()
    assert obj.status == MCPServer.Status.DISABLED
    resp = client.post(reverse("mcp_connectors:set_status", args=[obj.pk]), {"status": "active"})
    assert resp.status_code == 302
    obj.refresh_from_db()
    assert obj.status == MCPServer.Status.ACTIVE


@pytest.mark.django_db
def test_test_endpoint_invokes_services_with_payload(client, admin_user, monkeypatch):
    captured = {}

    async def fake_test_connection(payload):
        captured["payload"] = payload
        return {"ok": True, "tools": [{"name": "x", "description": ""}]}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:test"),
        data={
            "transport": "http",
            "url": "http://demo.test",
            "headers-TOTAL_FORMS": "1",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
            "headers-0-name": "X",
            "headers-0-mode": "literal",
            "headers-0-value": "v",
        },
    )
    assert resp.status_code == 200
    assert captured["payload"]["transport"] == "http"
    assert captured["payload"]["url"] == "http://demo.test"
    assert captured["payload"]["headers"] == [{"name": "X", "mode": "literal", "value": "v"}]
    body = resp.json()
    assert body["ok"] is True
    assert body["tools"][0]["name"] == "x"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("transport", "url", "error"),
    [
        ("http", "", "This field cannot be blank."),
        ("http", "mcp.example.com/mcp", "Enter a valid http(s) URL, e.g. http://mcp-server:8000/mcp."),
        ("http", "http://" + "a" * 2048, "Ensure this value has at most 2048 characters (it has 2055)."),
        ("stdio", "http://demo.test", "Value 'stdio' is not a valid choice."),
    ],
    ids=["blank-url", "scheme-less-url", "too-long-url", "unknown-transport"],
)
def test_test_endpoint_rejects_an_invalid_target_without_probing(
    client, admin_user, monkeypatch, transport, url, error
):
    called = {}

    async def fake_test_connection(payload):
        called["invoked"] = True
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:test"),
        data={
            "transport": transport,
            "url": url,
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )

    assert resp.status_code == 400
    assert resp.json() == {"ok": False, "error": error}
    assert "invoked" not in called


@pytest.mark.django_db
def test_test_endpoint_failure_returns_200_not_502(client, admin_user, monkeypatch):
    """A failed probe is a successful *operation* that reports a negative result:
    it must return HTTP 200 with {ok: False}, not a 5xx. A 5xx would log as a
    Django server error (Bad Gateway noise) and can be swallowed by a reverse
    proxy before the JSON body reaches the browser."""

    async def fake_test_connection(payload):
        return {"ok": False, "error": "HTTP 401 Unauthorized for url 'http://demo.test'"}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:test"),
        data={
            "transport": "http",
            "url": "http://demo.test",
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "401 Unauthorized" in body["error"]


@pytest.mark.django_db
def test_edit_get_passes_discovered_tools_into_form(client, admin_user):
    obj = MCPServer.objects.create(
        name="dt3",
        transport="http",
        url="http://x.test",
        tool_filter_mode="allow",
        tool_filter_items=["alpha"],
        discovered_tools=[
            {"name": "alpha", "description": "the first letter"},
            {"name": "beta", "description": "the second"},
        ],
    )
    client.force_login(admin_user)
    resp = client.get(reverse("mcp_connectors:detail", args=[obj.pk]))
    assert resp.status_code == 200
    assert b'type="checkbox"' in resp.content
    assert b"alpha" in resp.content
    assert b"beta" in resp.content
    assert b'data-tool-name="alpha"' in resp.content


@pytest.mark.django_db
def test_edit_get_renders_read_only_pills(client, admin_user):
    obj = MCPServer.objects.create(
        name="pills",
        transport="http",
        url="http://p.test",
        tool_filter_mode="allow",
        tool_filter_items=["reader"],
        discovered_tools=[
            {"name": "reader", "description": "", "read_only": True},
            {"name": "writer", "description": "", "read_only": False},
            {"name": "unknown", "description": "", "read_only": None},
        ],
    )
    client.force_login(admin_user)
    resp = client.get(reverse("mcp_connectors:detail", args=[obj.pk]))
    assert resp.status_code == 200
    assert b"mcp-tool-row__pill--ro" in resp.content
    assert b"mcp-tool-row__pill--rw" in resp.content
    assert resp.content.count(b"mcp-tool-row__pill--") == 2


@pytest.mark.django_db
def test_edit_post_preserves_multiple_checkbox_selections(client, admin_user):
    obj = MCPServer.objects.create(
        name="multi",
        transport="http",
        url="http://multi.test",
        tool_filter_mode="allow",
        tool_filter_items=["seed"],
        discovered_tools=[
            {"name": "alpha", "description": ""},
            {"name": "beta", "description": ""},
            {"name": "gamma", "description": ""},
        ],
    )
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:detail", args=[obj.pk]),
        data={
            "name": "multi",
            "transport": "http",
            "url": "http://multi.test",
            "status": "active",
            "tool_filter_mode": "allow",
            "tool_filter_items": ["alpha", "beta", "gamma"],
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )
    assert resp.status_code == 302
    obj = MCPServer.objects.get(name="multi")
    assert sorted(obj.tool_filter_items) == ["alpha", "beta", "gamma"]


@pytest.mark.django_db
def test_edit_post_triggers_tool_sync(client, admin_user, monkeypatch):
    obj = MCPServer.objects.create(name="synced", transport="http", url="http://old.test")
    called = {}

    def fake_sync(server):
        called["name"] = server.name
        return {"ok": True, "count": 0}

    monkeypatch.setattr("mcp_connectors.views.services.sync_discovered_tools", fake_sync)
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:detail", args=[obj.pk]),
        data={
            "name": "synced",
            "transport": "http",
            "url": "http://new.test",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )
    assert resp.status_code == 302
    assert called["name"] == "synced"


@pytest.mark.django_db
def test_create_post_triggers_tool_sync(client, admin_user, monkeypatch):
    called = {}

    def fake_sync(server):
        called["name"] = server.name
        return {"ok": True, "count": 0}

    monkeypatch.setattr("mcp_connectors.views.services.sync_discovered_tools", fake_sync)
    client.force_login(admin_user)
    data = _create_post_data(name="synced-create", url="http://from-ui.test/mcp") | {"scope": "global"}
    resp = client.post(reverse("mcp_connectors:create"), data=data)
    assert resp.status_code == 302
    assert resp.url == _detail(MCPServer.objects.get(name="synced-create"))
    assert called["name"] == "synced-create"


@pytest.mark.django_db
def test_edit_post_warns_when_sync_fails(client, admin_user, monkeypatch):
    """A failed on-save probe adds a soft warning flash but the save still succeeds."""
    obj = MCPServer.objects.create(name="warned", transport="http", url="http://old.test")
    monkeypatch.setattr("mcp_connectors.views.services.sync_discovered_tools", lambda s: {"ok": False, "error": "boom"})
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:detail", args=[obj.pk]),
        data={
            "name": "warned",
            "transport": "http",
            "url": "http://new.test",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )
    assert resp.status_code == 302  # save still succeeded
    obj = MCPServer.objects.get(name="warned")
    assert obj.url == "http://new.test"  # the edit persisted
    msgs = [(m.level_tag, str(m)) for m in get_messages(resp.wsgi_request)]
    assert any(tag == "warning" and "boom" in text for tag, text in msgs)


@pytest.mark.django_db
def test_edit_post_refuses_when_headers_undecryptable(client, admin_user):
    """POST on a row whose ciphertext can't be decoded must not overwrite it with an empty list."""
    obj = MCPServer.objects.create(
        name="locked",
        transport="http",
        url="http://locked.test",
        headers=[{"name": "X-T", "mode": "literal", "value": "secret"}],
    )
    MCPServer.objects.filter(pk=obj.pk).update(_headers_encrypted="not-a-fernet-token")
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:detail", args=[obj.pk]),
        data={
            "name": "locked",
            "transport": "http",
            "url": "http://new.test",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
        follow=False,
    )
    assert resp.status_code == 302
    assert reverse("mcp_connectors:detail", args=[obj.pk]) in resp["Location"]
    obj.refresh_from_db()
    assert obj.url == "http://locked.test"
    assert obj._headers_encrypted == "not-a-fernet-token"


@pytest.mark.django_db
def test_create_rejects_reserved_name(client, admin_user):
    """Names that collide with non-slug URL segments (e.g. 'new', 'test') are rejected."""
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:create"),
        data={
            "name": "new",
            "transport": "http",
            "url": "http://x.test",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
            "headers-TOTAL_FORMS": "0",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
        },
    )
    assert resp.status_code == 400
    assert not MCPServer.objects.filter(name="new").exists()


@pytest.mark.django_db
def test_test_endpoint_reuses_stored_headers_for_existing_server(client, admin_user, monkeypatch):
    """Re-testing a saved server must not drop a preserved (blanked) literal secret header —
    the edit form always blanks literal values on render, so a straight passthrough of the
    formset would probe without the real header and report a false failure."""
    MCPServer.objects.create(
        name="rt-test",
        transport="http",
        url="http://rt-test.test",
        headers=[{"name": "Authorization", "mode": "literal", "value": "real-secret"}],
    )
    captured = {}

    async def fake_test_connection(payload):
        captured["payload"] = payload
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    client.force_login(admin_user)
    resp = client.post(
        reverse("mcp_connectors:test") + "?scope=global",
        data={
            "name": "rt-test",
            "transport": "http",
            "url": "http://rt-test.test",
            "headers-TOTAL_FORMS": "1",
            "headers-INITIAL_FORMS": "1",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
            "headers-0-name": "Authorization",
            "headers-0-mode": "literal",
            "headers-0-value": "",
        },
    )
    assert resp.status_code == 200
    assert captured["payload"]["headers"] == [{"name": "Authorization", "mode": "literal", "value": "real-secret"}]


@pytest.mark.django_db
def test_create_form_renders_test_connection_button(member_client):
    resp = member_client.get(reverse("mcp_connectors:create"))
    assert resp.status_code == 200
    body = resp.content.decode()
    connection = re.search(r'<section[^>]*aria-labelledby="mcp-connection-title".*?</section>', body, re.S).group(0)
    assert '@click="test()"' in connection
    assert "Test again" in connection
    assert "mcp-server-page.js" in body


@pytest.mark.django_db
def test_refresh_tools_triggers_sync_and_redirects(client, admin_user, monkeypatch):
    obj = MCPServer.objects.create(name="rf-ok", transport="http", url="http://x.test")
    called = {}

    def fake_sync(server):
        called["name"] = server.name
        return {"ok": True, "count": 3}

    monkeypatch.setattr("mcp_connectors.views.services.sync_discovered_tools", fake_sync)
    client.force_login(admin_user)
    resp = client.post(reverse("mcp_connectors:refresh_tools", args=[obj.pk]))
    assert resp.status_code == 302
    assert resp.url == reverse("mcp_connectors:list")
    assert called["name"] == "rf-ok"


@pytest.mark.django_db
@pytest.mark.parametrize(("route", "data"), [("refresh_tools", {}), ("set_status", {"status": "disabled"})])
def test_refresh_redirects_to_safe_next(admin_client, monkeypatch, route, data):
    obj = _global()
    monkeypatch.setattr("mcp_connectors.views.services.sync_discovered_tools", lambda s: {"ok": True, "count": 0})
    detail_url = reverse("mcp_connectors:detail", args=[obj.pk])
    url = reverse(f"mcp_connectors:{route}", args=[obj.pk])

    assert admin_client.post(url, data | {"next": detail_url}).url == detail_url
    assert admin_client.post(url, data | {"next": "https://evil.test/"}).url == reverse("mcp_connectors:list")
    assert admin_client.post(url, data | {"next": "edit"}).url == reverse("mcp_connectors:list")


@pytest.mark.django_db
def test_refresh_tools_reports_sync_failure(client, admin_user, monkeypatch):
    """A failed sync (``ok=False``) flashes an error and still redirects to the list
    without crashing — exercises the view's ``messages.error`` branch."""
    obj = MCPServer.objects.create(name="rf-bad", transport="http", url="http://x.test")
    monkeypatch.setattr("mcp_connectors.views.services.sync_discovered_tools", lambda s: {"ok": False, "error": "boom"})
    client.force_login(admin_user)
    resp = client.post(reverse("mcp_connectors:refresh_tools", args=[obj.pk]))
    assert resp.status_code == 302
    assert resp.url == reverse("mcp_connectors:list")
    stored = list(get_messages(resp.wsgi_request))
    assert any(m.level_tag == "error" for m in stored)


# --- Test endpoint member-scoping tests (Fix 1) ---


@pytest.mark.django_db
def test_test_endpoint_member_env_ref_rejected(member_client, monkeypatch):
    """A member POSTing a header with mode=env_ref must get 400 and NOT trigger test_connection.

    The formset is built with literal_only=True for non-admins, so env_ref is not a
    valid mode choice — the formset fails validation before the connection is attempted."""
    called = {}

    async def fake_test_connection(payload):
        called["invoked"] = True
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    resp = member_client.post(
        reverse("mcp_connectors:test"),
        data={
            "transport": "http",
            "url": "http://demo.test",
            "headers-TOTAL_FORMS": "1",
            "headers-INITIAL_FORMS": "0",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
            "headers-0-name": "Authorization",
            "headers-0-mode": "env_ref",
            "headers-0-value": "MY_SECRET_ENV",
        },
    )
    assert resp.status_code == 400
    assert "invoked" not in called, "test_connection must NOT be called when formset is invalid"


@pytest.mark.django_db
def test_test_endpoint_member_cannot_borrow_global_secret(member_client, member_user, monkeypatch):
    """A member POSTing name=<global server> must NOT receive the global's stored secret.

    _resolve_borrowable for a non-admin resolves only scope=user rows owned by the
    requesting user — a global row named 'shared' is invisible to a member."""
    MCPServer.objects.create(
        name="shared",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://shared.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "global-secret"}],
    )
    captured = {}

    async def fake_test_connection(payload):
        captured["payload"] = payload
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    resp = member_client.post(
        reverse("mcp_connectors:test"),
        data={
            "name": "shared",
            "transport": "http",
            "url": "http://shared.test/mcp",
            "headers-TOTAL_FORMS": "1",
            "headers-INITIAL_FORMS": "1",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
            "headers-0-name": "Authorization",
            "headers-0-mode": "literal",
            "headers-0-value": "",  # blank → triggers the preserve-stored merge/borrow path
        },
    )
    assert resp.status_code == 200
    # The global server's stored secret must not appear in the probe headers.
    # With INITIAL_FORMS=1 and a blank literal value the view invokes _resolve_borrowable;
    # since "shared" is GLOBAL, a member gets no borrow → the blank literal is dropped or
    # stays empty, so "global-secret" must be absent.  If _resolve_borrowable were broken
    # and resolved the global for a member, the blank row would be filled with "global-secret"
    # and this assertion would fail — making it a load-bearing security check.
    header_values = [h.get("value") for h in captured["payload"]["headers"]]
    assert "global-secret" not in header_values


@pytest.mark.django_db
def test_test_endpoint_member_can_borrow_own_user_server_secret(member_client, member_user, monkeypatch):
    """A member can borrow their own user-scoped server's stored secret by name."""
    MCPServer.objects.create(
        name="mine",
        scope=MCPServer.Visibility.USER,
        user=member_user,
        transport=MCPServer.Transport.HTTP,
        url="http://mine.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "member-secret"}],
    )
    captured = {}

    async def fake_test_connection(payload):
        captured["payload"] = payload
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    resp = member_client.post(
        reverse("mcp_connectors:test"),
        data={
            "name": "mine",
            "transport": "http",
            "url": "http://mine.test/mcp",
            "headers-TOTAL_FORMS": "1",
            "headers-INITIAL_FORMS": "1",
            "headers-MIN_NUM_FORMS": "0",
            "headers-MAX_NUM_FORMS": "50",
            "headers-0-name": "Authorization",
            "headers-0-mode": "literal",
            "headers-0-value": "",  # blank → preserve stored
        },
    )
    assert resp.status_code == 200
    # The member's own stored secret must be reused in the probe.
    header_values = [h.get("value") for h in captured["payload"]["headers"]]
    assert "member-secret" in header_values


def _probe_data(name, *, value=""):
    """POST body for the "Test connection" endpoint borrowing ``name``'s stored
    header (blank literal value → triggers the preserve-stored/borrow path)."""
    return {
        "name": name,
        "transport": "http",
        "url": "http://probe.test/mcp",
        "headers-TOTAL_FORMS": "1",
        "headers-INITIAL_FORMS": "1",
        "headers-MIN_NUM_FORMS": "0",
        "headers-MAX_NUM_FORMS": "50",
        "headers-0-name": "Authorization",
        "headers-0-mode": "literal",
        "headers-0-value": value,
    }


@pytest.mark.django_db
def test_test_endpoint_admin_borrows_global_secret(admin_client, monkeypatch):
    """An admin borrows a global server's stored secret by name — the common case."""
    MCPServer.objects.create(
        name="shared",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://shared.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "global-secret"}],
    )
    captured = {}

    async def fake_test_connection(payload):
        captured["payload"] = payload
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    resp = admin_client.post(reverse("mcp_connectors:test") + "?scope=global", data=_probe_data("shared"))
    assert resp.status_code == 200
    assert "global-secret" in [h.get("value") for h in captured["payload"]["headers"]]


def _same_named_rows(name, *, admin_user, member_user):
    MCPServer.objects.create(
        name=name,
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://global.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "global-secret"}],
    )
    for owner, secret in ((admin_user, "admin-secret"), (member_user, "member-secret")):
        MCPServer.objects.create(
            name=name,
            scope=MCPServer.Visibility.USER,
            user=owner,
            transport=MCPServer.Transport.HTTP,
            url="http://user.test/mcp",
            headers=[{"name": "Authorization", "mode": "literal", "value": secret}],
        )


def _probed_header_values(client, query, name, monkeypatch):
    captured = {}

    async def fake_test_connection(payload):
        captured["payload"] = payload
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    resp = client.post(reverse("mcp_connectors:test") + query, data=_probe_data(name))
    assert resp.status_code == 200
    return [h.get("value") for h in captured["payload"]["headers"]]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("query", "borrowed"), [("?scope=global", "global-secret"), ("?scope=user", "admin-secret"), ("", "admin-secret")]
)
def test_test_endpoint_admin_borrows_only_from_the_probes_scope(
    admin_client, admin_user, member_user, monkeypatch, query, borrowed
):
    _same_named_rows("dup", admin_user=admin_user, member_user=member_user)

    values = _probed_header_values(admin_client, query, "dup", monkeypatch)

    assert borrowed in values
    assert ({"global-secret", "admin-secret", "member-secret"} - {borrowed}).isdisjoint(values)


@pytest.mark.django_db
def test_test_endpoint_admin_personal_probe_never_borrows_a_global_secret(admin_client, member_user, monkeypatch):
    """An admin testing a member's personal "dup" must not send the global "dup" secret to the member's URL."""
    MCPServer.objects.create(
        name="dup",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://global.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "global-secret"}],
    )

    values = _probed_header_values(admin_client, "?scope=user", "dup", monkeypatch)

    assert "global-secret" not in values


@pytest.mark.django_db
def test_test_endpoint_member_global_scope_is_still_a_personal_probe(member_client, member_user, monkeypatch):
    MCPServer.objects.create(
        name="dup",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://global.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "global-secret"}],
    )

    values = _probed_header_values(member_client, "?scope=global", "dup", monkeypatch)

    assert "global-secret" not in values


@pytest.mark.django_db
def test_test_endpoint_admin_cannot_borrow_other_members_secret(admin_client, member_user, monkeypatch):
    """An admin must NOT borrow another member's personal-server secret, even absent a
    global of the same name. Personal secrets stay private to their owner, matching the
    per-user isolation the runtime enforces (an admin's own run never loads member rows)."""
    MCPServer.objects.create(
        name="theirs",
        scope=MCPServer.Visibility.USER,
        user=member_user,
        transport=MCPServer.Transport.HTTP,
        url="http://theirs.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "member-secret"}],
    )
    captured = {}

    async def fake_test_connection(payload):
        captured["payload"] = payload
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    resp = admin_client.post(reverse("mcp_connectors:test"), data=_probe_data("theirs"))
    assert resp.status_code == 200
    # No global "theirs" and the admin does not own it → nothing to borrow.
    assert "member-secret" not in [h.get("value") for h in captured["payload"]["headers"]]


@pytest.mark.django_db
def test_test_endpoint_borrows_a_service_accounts_secret_for_an_admin(admin_client, service_account, monkeypatch):
    MCPServer.objects.create(
        name="tracker",
        scope=MCPServer.Visibility.USER,
        user=service_account,
        transport=MCPServer.Transport.HTTP,
        url="http://tracker.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "owner-secret"}],
    )

    values = _probed_header_values(admin_client, f"?scope=user&owner={service_account.pk}", "tracker", monkeypatch)

    assert "owner-secret" in values


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("viewer", "owner", "status"),
    [("member_client", "service_account", 403), ("admin_client", "member_user", 404)],
    ids=["member-on-service-account", "admin-on-a-person"],
)
def test_test_endpoint_refuses_an_owner_as_the_create_page_does(request, monkeypatch, viewer, owner, status):
    owner_user = request.getfixturevalue(owner)
    MCPServer.objects.create(
        name="tracker",
        scope=MCPServer.Visibility.USER,
        user=owner_user,
        transport=MCPServer.Transport.HTTP,
        url="http://tracker.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "owner-secret"}],
    )
    probe = AsyncMock(return_value={"ok": True, "tools": []})
    monkeypatch.setattr("mcp_connectors.views.services.test_connection", probe)

    response = request.getfixturevalue(viewer).post(
        reverse("mcp_connectors:test") + f"?scope=user&owner={owner_user.pk}", data=_probe_data("tracker")
    )

    assert response.status_code == status
    probe.assert_not_called()


@pytest.mark.django_db
def test_test_endpoint_undecryptable_borrow_returns_400(member_client, member_user, monkeypatch):
    """If the row whose secret would be borrowed has undecryptable headers, the probe is
    refused with a 400 rather than silently proceeding without the secret (which would
    misattribute the failure to the remote server)."""
    s = MCPServer.objects.create(
        name="mine",
        scope=MCPServer.Visibility.USER,
        user=member_user,
        transport=MCPServer.Transport.HTTP,
        url="http://mine.test/mcp",
        headers=[{"name": "Authorization", "mode": "literal", "value": "member-secret"}],
    )
    MCPServer.objects.filter(pk=s.pk).update(_headers_encrypted="not-a-fernet-token")
    called = {}

    async def fake_test_connection(payload):
        called["invoked"] = True
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    resp = member_client.post(reverse("mcp_connectors:test"), data=_probe_data("mine"))
    assert resp.status_code == 400
    assert "invoked" not in called  # never probed without the secret


# --- Manage-action authorization (toggle / delete / refresh via manageable_get) ---


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["set_status", "delete", "refresh_tools"])
def test_member_cannot_manage_global(member_client, route):
    """A member cannot set_status/delete/refresh a global server (admin-only) → 403."""
    g = _global(name="glob")
    data = {"status": "disabled"} if route == "set_status" else {}
    resp = member_client.post(reverse(f"mcp_connectors:{route}", args=[g.pk]), data)
    assert resp.status_code == 403
    assert MCPServer.objects.filter(pk=g.pk).exists()  # delete had no effect
    if route == "set_status":
        g.refresh_from_db()
        assert g.status == MCPServer.Status.ACTIVE  # set_status had no effect


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["set_status", "delete", "refresh_tools"])
def test_member_cannot_manage_other_users_server(member_client, admin_user, route):
    """A member cannot set_status/delete/refresh another user's personal server → 404."""
    other = _user_server(admin_user, name="theirs")
    data = {"status": "disabled"} if route == "set_status" else {}
    resp = member_client.post(reverse(f"mcp_connectors:{route}", args=[other.pk]), data)
    assert resp.status_code == 404
    assert MCPServer.objects.filter(pk=other.pk).exists()  # delete had no effect
    if route == "set_status":
        other.refresh_from_db()
        assert other.status == MCPServer.Status.ACTIVE  # set_status had no effect


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["set_status", "delete", "refresh_tools"])
def test_member_gets_403_managing_a_service_accounts_server(member_client, service_account, route):
    s = _user_server(service_account, name="rt-tracker")
    data = {"status": "disabled"} if route == "set_status" else {}
    resp = member_client.post(reverse(f"mcp_connectors:{route}", args=[s.pk]), data)
    assert resp.status_code == 403
    s.refresh_from_db()
    assert s.status == MCPServer.Status.ACTIVE


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("route", "data", "message"),
    [
        ("set_status", {"status": "disabled"}, "MCP server 'rt-tracker' set to 'Disabled'."),
        ("delete", {}, "MCP server 'rt-tracker' deleted."),
        ("refresh_tools", {}, "Refreshed tools for 'rt-tracker' (0 found)."),
    ],
)
def test_admin_manages_a_service_accounts_server(admin_client, service_account, route, data, message):
    s = _user_server(service_account, name="rt-tracker")
    resp = admin_client.post(reverse(f"mcp_connectors:{route}", args=[s.pk]), data)
    assert resp.status_code == 302
    assert [str(m) for m in get_messages(resp.wsgi_request)] == [message]


# --- Split views: global page + scope-from-entry-point ---


@pytest.mark.django_db
def test_global_list_redirects_to_scope_filter(admin_client):
    resp = admin_client.get(reverse("mcp_connectors:global_list"))
    assert resp.status_code == 302
    assert resp["Location"] == reverse("mcp_connectors:list") + "?scope=global"


@pytest.mark.django_db
def test_global_create_redirects(admin_client):
    resp = admin_client.get(reverse("mcp_connectors:global_create"))
    assert resp.status_code == 302
    assert resp["Location"] == reverse("mcp_connectors:create") + "?scope=global"


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["global_list", "global_create"])
def test_global_redirects_need_sign_in(client, route):
    resp = client.get(reverse(f"mcp_connectors:{route}"))
    assert resp.status_code == 302
    assert "login" in resp["Location"]


# --- The create page ---


def _create(query=""):
    return reverse("mcp_connectors:create") + query


_ENV_REF_HEADER = {
    "headers-TOTAL_FORMS": "1",
    "headers-0-name": "Authorization",
    "headers-0-mode": "env_ref",
    "headers-0-value": "HOST_SECRET",
}


def _checked_scopes(body):
    radios = re.findall(r'<input[^>]*name="scope"[^>]*>', body)
    return [re.search(r'value="(\w+)"', radio).group(1) for radio in radios if re.search(r"\schecked\b", radio)]


@pytest.mark.django_db
def test_create_shows_who_its_for_to_admin_only(admin_client, member_client):
    admin_body = admin_client.get(_create()).content.decode()
    member_body = member_client.get(_create()).content.decode()
    assert "Who it’s for" in admin_body
    assert "Loads only in runs you start. Headers are stored values only." in admin_body
    assert "A global server for every member’s runs. Headers can read env vars." in admin_body
    assert "Who it’s for" not in member_body
    assert 'name="scope"' not in member_body


@pytest.mark.django_db
def test_create_scope_param_preselects_everyone(admin_client):
    assert _checked_scopes(admin_client.get(_create()).content.decode()) == ["user"]
    resp = admin_client.get(_create("?scope=global"))
    assert _checked_scopes(resp.content.decode()) == ["global"]
    assert resp.context["page_init"]["scope"] == "global"


@pytest.mark.django_db
def test_admin_create_everyone_makes_global(admin_client):
    data = _create_post_data(name="gnew") | {"scope": "global"} | _ENV_REF_HEADER
    resp = admin_client.post(_create(), data=data)
    obj = MCPServer.objects.get(name="gnew")
    assert resp.status_code == 302
    assert resp.url == _detail(obj)
    assert obj.scope == MCPServer.Visibility.GLOBAL and obj.user_id is None
    assert obj.headers == [{"name": "Authorization", "mode": "env_ref", "value": "HOST_SECRET"}]


@pytest.mark.django_db
def test_admin_create_default_is_personal(admin_client, admin_user):
    resp = admin_client.post(_create(), data=_create_post_data(name="padmin"))
    obj = MCPServer.objects.get(name="padmin")
    assert resp.status_code == 302
    assert obj.scope == MCPServer.Visibility.USER and obj.user_id == admin_user.id


@pytest.mark.django_db
def test_member_scope_global_is_ignored(member_client, member_user):
    assert member_client.get(_create("?scope=global")).context["page_init"]["scope"] == "user"
    data = _create_post_data(name="smuggle") | {"scope": "global"}
    resp = member_client.post(_create("?scope=global"), data=data)
    assert resp.status_code == 302
    obj = MCPServer.objects.get(name="smuggle")
    assert obj.scope == MCPServer.Visibility.USER and obj.user_id == member_user.id


@pytest.mark.django_db
def test_create_just_me_rejects_env_ref_header(admin_client):
    data = _create_post_data(name="envref") | {"scope": "user"} | _ENV_REF_HEADER
    resp = admin_client.post(_create(), data=data)
    assert resp.status_code == 400
    assert not MCPServer.objects.filter(name="envref").exists()
    mode_errors = resp.context["formset"].forms[0].errors["mode"]
    assert mode_errors
    body = resp.content.decode()
    assert f'<p class="field-error">{mode_errors[0]}</p>' in body
    assert '<option value="env_ref" selected>' in body


@pytest.mark.django_db
def test_create_just_me_env_ref_error_survives_an_invalid_form(admin_client):
    data = _create_post_data(name="envref", url="not a url") | {"scope": "user"} | _ENV_REF_HEADER
    resp = admin_client.post(_create(), data=data)
    assert resp.status_code == 400
    body = resp.content.decode()
    assert resp.context["form"].errors["url"]
    assert '<p class="field-error">Select a valid choice. env_ref is not one of the available choices.</p>' in body


@pytest.mark.django_db
def test_create_offers_env_ref_only_for_everyone(admin_client, member_client):
    admin_body = admin_client.get(_create()).content.decode()
    member_body = member_client.get(_create()).content.decode()
    assert 'value="env_ref"' in admin_body
    assert "'mcp-headers--literal-only': scope === 'user'" in admin_body
    assert 'value="env_ref"' not in member_body


@pytest.mark.django_db
def test_create_redirects_to_detail(member_client):
    resp = member_client.post(_create(), data=_create_post_data(name="mine"))
    obj = MCPServer.objects.get(name="mine")
    assert resp.status_code == 302
    assert resp.url == _detail(obj)
    assert "MCP server 'mine' created." in [str(m) for m in get_messages(resp.wsgi_request)]


@pytest.mark.django_db
def test_create_cards_follow_the_spec_order(admin_client, member_client):
    def titles(client):
        body = client.get(_create()).content.decode()
        cards = re.findall(r'<section[^>]*class="panel schedule-card[^"]*".*?</section>', body, re.S)
        return [re.search(r"<h2[^>]*>\s*(?:<label[^>]*>)?\s*([^<]+?)\s*<", card).group(1) for card in cards]

    assert titles(admin_client) == ["Who it’s for", "When it loads", "Description", "Connection", "Tools"]
    assert titles(member_client) == ["When it loads", "Description", "Connection", "Tools"]


@pytest.mark.django_db
def test_create_header_takes_the_name(member_client):
    resp = member_client.get(_create())
    body = resp.content.decode()
    assert resp.context["page_mode"] == "create"
    assert [(str(c["label"]), c["url"]) for c in resp.context["breadcrumbs"]] == [
        ("MCP servers", reverse("mcp_connectors:list")),
        ("New server", None),
    ]
    assert re.search(r'<input[^>]*form="mcp-page-form"[^>]*name="name"', body)
    assert "Lowercase letters, digits and dashes. Fixed once created: tools reach the agent as name_*" in body
    assert "core/img/icons/plug.svg" in body
    assert "schedule-head__badge" not in body
    assert "Refresh tools" not in body


@pytest.mark.django_db
def test_create_save_bar_is_always_shown(member_client):
    body = member_client.get(_create()).content.decode()
    assert "x-show" not in re.search(r'<div class="save-bar"[^>]*>', body).group(0)
    for text in ("Not tested yet", "Connection works", "Create server"):
        assert text in body


@pytest.mark.django_db
def test_create_rail_checks_before_you_create(member_client):
    body = member_client.get(_create()).content.decode()
    for text in ("Before you create", "Untested", "Ready", "Name is free", "Tools unknown"):
        assert text in body
    assert "Testing is optional. Creating always syncs the tools once." in body
    assert f"nameCheckUrl: '{reverse('mcp_connectors:name_check')}'" in body
    assert re.search(r'<input[^>]*name="name"[^>]*@input\.debounce\.300ms="checkName\(\)"', body)
    assert "mcp-health-title" not in body
    assert "mcp-about-title" not in body


def _create_for(account):
    return _create(f"?owner={account.pk}")


@pytest.mark.django_db
def test_create_for_a_service_account_shows_the_locked_owner(admin_client, service_account):
    resp = admin_client.get(_create_for(service_account))
    assert resp.status_code == 200
    body = resp.content.decode()
    card = re.search(r'<section[^>]*data-testid="mcp-owner-card".*?</section>', body, re.S)
    assert card
    assert 'aria-label="RT (service account)"' in card.group(0)
    assert _text(card.group(0)) == (
        "Who it’s for RT Service account "
        "Loads only in runs RT starts. Headers are stored values only, as on any personal server."
    )
    assert 'name="scope"' not in body
    assert "Just me" not in body
    assert 'value="env_ref"' not in body
    assert resp.context["page_init"]["scope"] == "user"
    assert resp.context["page_init"]["owner"] == service_account.pk


@pytest.mark.django_db
def test_create_for_a_service_account_leads_back_to_its_page(admin_client, service_account):
    resp = admin_client.get(_create_for(service_account))
    account_page = reverse("service_account_detail", args=[service_account.pk])
    assert [(str(c["label"]), c["url"]) for c in resp.context["breadcrumbs"]] == [
        ("Users", reverse("user_list")),
        ("RT", account_page),
        ("Add MCP server", None),
    ]
    assert re.search(r'<a href="([^"]*)"[^>]*>Cancel</a>', resp.content.decode()).group(1) == account_page
    assert resp.context["nav_active_section"] == "users"


@pytest.mark.django_db
def test_create_for_a_service_account_makes_its_personal_server(admin_client, admin_user, service_account):
    data = _create_post_data(name="rt-tracker") | {"scope": "global"}
    resp = admin_client.post(_create_for(service_account), data=data)
    obj = MCPServer.objects.get(name="rt-tracker")
    assert resp.status_code == 302
    assert resp.url == _detail(obj)
    assert (obj.scope, obj.user_id, obj.created_by_id) == (MCPServer.Visibility.USER, service_account.pk, admin_user.pk)


@pytest.mark.django_db
def test_create_for_a_service_account_rejects_env_ref_header(admin_client, service_account):
    data = _create_post_data(name="rt-tracker") | {"scope": "global"} | _ENV_REF_HEADER
    resp = admin_client.post(_create_for(service_account), data=data)
    assert resp.status_code == 400
    assert resp.context["formset"].forms[0].errors["mode"]
    assert not MCPServer.objects.filter(name="rt-tracker").exists()


@pytest.mark.django_db
def test_create_for_a_service_account_needs_an_admin(member_client, service_account):
    assert member_client.get(_create_for(service_account)).status_code == 403
    resp = member_client.post(_create_for(service_account), data=_create_post_data(name="rt-tracker"))
    assert resp.status_code == 403
    assert not MCPServer.objects.filter(name="rt-tracker").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("owner", ["member_user", "admin_user", "999999", "abc"])
def test_create_owner_that_is_not_a_service_account_is_404(request, admin_client, method, owner):
    owner_pk = request.getfixturevalue(owner).pk if owner.endswith("_user") else owner
    url = _create(f"?owner={owner_pk}")
    resp = admin_client.get(url) if method == "get" else admin_client.post(url, data=_create_post_data(name="x1"))
    assert resp.status_code == 404
    assert not MCPServer.objects.filter(name="x1").exists()


def _name_check(client, name, scope=None, owner=None):
    params = {"name": name} | ({"scope": scope} if scope else {}) | ({"owner": owner.pk} if owner else {})
    return client.get(reverse("mcp_connectors:name_check"), params).json()


@pytest.mark.django_db
def test_name_check_requires_login(client):
    assert client.get(reverse("mcp_connectors:name_check"), {"name": "x"}).status_code == 302


@pytest.mark.django_db
def test_name_check_free(member_client):
    assert _name_check(member_client, "fresh") == {"ok": True}


@pytest.mark.django_db
def test_name_check_global_collision(member_client):
    _global(name="g1")
    assert _name_check(member_client, "g1") == {
        "ok": False,
        "error": "'g1' is already used by a global MCP server. Choose a different name.",
    }


@pytest.mark.django_db
def test_name_check_reserved(member_client):
    assert _name_check(member_client, "new") == {"ok": False, "error": "'new' is a reserved name and cannot be used."}


@pytest.mark.django_db
def test_name_check_bad_shape(member_client):
    assert _name_check(member_client, "Bad Name") == {
        "ok": False,
        "error": "Use lowercase letters, digits and dashes, starting with a letter or digit.",
    }


@pytest.mark.django_db
def test_name_check_member_scope_is_always_user(member_client, member_user):
    _user_server(member_user, name="mine")
    assert _name_check(member_client, "mine", scope="global") == {
        "ok": False,
        "error": "An MCP server named 'mine' already exists. Choose a different name.",
    }


@pytest.mark.django_db
def test_name_check_never_reveals_another_members_server(member_client, admin_user):
    _user_server(admin_user, name="theirs")
    assert _name_check(member_client, "theirs") == {"ok": True}


@pytest.mark.django_db
def test_name_check_for_a_service_account_looks_among_its_servers(admin_client, admin_user, service_account):
    _user_server(service_account, name="rt-tracker")
    _user_server(admin_user, name="admins-own")
    assert _name_check(admin_client, "rt-tracker", owner=service_account) == {
        "ok": False,
        "error": "An MCP server named 'rt-tracker' already exists. Choose a different name.",
    }
    assert _name_check(admin_client, "admins-own", owner=service_account) == {"ok": True}
    assert _name_check(admin_client, "admins-own")["ok"] is False


@pytest.mark.django_db
def test_name_check_refuses_an_owner_as_the_create_page_does(admin_client, member_client, member_user, service_account):
    url = reverse("mcp_connectors:name_check")
    assert admin_client.get(url, {"name": "x1", "owner": member_user.pk}).status_code == 404
    assert member_client.get(url, {"name": "x1", "owner": service_account.pk}).status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("own_icon", "expected"),
    [(None, "core/img/icons/linear.svg"), ("https://x.test/i.png", '<img src="https://x.test/i.png"')],
)
def test_test_endpoint_returns_icon_html(admin_client, monkeypatch, own_icon, expected):
    async def fake_test_connection(payload):
        return {"ok": True, "tools": [], "icon": own_icon}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    data = _create_post_data(name="tracker", url="https://mcp.linear.app/mcp")
    body = admin_client.post(reverse("mcp_connectors:test"), data=data).json()
    assert expected in body["icon_html"]


@pytest.mark.django_db
def test_test_endpoint_returns_no_icon_html_before_a_name_is_typed(admin_client, monkeypatch):
    async def fake_test_connection(payload):
        return {"ok": True, "tools": [], "icon": None}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    data = _create_post_data(name="", url="https://srv.test/mcp")
    assert admin_client.post(reverse("mcp_connectors:test"), data=data).json()["icon_html"] == ""


# --- The list ---


def _list(client, **params):
    resp = client.get(reverse("mcp_connectors:list"), params)
    assert resp.status_code == 200
    return resp.content.decode()


def _row_pks(body):
    return [int(pk) for pk in re.findall(r'id="mcp-server-(\d+)"', body)]


def _row_html(body, server):
    return body.split(f'id="mcp-server-{server.pk}"')[1].split('id="mcp-server-')[0]


def _row(body, server):
    return _text(_row_html(body, server))


def _drop_builtins():
    MCPServer.objects.filter(source=MCPServer.Source.BUILTIN).delete()


def _missing_env(monkeypatch, server, var="GRAFANA_TOKEN"):
    monkeypatch.delenv(var, raising=False)
    server.headers = [{"name": "Authorization", "mode": MCPServer.HeaderMode.ENV_REF, "value": var}]
    server.save()
    return server


@pytest.mark.django_db
def test_member_owner_param_cannot_reveal_another_users_servers(member_client, member_user, admin_user):
    """End-to-end guard: a member hand-crafting ?owner=<other pk> still gets only their
    own rows. The owner filter is popped for non-admins and the FilterView's qs pins to
    the requester regardless of the param — proven here through the view, not just the
    FilterSet unit, so a future get_queryset/get_context_data change can't leak silently."""
    _user_server(member_user, name="mine")
    _user_server(admin_user, name="admins-own")
    resp = member_client.get(reverse("mcp_connectors:list"), {"owner": str(admin_user.pk)})
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "mine" in body
    assert "admins-own" not in body


@pytest.mark.django_db
def test_admin_owner_param_shows_that_users_servers(admin_client, member_user):
    theirs = _user_server(member_user, name="members-own")
    resp = admin_client.get(reverse("mcp_connectors:list"), {"owner": str(member_user.pk)})
    body = resp.content.decode()
    assert "members-own" in body
    assert reverse("mcp_connectors:detail", args=[theirs.pk]) in body
    assert reverse("mcp_connectors:delete", args=[theirs.pk]) in body


@pytest.mark.django_db
def test_owner_label_follows_the_owner_param(admin_client, member_user):
    def label(**params):
        return admin_client.get(reverse("mcp_connectors:list"), params).context["owner_picker"].label

    assert label() == "Any owner"
    assert label(owner="me") == "Owner: you"
    assert label(owner=str(member_user.pk)) == "Owner: member@test.com"
    assert label(owner="abc") == "Any owner"


@pytest.mark.django_db
def test_list_shows_globals_and_own_to_member(member_client, member_user, admin_user):
    mine = _user_server(member_user, name="mine")
    _user_server(admin_user, name="admins-own")
    shared = _global(name="shared-global")
    body = _list(member_client)
    assert {mine.pk, shared.pk} <= set(_row_pks(body))
    assert "admins-own" not in body


@pytest.mark.django_db
def test_member_row_hides_global_url(member_client):
    g = _global()
    g.description = "Shared tracker"
    g.save()
    body = _list(member_client)
    assert "g.test" not in body
    assert "HTTP · Shared tracker" in _row(body, g)


@pytest.mark.django_db
def test_admin_row_shows_url_host_and_path(admin_client):
    g = _global()
    assert "g.test/mcp · HTTP" in _row(_list(admin_client), g)


@pytest.mark.django_db
def test_member_row_says_degraded_without_reason(member_client, monkeypatch):
    g = _missing_env(monkeypatch, _global())
    body = _list(member_client)
    assert "Degraded" in _row(body, g)
    assert "GRAFANA_TOKEN" not in body


@pytest.mark.django_db
def test_admin_row_shows_health_reason(admin_client, admin_user, monkeypatch):
    g = _missing_env(monkeypatch, _global())
    own = _missing_env(monkeypatch, _user_server(admin_user, name="admins-own"), var="OWN_TOKEN")
    body = _list(admin_client)
    assert "Missing env var(s): GRAFANA_TOKEN" in _row(body, g)
    assert "Missing env var(s): OWN_TOKEN" in _row(body, own)


@pytest.mark.django_db
def test_admin_row_on_members_server_says_degraded(admin_client, member_user, monkeypatch):
    theirs = _missing_env(monkeypatch, _user_server(member_user, name="members-own"))
    body = _list(admin_client)
    assert "Degraded" in _row(body, theirs)
    assert "GRAFANA_TOKEN" not in body


_HOSTED_ICON = "https://internal.test/i.png"


@pytest.mark.django_db
@pytest.mark.parametrize("viewer", ["member_client", "admin_client"])
@pytest.mark.parametrize("icon", [_HOSTED_ICON, "data:image/png;base64,AAAA"])
def test_row_shows_the_servers_own_icon_to_every_viewer(request, viewer, icon):
    g = _global()
    g.icon = icon
    g.save()
    body = _list(request.getfixturevalue(viewer))
    tile = re.search(r'mcp-row__tile">\s*(.*?)\s*</span>', _row_html(body, g), re.S).group(1)
    assert tile == f'<img src="{icon}" alt="" loading="lazy" class="h-4 w-4">'


@pytest.mark.django_db
def test_summary_counts_whole_result(admin_client):
    _drop_builtins()
    for i in range(25):
        _global(name=f"srv-{i:02d}")
    body = _list(admin_client)
    assert "25 servers" in body
    assert "25 active" in body
    assert len(_row_pks(body)) == 20


@pytest.mark.django_db
def test_scope_counts_on_switch(admin_client, admin_user):
    _drop_builtins()
    _global(name="g1")
    _global(name="g2")
    mine = _user_server(admin_user, name="mine")
    resp = admin_client.get(reverse("mcp_connectors:list"), {"scope": "personal"})
    body = resp.content.decode()
    nav = re.search(r'<nav class="segmented-nav".*?</nav>', body, re.S).group(0)
    assert re.findall(r'segmented-nav__count">(\d+)<', nav) == ["3", "2", "1"]
    assert resp.context["selected_scope"] == "personal"
    assert _row_pks(body) == [mine.pk]
    assert "1 server" in body


@pytest.mark.django_db
def test_pagination_second_page(admin_client):
    _drop_builtins()
    for i in range(21):
        _global(name=f"srv-{i:02d}")
    assert _row_pks(_list(admin_client, page=2)) == [MCPServer.objects.get(name="srv-20").pk]


def _populate(owners, indexes):
    tools = [{"name": "t1", "description": "d"}, {"name": "t2", "description": "d"}]
    literal = [{"name": "X-Key", "mode": MCPServer.HeaderMode.LITERAL, "value": "v"}]
    missing_env = [{"name": "Authorization", "mode": MCPServer.HeaderMode.ENV_REF, "value": "QUERY_COUNT_MISSING"}]
    common = {"transport": MCPServer.Transport.HTTP, "url": "https://u.test/mcp", "discovered_tools": tools}
    synced = timezone.now()
    for i in indexes:
        MCPServer.objects.create(
            name=f"glob-{i}",
            scope=MCPServer.Visibility.GLOBAL,
            headers=literal,
            tools_synced_at=synced,
            tool_filter_mode=MCPServer.FilterMode.ALLOW,
            tool_filter_items=["t1"],
            **common,
        )
        install(owners[0], plugin_json(name=f"plugin-{i}", mcpServers={"docs": {"type": "http", "url": common["url"]}}))
        MCPServer.objects.create(
            name=f"off-{i}", scope=MCPServer.Visibility.GLOBAL, status=MCPServer.Status.DISABLED, **common
        )
        MCPServer.objects.create(
            name=f"demand-{i}", scope=MCPServer.Visibility.GLOBAL, status=MCPServer.Status.ON_DEMAND, **common
        )
        MCPServer.objects.create(
            name=f"glob-{i}",
            scope=MCPServer.Visibility.USER,
            user=owners[0],
            headers=literal,
            tools_synced_at=synced,
            **common,
        )
        for n, owner in enumerate(owners):
            MCPServer.objects.create(
                name=f"block-{n}-{i}",
                scope=MCPServer.Visibility.USER,
                user=owner,
                headers=literal,
                tools_synced_at=synced,
                tool_filter_mode=MCPServer.FilterMode.BLOCK,
                tool_filter_items=["t2"],
                icon="<svg></svg>",
                **common,
            )
            MCPServer.objects.create(
                name=f"env-{n}-{i}", scope=MCPServer.Visibility.USER, user=owner, headers=missing_env, **common
            )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("viewer", "params"),
    [
        (viewer, params)
        for viewer in ("admin_client", "member_client")
        for params in ({}, {"scope": "global"}, {"scope": "personal"}, {"q": "glob"}, {"page": "2"})
    ]
    + [("admin_client", {"owner": "member"})],
)
def test_list_query_count_does_not_grow_with_rows(request, monkeypatch, django_user_model, viewer, params):
    monkeypatch.delenv("QUERY_COUNT_MISSING", raising=False)
    member = request.getfixturevalue("member_user")
    admin = request.getfixturevalue("admin_user")
    client = request.getfixturevalue(viewer)
    other = django_user_model.objects.create_user(username="other", email="other@example.com")
    owners = [member, admin, other]
    if params.get("owner") == "member":
        params = {"owner": str(member.pk)}
    _drop_builtins()
    url = reverse("mcp_connectors:list")

    def render(query):
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(url, query)
        assert resp.status_code == 200
        return len(ctx), len(_row_pks(resp.content.decode()))

    client.get(url)
    _populate(owners, range(1))
    small_queries, small_rows = render({k: v for k, v in params.items() if k != "page"})
    _populate(owners, range(1, 9))
    large_queries, large_rows = render(params)

    assert 0 < small_rows < 20
    assert large_rows > 0
    if "page" not in params:
        assert large_rows > small_rows
    assert large_queries <= small_queries


@pytest.mark.django_db
def test_list_reads_tool_catalogs_only_for_the_page(admin_client, admin_user, member_user):
    _drop_builtins()
    _populate([admin_user, member_user], range(9))

    with CaptureQueriesContext(connection) as ctx:
        body = _list(admin_client)

    catalog_reads = [q["sql"] for q in ctx.captured_queries if "discovered_tools" in q["sql"]]
    assert len(_row_pks(body)) == 20
    assert catalog_reads
    assert all("LIMIT 20" in sql for sql in catalog_reads)


@pytest.mark.django_db
def test_shadow_flag_survives_pagination(member_client, member_user):
    """Page 1 ends with the global "zz"; its personal twin opens page 2 and is still flagged."""
    _drop_builtins()
    first_global, first_personal = _global(name="aa"), _user_server(member_user, name="aa")
    for i in range(17):
        _global(name=f"b{i:02d}")
    _global(name="zz")
    late = _user_server(member_user, name="zz")
    page_one, page_two = _list(member_client), _list(member_client, page=2)
    rows = _row_pks(page_one)
    assert len(rows) == 20
    assert rows.index(first_global.pk) == rows.index(first_personal.pk) - 1
    assert "Shadowed by global aa" in _row(page_one, first_personal)
    assert _row_pks(page_two) == [late.pk]
    assert "Shadowed by global zz" in _row(page_two, late)


@pytest.mark.django_db
def test_row_menu_only_where_manageable(member_client, member_user):
    g = _global()
    mine = _user_server(member_user, name="mine")
    body = _list(member_client)
    for route in ("set_status", "refresh_tools", "delete"):
        assert reverse(f"mcp_connectors:{route}", args=[g.pk]) not in body
        assert reverse(f"mcp_connectors:{route}", args=[mine.pk]) in body


@pytest.mark.django_db
def test_builtin_row_has_no_delete(admin_client):
    builtin = MCPServer.objects.create(
        name="bi-tool", source=MCPServer.Source.BUILTIN, transport="http", url="https://bi.test/mcp"
    )
    custom = _global(name="custom")
    body = _list(admin_client)
    assert "Built-in" in _row(body, builtin)
    assert reverse("mcp_connectors:set_status", args=[builtin.pk]) in body
    assert reverse("mcp_connectors:delete", args=[builtin.pk]) not in body
    assert reverse("mcp_connectors:delete", args=[custom.pk]) in body


@pytest.mark.django_db
@pytest.mark.parametrize("page", ["list", "detail"])
def test_delete_asks_in_a_dialog_that_posts_to_the_delete_endpoint(admin_client, page):
    g = _global(name="doomed")
    _global(name="kept")
    url = reverse("mcp_connectors:list") if page == "list" else _detail(g)
    soup = BeautifulSoup(admin_client.get(url).content, "html.parser")

    delete_url = reverse("mcp_connectors:delete", args=[g.pk])
    link = soup.select_one(f'a[href="{delete_url}"]')
    assert "$refs.confirmDialog.showModal()" in link["@click.prevent"]
    dialog = link.find_parent(attrs={"x-data": True}).select_one('dialog[x-ref="confirmDialog"]')
    assert "its stored headers" in dialog.select_one(".confirm-dialog__body").get_text()
    assert dialog.select_one("[autofocus]").get_text(strip=True) == "Cancel"
    form = dialog.select_one('form[method="post"]')
    assert form["action"] == delete_url
    assert form.select_one(".confirm-dialog__button--danger").get("formmethod") is None


@pytest.mark.django_db
def test_set_status_from_list_keeps_filters(admin_client):
    g = _global()
    listed = reverse("mcp_connectors:list") + "?q=g"
    assert f'name="next" value="{listed}"' in admin_client.get(listed).content.decode()
    back = reverse("mcp_connectors:list") + "?q=g&page=2"
    resp = admin_client.post(reverse("mcp_connectors:set_status", args=[g.pk]), {"status": "disabled", "next": back})
    assert resp.status_code == 302
    assert resp.url == back


@pytest.mark.django_db
def test_delete_returns_to_list(admin_client):
    g = _global(name="delg")
    resp = admin_client.post(reverse("mcp_connectors:delete", args=[g.pk]))
    assert resp.url == reverse("mcp_connectors:list")


@pytest.mark.django_db
def test_delete_confirm_leads_back_to_the_server(admin_client):
    g = _global(name="delg")
    body = admin_client.get(reverse("mcp_connectors:delete", args=[g.pk])).content.decode()
    crumbs = re.search(r'<nav data-testid="app-breadcrumb".*?</nav>', body, re.S).group(0)
    assert f'href="{reverse("mcp_connectors:list")}"' in crumbs
    assert f'href="{reverse("mcp_connectors:detail", args=[g.pk])}"' in crumbs


@pytest.mark.django_db
def test_empty_states(member_client):
    def add_buttons(body) -> list[str]:
        buttons = BeautifulSoup(body, "html.parser").select(f'.btn-accent[href="{reverse("mcp_connectors:create")}"]')
        return ["card" if button.find_parent(class_="empty-state") else "header" for button in buttons]

    _drop_builtins()
    body = _list(member_client)
    assert "No MCP servers yet" in body
    assert add_buttons(body) == ["card"]
    assert add_buttons(_list(member_client, q="zzz")) == ["header"]
    _global()
    assert add_buttons(_list(member_client)) == ["header"]
    body = _list(member_client, q="zzz")
    assert add_buttons(body) == ["header"]
    assert "No servers match" in body
    assert "No MCP servers yet" not in body
    assert re.search(rf'<a href="{reverse("mcp_connectors:list")}"[^>]*>\s*Clear filters', body)
    body = _list(member_client, q="zzz", scope="bogus")
    assert "No servers match" in body


@pytest.mark.django_db
def test_row_links_to_detail(member_client, member_user):
    g = _global()
    mine = _user_server(member_user, name="mine")
    body = _list(member_client)
    for server in (g, mine):
        assert f'href="{reverse("mcp_connectors:detail", args=[server.pk])}"' in body


@pytest.mark.django_db
def test_row_tools_label_follows_the_viewer(admin_client, member_client):
    g = _global()
    g.discovered_tools = [{"name": name} for name in ("a", "b", "c")]
    g.tool_filter_mode = MCPServer.FilterMode.BLOCK
    g.tool_filter_items = ["c"]
    g.tools_synced_at = timezone.now()
    g.save()
    fresh = _global(name="fresh")
    assert "2 of 3" in _row(_list(admin_client), g)
    member_body = _list(member_client)
    assert "2 tools" in _row(member_body, g)
    assert "of 3" not in _row(member_body, g)
    assert "Not synced" in _row(member_body, fresh)


# --- Form layout ---


@pytest.mark.django_db
def test_create_form_renders_status_segmented_control(admin_client):
    resp = admin_client.get(reverse("mcp_connectors:create"))
    body = resp.content.decode()
    assert 'id="mcp-page-form"' in body
    # The status segmented control renders exactly the three Status choices as radio inputs.
    assert body.count('name="status"') == len(MCPServer.Status.choices)
    for value, _label in MCPServer.Status.choices:
        assert f'value="{value}"'.encode() in resp.content


# --- Tool-filter visibility gating ---


@pytest.mark.django_db
def test_create_tools_card_asks_for_a_test(member_client):
    tools = member_client.get(reverse("mcp_connectors:create")).content.decode().split('id="mcp-tools"')[1]
    assert "Skip it and every tool the server offers will load; you can switch tools off later." in tools
    assert 'name="tool_filter_mode" value="none"' in tools
    assert "<textarea" not in tools


@pytest.mark.django_db
def test_create_rejected_post_keeps_the_tool_filter(admin_client):
    data = _create_post_data(name="badfilter", url="not a url") | {
        "tool_filter_mode": "allow",
        "tool_filter_items": "tool_a",
    }
    resp = admin_client.post(reverse("mcp_connectors:create"), data=data)
    assert resp.status_code == 400
    assert (resp.context["page_init"]["filterMode"], resp.context["page_init"]["filterItems"]) == ("allow", ["tool_a"])
    tools = resp.content.decode().split('id="mcp-tools"')[1]
    assert 'name="tool_filter_mode" value="allow"' in tools
    assert "<textarea" not in tools


def _hidden_filter_inputs(tools):
    return re.findall(r'<input type="hidden" name="tool_filter_(?:mode|items)"[^>]*>', tools)


@pytest.mark.django_db
def test_detail_unsynced_asks_for_a_test_that_fills_the_rows(admin_client):
    obj = MCPServer.objects.create(name="nosync2", transport="http", url="http://x.test")
    resp = admin_client.get(reverse("mcp_connectors:detail", args=[obj.pk]))
    assert resp.context["page_init"]["toolsFromTest"] is True
    tools = resp.content.decode().split('id="mcp-tools"')[1]
    assert "Test the connection to see this server’s tools" in tools
    assert 'x-for="tool in tools"' in tools
    hidden = _hidden_filter_inputs(tools)
    assert len(hidden) == 2
    assert 'value="none"' in hidden[0]
    assert not any("disabled" in field for field in hidden)
    assert "<textarea" not in tools


@pytest.mark.django_db
def test_detail_unsynced_with_active_filter_swaps_the_textarea_for_tested_rows(admin_client):
    obj = MCPServer.objects.create(
        name="apifiltered",
        transport="http",
        url="http://x.test",
        tool_filter_mode=MCPServer.FilterMode.ALLOW,
        tool_filter_items=["tool_a"],
    )
    resp = admin_client.get(reverse("mcp_connectors:detail", args=[obj.pk]))
    assert resp.context["page_init"]["toolsFromTest"] is True
    tools = resp.content.decode().split('id="mcp-tools"')[1]
    fallback = re.search(r"<fieldset[^>]*>.*?</fieldset>", tools, re.S).group(0)
    assert ':disabled="toolNames.length > 0"' in fallback
    assert re.search(r'<textarea[^>]*name="tool_filter_items"[^>]*>\s*tool_a\s*</textarea>', fallback)
    assert re.search(r'<textarea[^>]*x-model="fallbackItems"', fallback)
    assert 'x-for="tool in tools"' in tools
    hidden = _hidden_filter_inputs(tools)
    assert len(hidden) == 2
    assert all(" disabled " in field and ':disabled="!toolNames.length"' in field for field in hidden)


@pytest.mark.django_db
def test_detail_unsynced_tested_rows_mark_a_tool_no_longer_offered(admin_client):
    obj = MCPServer.objects.create(name="nosync3", transport="http", url="http://x.test")
    tools = admin_client.get(_detail(obj)).content.decode().split('id="mcp-tools"')[1]
    row = re.search(r'<template x-for="tool in tools".*?</template>', tools, re.S).group(0)
    marker = '<span class="mcp-tool-row__desc" x-show="tool.available === false">No longer offered</span>'
    assert marker in row


@pytest.mark.django_db
def test_detail_synced_without_tools_says_none_are_exposed(admin_client):
    obj = MCPServer.objects.create(
        name="toolless", transport="http", url="http://x.test", discovered_tools=[], tools_synced_at=timezone.now()
    )
    resp = admin_client.get(reverse("mcp_connectors:detail", args=[obj.pk]))
    tools = resp.content.decode().split('id="mcp-tools"')[1]
    assert "No tools exposed" in tools
    assert "Test the connection to see this server’s tools" not in tools


@pytest.mark.django_db
def test_detail_with_synced_tools_keeps_its_rows(admin_client):
    g = _tooled_global()
    resp = admin_client.get(_detail(g))
    assert resp.context["page_init"]["toolsFromTest"] is False
    assert 'x-for="tool in tools"' not in resp.content.decode()


@pytest.mark.django_db
def test_unsynced_page_tells_an_editor_to_test_and_a_manager_to_refresh(admin_client, member_client, member_user):
    s = _user_server(member_user)
    editor = member_client.get(_detail(s)).content.decode()
    manager = admin_client.get(_detail(s)).content.decode()
    editor_tools, editor_rail = editor.split('id="mcp-tools"')[1], editor.split('id="mcp-health-title"')[1]
    manager_tools, manager_rail = manager.split('id="mcp-tools"')[1], manager.split('id="mcp-health-title"')[1]
    assert "Test the connection to see this server’s tools" in editor_tools
    assert "Test the connection or refresh tools to see them" in editor_rail
    assert "Refresh tools to see this server’s tools" in manager_tools
    assert "Refresh tools to discover them" in manager_rail
    assert "Test the connection" not in manager


@pytest.mark.django_db
def test_detail_header_actions_refresh_back_to_the_page(admin_client):
    obj = MCPServer.objects.create(
        name="meta",
        transport="http",
        url="http://x.test",
        discovered_tools=[{"name": "t1"}, {"name": "t2"}],
        tools_synced_at=timezone.now(),
    )
    detail_url = reverse("mcp_connectors:detail", args=[obj.pk])
    resp = admin_client.get(detail_url)
    body = resp.content.decode()
    refresh_form = re.search(
        rf'<form[^>]*action="{reverse("mcp_connectors:refresh_tools", args=[obj.pk])}".*?</form>', body, re.DOTALL
    )
    assert refresh_form and f'name="next" value="{detail_url}"' in refresh_form.group(0)
    assert "Test connection" in body
    assert "2 tools discovered" in body


@pytest.mark.django_db
def test_set_status_view_updates_status(client, admin_user):
    s = MCPServer.objects.create(
        name="s",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://x",
        status=MCPServer.Status.ACTIVE,
    )
    client.force_login(admin_user)
    resp = client.post(reverse("mcp_connectors:set_status", args=[s.pk]), {"status": "on-demand"})
    assert resp.status_code in (302, 303)
    s.refresh_from_db()
    assert s.status == MCPServer.Status.ON_DEMAND


@pytest.mark.django_db
def test_set_status_view_rejects_unknown_status(client, admin_user):
    s = MCPServer.objects.create(
        name="s2",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://x",
        status=MCPServer.Status.ACTIVE,
    )
    client.force_login(admin_user)
    resp = client.post(reverse("mcp_connectors:set_status", args=[s.pk]), {"status": "banana"})
    assert resp.status_code == 400
    s.refresh_from_db()
    assert s.status == MCPServer.Status.ACTIVE


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("client_fixture", "scope", "public_only"),
    [
        ("member_client", None, True),
        ("member_client", "global", True),
        ("admin_client", None, True),
        ("admin_client", "user", True),
        ("admin_client", "global", False),
    ],
)
def test_test_endpoint_pins_every_probe_but_an_admins_global_one(
    request, monkeypatch, client_fixture, scope, public_only
):
    captured = {}

    async def fake_test_connection(payload):
        captured["payload"] = payload
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    query = f"?scope={scope}" if scope else ""
    resp = request.getfixturevalue(client_fixture).post(
        reverse("mcp_connectors:test") + query, data=_create_post_data(url="http://x.test")
    )

    assert resp.status_code == 200
    assert captured["payload"]["public_only"] is public_only


@pytest.mark.django_db
@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data/", "http://127.1:6379/"])
def test_test_endpoint_refuses_a_members_probe_of_an_internal_address(member_client, fake_network, url):
    resp = member_client.post(reverse("mcp_connectors:test"), data=_create_post_data(url=url))

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "must resolve to public addresses only" in body["error"]
    assert fake_network.connections == []


@pytest.mark.django_db
def test_test_endpoint_does_not_tell_a_member_what_an_internal_name_resolves_to(member_client, fake_dns, fake_network):
    fake_dns.add("db.corp.example", "10.20.30.40")

    resp = member_client.post(reverse("mcp_connectors:test"), data=_create_post_data(url="http://db.corp.example/mcp"))

    body = resp.json()
    assert body["ok"] is False
    assert "10.20.30.40" not in body["error"]


@pytest.mark.django_db
@pytest.mark.parametrize(("query", "scope"), [("?scope=global", "global"), ("", "user"), ("?scope=bogus", "user")])
def test_form_tests_the_connection_with_its_scope(admin_client, query, scope):
    resp = admin_client.get(reverse("mcp_connectors:create") + query)

    assert resp.context["page_init"]["scope"] == scope
    assert f"testUrl: '{reverse('mcp_connectors:test')}'" in resp.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["global", "user"])
def test_edit_form_tests_the_connection_with_the_servers_scope(admin_client, admin_user, scope):
    owner = admin_user if scope == "user" else None
    server = MCPServer.objects.create(name="srv", scope=scope, user=owner, transport="http", url="https://x.test/mcp")

    resp = admin_client.get(reverse("mcp_connectors:detail", args=[server.pk]))

    assert resp.context["page_init"]["scope"] == scope
    assert f"testUrl: '{reverse('mcp_connectors:test')}'" in resp.content.decode()


# --- The server page ---


def _detail(server):
    return reverse("mcp_connectors:detail", args=[server.pk])


def _tooled_global(name="g1", *, mode="none", items=(), tools=("a", "b")):
    return MCPServer.objects.create(
        name=name,
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="https://g.test/mcp",
        tool_filter_mode=mode,
        tool_filter_items=list(items),
        discovered_tools=[{"name": t, "description": f"does {t}"} for t in tools],
        tools_synced_at=timezone.now(),
    )


@pytest.mark.django_db
def test_detail_get_renders_for_admin_on_global(admin_client):
    g = _global()
    resp = admin_client.get(_detail(g))
    assert resp.status_code == 200
    assert "mcp_connectors/server_page.html" in [t.name for t in resp.templates]
    body = resp.content.decode()
    for title in ("When it loads", "Connection", "Tools"):
        assert title in body
    assert resp.context["page_mode"] == "edit"
    assert [(str(c["label"]), c["url"]) for c in resp.context["breadcrumbs"]] == [
        ("MCP servers", reverse("mcp_connectors:list")),
        ("g1", None),
    ]


@pytest.mark.django_db
def test_detail_post_saves_and_stays_on_page(admin_client):
    g = _global()
    data = _create_post_data(name="g1", url="https://g.test/mcp") | {"description": "Shared tracker"}
    resp = admin_client.post(_detail(g), data=data)
    assert resp.status_code == 302
    assert resp.url == _detail(g)
    assert "MCP server 'g1' updated." in [str(m) for m in get_messages(resp.wsgi_request)]
    g.refresh_from_db()
    assert g.description == "Shared tracker"


@pytest.mark.django_db
def test_old_edit_url_redirects_to_detail(admin_client):
    g = _global()
    resp = admin_client.get(reverse("mcp_connectors:edit", args=[g.pk]))
    assert resp.status_code == 307
    assert resp["Location"] == _detail(g)


@pytest.mark.django_db
def test_old_edit_url_post_still_saves(admin_client):
    g = _global()
    data = _create_post_data(name="g1", url="https://g.test/mcp") | {"description": "from an old tab"}
    resp = admin_client.post(reverse("mcp_connectors:edit", args=[g.pk]), data=data, follow=True)
    assert resp.redirect_chain[0] == (_detail(g), 307)
    g.refresh_from_db()
    assert g.description == "from an old tab"


@pytest.mark.django_db
def test_detail_post_persists_block_filter(admin_client):
    g = _tooled_global()
    data = _create_post_data(name="g1", url="https://g.test/mcp") | {
        "tool_filter_mode": "block",
        "tool_filter_items": ["b"],
    }
    resp = admin_client.post(_detail(g), data=data)
    assert resp.status_code == 302
    g.refresh_from_db()
    assert (g.tool_filter_mode, g.tool_filter_items) == ("block", ["b"])


def _all_off_errors(body):
    return re.findall(r"<p[^>]*>Switch on at least one tool, or set the server to Disabled.</p>", body)


@pytest.mark.django_db
def test_detail_post_allow_all_off_is_rejected(admin_client):
    g = _tooled_global()
    data = _create_post_data(name="g1", url="https://g.test/mcp") | {
        "tool_filter_mode": "allow",
        "tool_filter_items": "",
    }
    resp = admin_client.post(_detail(g), data=data)
    assert resp.status_code == 400
    shown = _all_off_errors(resp.content.decode())
    assert len(shown) == 1
    assert "x-cloak" not in shown[0]
    g.refresh_from_db()
    assert g.tool_filter_mode == "none"


@pytest.mark.django_db
def test_detail_post_blocking_every_tool_is_rejected(admin_client):
    g = _tooled_global(tools=("a", "b"))
    data = _create_post_data(name=g.name, url=g.url) | {"tool_filter_mode": "block", "tool_filter_items": "a\nb"}
    resp = admin_client.post(_detail(g), data=data)
    assert resp.status_code == 400
    shown = _all_off_errors(resp.content.decode())
    assert len(shown) == 1
    assert "x-cloak" not in shown[0]
    g.refresh_from_db()
    assert g.tool_filter_mode == MCPServer.FilterMode.NONE


@pytest.mark.django_db
def test_detail_post_blocking_every_offered_tool_shows_the_error_uncloaked(admin_client):
    g = _tooled_global(mode="allow", items=["a", "gone"], tools=("a", "b"))
    data = _create_post_data(name=g.name, url=g.url) | {"tool_filter_mode": "block", "tool_filter_items": "a\nb"}
    resp = admin_client.post(_detail(g), data=data)
    assert resp.status_code == 400
    shown = _all_off_errors(resp.content.decode())
    assert len(shown) == 1
    assert "x-show" not in shown[0]
    assert "x-cloak" not in shown[0]


@pytest.mark.django_db
def test_detail_tells_the_page_which_tools_are_offered(admin_client):
    g = _tooled_global(mode="allow", items=["a", "gone"], tools=("a", "b"))
    page_init = admin_client.get(_detail(g)).context["page_init"]
    assert (page_init["toolNames"], page_init["offeredNames"]) == (["a", "b", "gone"], ["a", "b"])


@pytest.mark.django_db
def test_detail_keeps_a_no_longer_offered_tool(admin_client):
    g = _tooled_global(mode="allow", items=["gone"], tools=["a"])
    resp = admin_client.get(_detail(g))
    body = resp.content.decode()
    assert [row["name"] for row in resp.context["tool_choices"]] == ["a", "gone"]
    gone_row = re.search(r'<label[^>]*data-tool-name="gone".*?</label>', body, re.DOTALL)
    assert gone_row and "No longer offered" in gone_row.group(0)
    assert body.count("No longer offered") == 1


@pytest.mark.django_db
def test_detail_lists_no_leftover_items_under_no_filter(admin_client):
    g = _tooled_global(mode="none", items=["gone", "b"], tools=("a", "b"))
    resp = admin_client.get(_detail(g))
    assert [(row["name"], row["on"]) for row in resp.context["tool_choices"]] == [("a", True), ("b", True)]
    assert resp.context["page_init"]["toolNames"] == ["a", "b"]
    assert "No longer offered" not in resp.content.decode()


@pytest.mark.django_db
def test_detail_with_undecryptable_headers_shows_lock_and_blocks_save(admin_client):
    g = MCPServer.objects.create(
        name="locked",
        transport="http",
        url="https://g.test/mcp",
        headers=[{"name": "X-T", "mode": "literal", "value": "secret"}],
    )
    MCPServer.objects.filter(pk=g.pk).update(_headers_encrypted="not-a-fernet-token")

    resp = admin_client.get(_detail(g))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Stored headers could not be decrypted" in body
    save = re.search(r"<button[^>]*>\s*Save changes", body)
    assert save and "disabled" in save.group(0)

    data = _create_post_data(name="locked", url="https://changed.test/mcp")
    resp = admin_client.post(_detail(g), data=data)
    assert resp.status_code == 302
    assert resp.url == _detail(g)
    g.refresh_from_db()
    assert g.url == "https://g.test/mcp"
    assert g._headers_encrypted == "not-a-fernet-token"


@pytest.mark.django_db
def test_detail_header_meta_line(admin_client):
    g = _tooled_global(mode="allow", items=["a"])
    resp = admin_client.get(_detail(g))
    assert "Global · Custom · HTTP · 1 of 2 tools on" in resp.content.decode()


@pytest.mark.django_db
def test_builtin_detail_has_no_delete(admin_client):
    builtin = MCPServer.objects.create(
        name="bi", source=MCPServer.Source.BUILTIN, transport="http", url="https://mcp.sentry.dev/mcp"
    )
    custom = _global(name="custom")
    builtin_page = admin_client.get(_detail(builtin)).content.decode()
    custom_page = admin_client.get(_detail(custom)).content.decode()
    assert reverse("mcp_connectors:delete", args=[builtin.pk]) not in builtin_page
    assert reverse("mcp_connectors:delete", args=[custom.pk]) in custom_page


@pytest.mark.django_db
def test_detail_cards_follow_the_spec_order_with_description_on_its_own(admin_client):
    body = admin_client.get(_detail(_global())).content.decode()
    cards = re.findall(r'<section[^>]*class="panel schedule-card[^"]*".*?</section>', body, re.S)
    titles = [re.search(r"<h2[^>]*>\s*(?:<label[^>]*>)?\s*([^<]+?)\s*<", card).group(1) for card in cards]
    assert titles == ["When it loads", "Description", "Connection", "Tools"]
    assert 'name="description"' in cards[1]
    assert 'name="description"' not in cards[0]


@pytest.mark.django_db
def test_detail_offers_test_connection_only_to_an_editor(admin_client, member_client, member_user):
    g = _global(name="glob")
    personal = _user_server(member_user, name="mine")
    test_button = '@click="test()"'
    assert test_button in admin_client.get(_detail(g)).content.decode()
    assert test_button in member_client.get(_detail(personal)).content.decode()
    assert test_button not in member_client.get(_detail(g)).content.decode()
    assert test_button not in admin_client.get(_detail(personal)).content.decode()


@pytest.mark.django_db
def test_test_endpoint_reports_elapsed_ms(admin_client, monkeypatch):
    async def fake_test_connection(payload):
        return {"ok": True, "tools": []}

    monkeypatch.setattr("mcp_connectors.views.services.test_connection", fake_test_connection)
    resp = admin_client.post(reverse("mcp_connectors:test"), data=_create_post_data(url="http://x.test"))
    assert isinstance(resp.json()["elapsed_ms"], int)


@pytest.mark.django_db
def test_health_card_counts_headers(admin_client, monkeypatch):
    monkeypatch.setenv("G1_TOKEN", "set")
    g = MCPServer.objects.create(
        name="g1",
        transport="http",
        url="https://g.test/mcp",
        headers=[
            {"name": "Authorization", "mode": "literal", "value": "Bearer s3cret"},
            {"name": "X-Workspace", "mode": "env_ref", "value": "G1_TOKEN"},
        ],
    )
    resp = admin_client.get(_detail(g))
    assert resp.context["header_counts"] == {"stored": 1, "env": 1}
    assert "1 stored · 1 from env" in resp.content.decode()


@pytest.mark.django_db
def test_about_global_names_replaced_personal_count_for_admin(admin_client, member_user):
    g = _global(name="linear")
    _user_server(member_user, name="linear")
    _user_server(member_user, name="other")
    resp = admin_client.get(_detail(g))
    assert resp.context["about"]["replaced_count"] == 1
    assert "replaces 1 personal server named" in resp.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("viewer", ["admin_client", "member_client"])
def test_about_disabled_global_replaces_no_personal_server(request, viewer, admin_user, member_user):
    g = _global(name="linear")
    g.status = MCPServer.Status.DISABLED
    g.save()
    _user_server(member_user, name="linear")
    _user_server(admin_user, name="linear")
    resp = request.getfixturevalue(viewer).get(_detail(g))
    assert not resp.context["about"].get("replaced_count")
    assert not resp.context["about"].get("replaces_own")
    assert "replaces" not in _text(resp.content.decode())


@pytest.mark.django_db
def test_about_personal_names_the_global_that_shadows_it(admin_client, admin_user):
    _global(name="dup")
    mine = _user_server(admin_user, name="dup")
    resp = admin_client.get(_detail(mine))
    assert resp.context["about"]["shadowed"] is True
    assert "Shadowed by the global server" in resp.content.decode()


@pytest.mark.django_db
def test_usage_rail_is_requested_only_for_a_server_that_can_load(admin_client, admin_user):
    loads = _user_server(admin_user, name="loads")
    off = _user_server(admin_user, name="off")
    off.status = MCPServer.Status.DISABLED
    off.save(update_fields=["status"])
    _global(name="dup")
    shadowed = _user_server(admin_user, name="dup")

    def requests_usage(server):
        return reverse("schedule_mcp_usage", args=[server.pk]) in admin_client.get(_detail(server)).content.decode()

    assert requests_usage(loads)
    assert not requests_usage(off)
    assert not requests_usage(shadowed)


# --- Read-only and manage-only pages ---


class _CardControls(ElementStack):
    """The named form controls inside the page's cards, each as its attribute dict."""

    def __init__(self):
        super().__init__()
        self.controls: list[dict[str, str | None]] = []

    def visit(self, tag, classes, attrs):
        in_cards = self.within(lambda _tag, ancestor_classes: "schedule-page__fields" in ancestor_classes)
        if tag in {"input", "select", "textarea"} and attrs.get("name") and in_cards:
            self.controls.append(attrs)


def _card_controls(body):
    parser = _CardControls()
    parser.feed(body)
    return parser.controls


class _SaveBar(ElementStack):
    """The save bar's own attributes and the buttons and links inside it."""

    def __init__(self):
        super().__init__()
        self.attrs: dict[str, str | None] = {}
        self.controls: list[dict[str, str | None]] = []

    def visit(self, tag, classes, attrs):
        if "save-bar" in classes:
            self.attrs = attrs
        elif tag in {"a", "button"} and self.within(lambda _tag, ancestor_classes: "save-bar" in ancestor_classes):
            self.controls.append(attrs)


def _save_bar(body):
    parser = _SaveBar()
    parser.feed(body)
    return parser


def _text(body):
    return " ".join(re.sub(r"<[^>]+>", " ", body).split())


def _status_form(body, server):
    action = re.escape(reverse("mcp_connectors:set_status", args=[server.pk]))
    return re.search(rf'<form[^>]*action="{action}"[^>]*>.*?</form>', body, re.S)


@pytest.mark.django_db
def test_member_sees_global_read_only(member_client, monkeypatch):
    monkeypatch.setenv("G1_WORKSPACE", "w-1")
    g = MCPServer.objects.create(
        name="g1",
        description="Shared tracker",
        status=MCPServer.Status.ON_DEMAND,
        transport="http",
        url="https://g.test/mcp",
        headers=[
            {"name": "X-Team-Secret", "mode": "literal", "value": "s3cret"},
            {"name": "X-Workspace-Id", "mode": "env_ref", "value": "G1_WORKSPACE"},
        ],
    )
    resp = member_client.get(_detail(g))
    assert resp.status_code == 200
    assert resp.context["page_mode"] == "read"
    body = resp.content.decode()
    for hidden in ("g.test", "X-Team-Secret", "X-Workspace-Id", "G1_WORKSPACE", "s3cret"):
        assert hidden not in body
    assert "Shared tracker" in body
    assert 'id="mcp-page-form"' not in body
    assert "save-bar" not in body
    assert "Test connection" not in body
    assert reverse("mcp_connectors:refresh_tools", args=[g.pk]) not in body
    assert reverse("mcp_connectors:delete", args=[g.pk]) not in body
    assert "mcp-health-title" not in body
    assert "Shared with every member" in body
    controls = _card_controls(body)
    assert {c["name"] for c in controls} == {"status", "description", "transport"}
    assert all("disabled" in c for c in controls)
    assert [c["value"] for c in controls if c["name"] == "status" and "checked" in c] == ["on-demand"]


@pytest.mark.django_db
@pytest.mark.parametrize("viewer", ["member_client", "admin_client"])
def test_global_page_shows_its_own_icon_to_every_viewer(request, viewer):
    g = _global()
    g.icon = _HOSTED_ICON
    g.save()
    assert f'<img src="{_HOSTED_ICON}"' in request.getfixturevalue(viewer).get(_detail(g)).content.decode()


@pytest.mark.django_db
def test_member_global_page_shows_degraded_without_reason(member_client, admin_client, monkeypatch):
    monkeypatch.delenv("GRAFANA_TOKEN", raising=False)
    g = MCPServer.objects.create(
        name="grafana",
        transport="http",
        url="https://g.test/mcp",
        headers=[{"name": "Authorization", "mode": "env_ref", "value": "GRAFANA_TOKEN"}],
    )
    assert "GRAFANA_TOKEN" in admin_client.get(_detail(g)).content.decode()
    body = member_client.get(_detail(g)).content.decode()
    assert "Degraded" in body
    assert "GRAFANA_TOKEN" not in body
    assert "Headers don’t resolve" not in body


@pytest.mark.django_db
def test_member_global_page_lists_only_active_tools(member_client):
    g = _tooled_global(mode="block", items=["delete_issue"], tools=("search_issues", "delete_issue"))
    resp = member_client.get(_detail(g))
    body = resp.content.decode()
    assert [row["name"] for row in resp.context["tool_choices"]] == ["search_issues"]
    assert "search_issues" in body
    assert "delete_issue" not in body
    assert 'role="switch"' not in body
    assert "Turn on tools the server adds later" not in body
    assert "Global · Custom · HTTP · 1 tool" in _text(body)
    assert "of 2" not in body


@pytest.mark.django_db
def test_admin_sees_member_server_manage_only(admin_client, member_user):
    member_user.name = "Maria"
    member_user.save(update_fields=["name"])
    s = MCPServer.objects.create(
        name="mine",
        scope=MCPServer.Visibility.USER,
        user=member_user,
        transport="http",
        url="https://u.test/mcp",
        headers=[{"name": "X-Team-Secret", "mode": "literal", "value": "s3cret"}],
    )
    resp = admin_client.get(_detail(s))
    assert resp.status_code == 200
    assert resp.context["page_mode"] == "manage"
    body = resp.content.decode()
    assert "Maria’s personal server. Only Maria can change its connection and tools." in body
    assert 'data-testid="service-account-server-notice"' not in body
    assert "X-Team-Secret" not in body
    assert "s3cret" not in body
    assert "Test connection" not in body
    assert reverse("mcp_connectors:refresh_tools", args=[s.pk]) in body
    assert reverse("mcp_connectors:delete", args=[s.pk]) in body
    controls = _card_controls(body)
    assert {c["name"] for c in controls if "disabled" in c} == {"description", "transport", "url"}
    assert {c["name"] for c in controls if "disabled" not in c} == {"csrfmiddlewaretoken", "next", "status"}
    form = _status_form(body, s)
    assert form
    assert f'name="next" value="{_detail(s)}"' in form.group(0)
    assert form.group(0).count('name="status"') == 3


@pytest.mark.django_db
def test_admin_gets_a_service_accounts_server_to_edit(admin_client, service_account):
    s = _user_server(service_account, name="rt-tracker")
    resp = admin_client.get(_detail(s))
    assert resp.status_code == 200
    assert resp.context["page_mode"] == "edit"
    assert resp.context["page_init"]["owner"] == service_account.pk
    body = resp.content.decode()
    notice = re.search(r'<div[^>]*data-testid="service-account-server-notice".*?</div>', body, re.S)
    assert notice
    assert _text(notice.group(0)) == (
        "RT’s personal server. RT is a service account, so admins change its connection and tools. Back to RT"
    )
    account_page = reverse("service_account_detail", args=[service_account.pk])
    assert f'<a href="{account_page}" class="link">Back to RT</a>' in notice.group(0)
    assert "Only RT can change" not in body
    assert "Test connection" in body
    assert not [c["name"] for c in _card_controls(body) if "disabled" in c]


@pytest.mark.django_db
def test_admin_saves_a_member_servers_status_from_the_save_bar_not_on_change(admin_client, member_user):
    s = _user_server(member_user)
    body = admin_client.get(_detail(s)).content.decode()
    form = _status_form(body, s)
    assert form
    form_tag = re.match(r"<form[^>]*>", form.group(0)).group(0)
    assert "requestSubmit" not in form.group(0)
    assert "@change" not in form_tag
    assert 'x-ref="form"' in form_tag
    form_id = re.search(r'\bid="([^"]+)"', form_tag).group(1)

    bar = _save_bar(body)
    assert bar.attrs["x-show"] == "dirty"
    assert [c.get("form") for c in bar.controls if c.get("type") == "submit"] == [form_id]
    assert [c.get("@click") for c in bar.controls if c.get("type") == "button"] == ["discard()"]
    assert body.index('class="save-bar"') > form.end()
    assert "Unsaved changes" in body


@pytest.mark.django_db
def test_admin_on_member_server_sees_no_health_reason(admin_client, member_user):
    s = MCPServer.objects.create(
        name="mine",
        scope=MCPServer.Visibility.USER,
        user=member_user,
        transport="http",
        url="https://u.test/mcp",
        headers=[{"name": "X-Team-Secret", "mode": "literal", "value": "Bearer ${TOKEN}"}],
    )
    body = admin_client.get(_detail(s)).content.decode()
    assert "Headers don’t resolve" in body
    assert "X-Team-Secret" not in body


@pytest.mark.django_db
def test_member_global_about_mentions_only_their_own_replaced_server(member_client, member_user, admin_user):
    linear = _global(name="linear")
    _user_server(member_user, name="linear")
    _user_server(admin_user, name="linear")
    notion = _global(name="notion")
    _user_server(admin_user, name="notion")

    resp = member_client.get(_detail(linear))
    assert resp.context["about"]["replaces_own"] is True
    assert "replaced_count" not in resp.context["about"]
    text = _text(resp.content.decode())
    assert "Shared with every member; replaces your personal server named linear" in text
    assert "replaces 2" not in text
    assert "personal servers named" not in text

    other = member_client.get(_detail(notion))
    assert other.context["about"]["replaces_own"] is False
    assert "replaces" not in _text(other.content.decode())


@pytest.mark.django_db
def test_set_status_from_manage_page_returns_to_it(admin_client, member_user):
    s = _user_server(member_user)
    form = _status_form(admin_client.get(_detail(s)).content.decode(), s)
    assert form
    next_url = re.search(r'name="next" value="([^"]*)"', form.group(0)).group(1)
    resp = admin_client.post(
        reverse("mcp_connectors:set_status", args=[s.pk]), data={"status": "disabled", "next": next_url}
    )
    assert resp.status_code == 302
    assert resp.url == _detail(s)
    s.refresh_from_db()
    assert s.status == MCPServer.Status.DISABLED


@pytest.mark.django_db
@pytest.mark.parametrize("from_list", [False, True], ids=["manage-page", "list-menu"])
@pytest.mark.parametrize(("status", "label"), [("on-demand", "On-demand"), ("disabled", "Disabled")])
def test_set_status_confirms_the_new_status(admin_client, member_user, from_list, status, label):
    s = _user_server(member_user)
    back = reverse("mcp_connectors:list") if from_list else _detail(s)
    resp = admin_client.post(
        reverse("mcp_connectors:set_status", args=[s.pk]), {"status": status, "next": back}, follow=True
    )
    assert resp.redirect_chain == [(back, 302)]
    assert [(m.level_tag, str(m)) for m in resp.context["messages"]] == [
        ("success", f"MCP server 'u1' set to '{label}'.")
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("viewer", ["admin_client", "member_client"])
def test_server_page_loads_the_schedule_usage_card_for_a_global_server(viewer, request):
    g = _global()
    resp = request.getfixturevalue(viewer).get(reverse("mcp_connectors:detail", args=[g.pk]))
    assert f'hx-get="{reverse("schedule_mcp_usage", args=[g.pk])}"' in resp.content.decode()


@pytest.mark.django_db
def test_server_page_loads_the_schedule_usage_card_in_edit_mode(member_client, member_user):
    s = _user_server(member_user)
    resp = member_client.get(reverse("mcp_connectors:detail", args=[s.pk]))
    assert f'hx-get="{reverse("schedule_mcp_usage", args=[s.pk])}"' in resp.content.decode()


@pytest.mark.django_db
def test_server_page_loads_the_schedule_usage_card_in_manage_mode(admin_client, member_user):
    s = _user_server(member_user)
    resp = admin_client.get(reverse("mcp_connectors:detail", args=[s.pk]))
    assert f'hx-get="{reverse("schedule_mcp_usage", args=[s.pk])}"' in resp.content.decode()


@pytest.mark.django_db
def test_create_page_has_no_schedule_usage_card(member_client):
    resp = member_client.get(reverse("mcp_connectors:create"))
    assert resp.status_code == 200
    assert "mcp-usage" not in resp.content.decode()


@pytest.mark.django_db
def test_admin_list_has_owner_picker_with_top_owners(admin_client, member_user):
    member_user.name = "Maria Member"
    member_user.save()
    _user_server(member_user, name="members-own")
    body = _list(admin_client)
    text = _text(body)
    assert "Any owner" in text
    assert "You" in text
    assert "Maria Member" in text
    assert "1 personal server" in text
    assert reverse("picker_users") in body


@pytest.mark.django_db
def test_owner_picker_presses_the_option_the_owner_param_names(admin_client, admin_user, member_user):
    _user_server(member_user, name="members-own")

    def pressed(**params):
        body = _list(admin_client, **params)
        return re.findall(r'class="owner-opt" aria-pressed="true" @click="pick\(([^)]*)\)"', body)

    assert pressed() == ["null"]
    assert pressed(owner="me") == ["'me'"]
    assert pressed(owner=str(admin_user.pk)) == ["'me'"]
    assert pressed(owner=str(member_user.pk)) == [f"'{member_user.pk}'"]
    assert pressed(owner="bogus") == ["null"]


@pytest.mark.django_db
def test_member_list_has_no_owner_picker(member_client, member_user):
    _user_server(member_user, name="members-own")
    body = _list(member_client)
    assert "owner-btn" not in body
    assert reverse("picker_users") not in body


@pytest.mark.django_db
def test_owner_picker_button_names_the_owner(admin_client, member_user):
    _user_server(member_user, name="members-own")
    body = _text(_list(admin_client, owner=str(member_user.pk)))
    assert f"Owner: {member_user.email}" in body


@pytest.mark.django_db
def test_admin_owner_param_narrows_to_a_service_accounts_servers(admin_client, member_user, service_account):
    rts = _user_server(service_account, name="rt-tracker")
    members = _user_server(member_user, name="members-own")
    body = _list(admin_client, owner=str(service_account.pk))
    assert rts.pk in _row_pks(body)
    assert members.pk not in _row_pks(body)
    assert "Owner: RT" in _text(body)
    pressed = re.findall(r'class="owner-opt" aria-pressed="true" @click="pick\(([^)]*)\)"', body)
    assert pressed == [f"'{service_account.pk}'"]


@pytest.mark.django_db
def test_owner_picker_offers_a_service_account_with_its_glyph(admin_client, service_account):
    _user_server(service_account, name="rt-tracker")
    body = _list(admin_client)
    pick = re.escape(f"pick('{service_account.pk}')")
    option = re.search(rf'<button[^>]*class="owner-opt"[^>]*{pick}".*?</button>', body, re.S)
    assert option
    assert 'class="avatar avatar--md avatar--service"' in option.group(0)
    assert 'aria-label="RT (service account)"' in option.group(0)
    assert _text(option.group(0)) == "RT 1 personal server"


@pytest.mark.django_db
def test_owner_picker_search_finds_service_accounts(admin_client, service_account):
    assert f'hx-get="{reverse("picker_users")}"' in _list(admin_client)
    found = admin_client.get(reverse("picker_users"), {"q": "RT"}).content.decode()
    assert f"addUser({{ id: {service_account.pk}, username: '{service_account.username}'" in found


@pytest.mark.django_db
def test_an_unknown_posted_filter_mode_re_renders_the_form(member_client, member_user):
    data = _create_post_data(name="mine") | {"tool_filter_mode": "bogus", "tool_filter_items": "a"}
    assert member_client.post(reverse("mcp_connectors:create"), data=data).status_code == 400
    server = _user_server(member_user, name="theirs")
    assert member_client.post(_detail(server), data=data | {"name": "theirs"}).status_code == 400


@pytest.mark.django_db
def test_a_portuguese_reader_reads_the_tool_view_as_a_filter(admin_user, admin_client):
    choose_language(admin_user, "pt")
    g = _tooled_global()

    with catalog(ON_MEANINGS, code="pt"):
        body = admin_client.get(_detail(g)).content.decode()

    assert re.search(r"@click=\"toolView = 'on'\">Ativas</button>", body)


def _url_error(response):
    """The paragraph of the Server URL field's error."""
    page = BeautifulSoup(response.content, "html.parser")
    errors = page.select('section[aria-labelledby="mcp-connection-title"] > div > p.field-error')
    assert response.status_code == 400
    assert len(errors) == 1
    return errors[0]


def _internal_networks_link(response) -> str | None:
    link = _url_error(response).find("a")
    return link["href"] if link else None


_REFUSED = "Personal MCP servers must use a host that resolves to public addresses only; %s does not."


@pytest.mark.django_db
def test_an_admins_refused_address_gets_the_same_answer_whatever_the_reason(admin_client, fake_dns):
    fake_dns.add("private.test", "10.0.0.5")
    answers = set()
    for host in ("private.test", "127.0.0.1", "unknown.test"):
        resp = admin_client.post(_create(), data=_create_post_data(url=f"https://{host}/mcp"))
        error = _url_error(resp)
        answers.add(str(error).replace(host, "HOST"))

    assert len(answers) == 1
    assert " ".join(error.get_text().split()) == (
        f"{_REFUSED % 'unknown.test'} To reach an internal host, add its network to Internal networks."
    )
    assert error.find("a")["href"] == reverse("site_configuration", args=["internal_networks"])


@pytest.mark.django_db
def test_a_members_refused_address_gets_the_error_alone(member_client, fake_dns):
    fake_dns.add("private.test", "10.0.0.5")

    resp = member_client.post(_create(), data=_create_post_data(url="https://private.test/mcp"))

    assert _url_error(resp).get_text() == _REFUSED % "private.test"


@pytest.mark.django_db
def test_an_admin_gets_the_link_on_a_service_accounts_new_server(admin_client, service_account, fake_dns):
    fake_dns.add("private.test", "10.0.0.5")

    resp = admin_client.post(_create_for(service_account), data=_create_post_data(url="https://private.test/mcp"))

    assert _internal_networks_link(resp) == reverse("site_configuration", args=["internal_networks"])


@pytest.mark.django_db
def test_an_admin_gets_the_link_when_an_edit_is_refused(admin_client, admin_user, fake_dns):
    fake_dns.add("private.test", "10.0.0.5")
    server = _user_server(admin_user)

    resp = admin_client.post(_detail(server), data=_create_post_data(name="u1", url="https://private.test/mcp"))

    assert _internal_networks_link(resp) == reverse("site_configuration", args=["internal_networks"])


@pytest.mark.django_db
def test_a_malformed_url_gets_no_internal_networks_link(admin_client):
    resp = admin_client.post(_create(), data=_create_post_data(url="ftp://x.test/mcp"))

    assert _internal_networks_link(resp) is None


@pytest.mark.django_db
def test_a_refused_address_keeps_what_the_admin_typed(admin_client, fake_dns):
    fake_dns.add("private.test", "10.0.0.5")
    typed = _create_post_data(name="tickets", url="https://private.test/mcp") | {
        "description": "Our tickets",
        "transport": "sse",
        "status": "on-demand",
        "scope": "user",
        "tool_filter_mode": "block",
        "tool_filter_items": "drop_ticket",
        "headers-TOTAL_FORMS": "1",
        "headers-0-name": "X-Team",
        "headers-0-mode": "literal",
        "headers-0-value": "platform",
    }

    page = BeautifulSoup(admin_client.post(_create(), data=typed).content, "html.parser")

    def value(name):
        return page.select_one(f'[name="{name}"]')["value"]

    assert value("name") == "tickets"
    assert value("url") == "https://private.test/mcp"
    assert page.select_one('textarea[name="description"]').get_text(strip=True) == "Our tickets"
    assert page.select_one('[name="transport"] option[selected]')["value"] == "sse"
    assert page.select_one('[name="status"][checked]')["value"] == "on-demand"
    assert page.select_one('[name="scope"][checked]')["value"] == "user"
    assert (value("tool_filter_mode"), value("tool_filter_items")) == ("block", "drop_ticket")
    assert (value("headers-0-name"), value("headers-0-value")) == ("X-Team", "platform")
    assert not MCPServer.objects.filter(name="tickets").exists()


PLUGIN_FILES = plugin_json(
    name="devkit",
    mcpServers={
        "docs": {"type": "http", "url": "https://u.test/mcp", "headers": {"Authorization": "${user_config.token}"}},
        "tenant": {"type": "sse", "url": "https://${user_config.host}/sse"},
    },
    userConfig={
        "token": {"type": "string", "title": "API token", "description": "Signs in", "sensitive": True},
        "host": {"type": "string", "title": "Host", "description": "Where it runs"},
    },
)
PLUGIN_VALUES = {"token": "s3cret-token", "host": "x.test"}


@pytest.mark.django_db
class TestPluginServers:
    """A plugin's servers, read-only on the MCP servers pages."""

    @staticmethod
    def server(plugin, name="docs"):
        return MCPServer.objects.get(plugin=plugin, plugin_server=name)

    def test_the_list_shows_them_without_a_menu(self, member_client, member_user):
        _drop_builtins()
        server = self.server(install(member_user, PLUGIN_FILES, option_values=PLUGIN_VALUES))

        row = _row_html(_list(member_client), server)

        assert "plugin:devkit:docs Plugin u.test · HTTP" in _text(row)
        assert "card__menu-panel" not in row
        assert "s3cret-token" not in row

    def test_only_its_plugins_owner_reads_why_one_cannot_load(self, member_client, admin_client, member_user):
        _drop_builtins()
        server = self.server(install(member_user, PLUGIN_FILES))
        assert "No value for the option “API token”" in _row(_list(member_client), server)
        others = _row(_list(admin_client), server)
        assert "Can’t load" in others
        assert "API token" not in others

    def test_its_page_says_why_it_cannot_load_to_its_plugins_owner_only(self, member_client, admin_client, member_user):
        url = reverse("mcp_connectors:detail", args=[self.server(install(member_user, PLUGIN_FILES)).pk])
        health = [
            BeautifulSoup(client.get(url).content, "html.parser").select_one("[aria-labelledby=mcp-health-title]")
            for client in (member_client, admin_client)
        ]
        assert [" ".join(card.get_text(" ").split()) for card in health] == [
            "Health Can’t load No value for the option “API token”",
            "Health Can’t load",
        ]

    def test_its_page_leads_to_the_plugin(self, member_client, admin_client, member_user):
        plugin = install(member_user, PLUGIN_FILES, option_values=PLUGIN_VALUES)
        url = reverse("mcp_connectors:detail", args=[self.server(plugin).pk])
        notices = []
        for client in (member_client, admin_client):
            body = client.get(url).content.decode()
            notice = BeautifulSoup(body, "html.parser").select_one("[data-testid=plugin-server-notice]")
            assert notice.select_one("a")["href"] == reverse("plugins:detail", args=[plugin.pk])
            assert "s3cret-token" not in body
            assert "save-bar" not in body
            notices.append(" ".join(notice.get_text(" ").split()))
        assert notices == [
            "Part of the plugin devkit . Change its status on the plugin’s page.",
            "Part of the plugin devkit . Only its owner changes its status.",
        ]

    @pytest.mark.parametrize(
        ("status", "shown"), [("active", "active"), ("on-demand", "active"), ("disabled", "disabled")]
    )
    def test_its_page_shows_it_disabled_while_its_plugin_is(self, member_client, member_user, status, shown):
        server = self.server(install(member_user, PLUGIN_FILES, status=status, option_values=PLUGIN_VALUES))

        body = member_client.get(reverse("mcp_connectors:detail", args=[server.pk])).content.decode()

        page = BeautifulSoup(body, "html.parser")
        assert page.select_one("input[name=status][checked]")["value"] == shown
        assert "Whenever its plugin is on, unless someone switches it off" in body
        assert "In every run" not in body

    @pytest.mark.parametrize("action", ["detail", "delete", "set_status", "refresh_tools"])
    def test_nobody_changes_one_there(self, member_client, admin_client, member_user, admin_user, action):
        hers = self.server(install(member_user, PLUGIN_FILES))
        unseen = self.server(install(admin_user, PLUGIN_FILES))
        data = _create_post_data(name="renamed") | {"status": "disabled"}

        answers = [
            client.post(reverse(f"mcp_connectors:{action}", args=[server.pk]), data).status_code
            for client, server in ((member_client, hers), (admin_client, hers), (member_client, unseen))
        ]

        assert answers == [403, 403, 404]
        assert set(MCPServer.objects.filter(plugin__isnull=False).values_list("status", flat=True)) == {"active"}


@pytest.mark.django_db
class TestPluginPage:
    """The MCP servers tab of a plugin's page, which this app adds to it."""

    @staticmethod
    def url(plugin):
        return f"{reverse('plugins:detail', args=[plugin.pk])}?parts=mcp_server"

    def rows(self, client, plugin):
        page = BeautifulSoup(client.get(self.url(plugin)).content, "html.parser")
        return [
            (" ".join(row.select_one("div").get_text(" ").split()), row.select_one("select"))
            for row in page.select(".plugin-server")
        ]

    @staticmethod
    def agents(client, user, frontmatters):
        files = {
            f"agents/a{number}.md": f"---\ndescription: Helps\n{frontmatter}\n---\nBody"
            for number, frontmatter in enumerate(frontmatters)
        }
        plugin = install(user, plugin_json(name="devkit") | files)
        url = f"{reverse('plugins:detail', args=[plugin.pk])}?parts=agent"
        page = BeautifulSoup(client.get(url).content, "html.parser")
        assert page.select_one("p.field-help.mt-3").get_text() == "In a run, an agent gets only the tools that run has."
        return [" ".join(line.get_text(" ").split()) for line in page.select(".plugin-parts .plugin-agent")]

    def test_shows_what_each_agent_runs_on_and_its_tools(self, member_client, member_user, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_MODEL_NAME", "openrouter:acme/default-1")
        monkeypatch.setenv("DAIV_AGENT_SUBAGENT_MODELS", '{"devkit:a1": "openrouter:acme/entry-1"}')
        Provider.objects.filter(slug="openrouter").delete()
        Provider.objects.create(
            slug="openrouter", provider_type=ProviderType.OPENROUTER, api_key="sk-test", is_enabled=True
        )

        lines = self.agents(
            member_client,
            member_user,
            ["model: sonnet\ntools: Read, LSP, Agent", "model: opus\ndisallowedTools: Bash", "tools: LSP", "name: d"],
        )

        assert lines == [
            "Runs on default-1 (asks for sonnet ) · Tools: read_file, ls · LSP , Agent Not in DAIV",
            "Runs on entry-1 (asks for opus ) · The general-purpose subagent’s tools except bash",
            "Runs on the run’s model · No tools · LSP Not in DAIV",
            "Runs on the run’s model · The general-purpose subagent’s tools",
        ]

    def test_an_agent_whose_model_cannot_serve_runs_on_the_runs(self, member_client, member_user, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_MODEL_NAME", "nosuch:model")
        [line] = self.agents(member_client, member_user, ["model: sonnet"])
        assert line.startswith("Runs on the run’s model (asks for sonnet )")

    def test_its_owner_sees_each_server_with_its_status(self, member_client, member_user):
        plugin = install(member_user, PLUGIN_FILES, option_values=PLUGIN_VALUES)
        MCPServer.objects.filter(plugin_server="docs").update(
            status="on-demand", discovered_tools=[{"name": "a"}, {"name": "b"}], tools_synced_at=timezone.now()
        )

        docs, tenant = self.rows(member_client, plugin)

        assert docs[0] == "docs Connects to u.test · 2 tools · Open ↗"
        assert tenant[0] == "tenant Connects to the host you enter in Host · Not synced · Open ↗"
        assert docs[1].select_one("[selected]")["value"] == "on-demand"
        assert docs[1]["form"] == "plugin-form"

    def test_others_read_the_status_and_no_reason_or_value(self, admin_client, member_user):
        plugin = install(member_user, PLUGIN_FILES, option_values={"host": "x.test"})

        (docs, docs_status), (tenant, tenant_status) = self.rows(admin_client, plugin)

        assert docs == "docs Connects to u.test · Not synced · Open ↗ Can’t load"
        assert tenant == "tenant Connects to the host its owner enters in Host · Not synced · Open ↗"
        assert (docs_status, tenant_status) == (None, None)

    def test_says_why_one_cannot_load(self, member_client, member_user):
        [docs, _] = self.rows(member_client, install(member_user, PLUGIN_FILES))
        assert docs[0].endswith("Can’t load: No value for the option “API token”")

    def test_saves_the_servers_status_with_the_page(self, member_client, member_user):
        plugin = install(member_user, PLUGIN_FILES, option_values=PLUGIN_VALUES)

        response = member_client.post(self.url(plugin), {"status": "active", "server-docs": "disabled"})

        assert response["Location"] == self.url(plugin)
        statuses = dict(MCPServer.objects.filter(plugin=plugin).values_list("plugin_server", "status"))
        assert statuses == {"docs": "disabled", "tenant": "active"}
        plugin.refresh_from_db()
        assert plugin.option_values == PLUGIN_VALUES

    @pytest.mark.parametrize("name", ["server-docs", "status"])
    def test_an_unknown_status_is_refused(self, member_client, member_user, name):
        plugin = install(member_user, PLUGIN_FILES)
        assert member_client.post(self.url(plugin), {"status": "active", name: "sometimes"}).status_code == 400
        assert set(MCPServer.objects.filter(plugin=plugin).values_list("status", flat=True)) == {"active"}

    def test_who_does_not_own_it_changes_no_status(self, member_client, admin_client, member_user, admin_user):
        hers, shared = install(member_user, PLUGIN_FILES), install_for_everyone(admin_user, PLUGIN_FILES)
        unseen = install(admin_user, PLUGIN_FILES)

        answers = [
            client.post(self.url(plugin), {"status": "active", "server-docs": "disabled"}).status_code
            for client, plugin in ((admin_client, hers), (member_client, shared), (member_client, unseen))
        ]

        assert answers == [403, 403, 404]
        assert not MCPServer.objects.filter(plugin__isnull=False, status="disabled").exists()
