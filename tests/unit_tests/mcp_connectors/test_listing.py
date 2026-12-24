from __future__ import annotations

import pytest
from mcp_connectors.listing import ListSummary, RowState, ServerList
from mcp_connectors.models import MCPServer

from accounts.models import User

from .helpers import make_server

_ENV_HEADER = [{"name": "Authorization", "mode": MCPServer.HeaderMode.ENV_REF, "value": "MISSING_TOKEN_VAR_XYZ"}]


def _personal(user, name, **kwargs):
    return make_server(name, scope=MCPServer.Visibility.USER, user=user, **kwargs)


def _state(server, show_reason=True):
    return ServerList(User()).row_state(server, show_reason=show_reason)


@pytest.mark.django_db
def test_disabled_row():
    server = make_server("a", status=MCPServer.Status.DISABLED, headers=_ENV_HEADER)
    assert _state(server) == RowState("disabled", "pending", "Disabled")


@pytest.mark.django_db
def test_shadowed_personal_row(member_user):
    make_server("twin")
    server = _personal(member_user, "twin", headers=_ENV_HEADER)
    assert _state(server) == RowState("attention", "waiting", "Shadowed by global twin")


@pytest.mark.django_db
def test_unhealthy_row_with_reason():
    assert _state(make_server("a", headers=_ENV_HEADER)) == RowState(
        "attention", "failed", "Missing env var(s): MISSING_TOKEN_VAR_XYZ"
    )


@pytest.mark.django_db
def test_unhealthy_row_without_reason():
    assert _state(make_server("a", headers=_ENV_HEADER), show_reason=False) == RowState(
        "attention", "failed", "Degraded"
    )


@pytest.mark.django_db
def test_active_row():
    assert _state(make_server("a")) == RowState("active", "success", "Active")


@pytest.mark.django_db
def test_on_demand_row():
    assert _state(make_server("a", status=MCPServer.Status.ON_DEMAND)) == RowState("on-demand", "running", "On-demand")


@pytest.mark.django_db
def test_global_with_same_name_is_not_shadowed():
    assert _state(make_server("twin")).bucket == "active"


@pytest.mark.django_db
def test_shadowing_names_counts_only_loadable_globals(member_user):
    MCPServer.objects.exclude(source=MCPServer.Source.BUILTIN).delete()
    MCPServer.objects.filter(source=MCPServer.Source.BUILTIN).delete()
    make_server("live")
    make_server("demand", status=MCPServer.Status.ON_DEMAND)
    make_server("off", status=MCPServer.Status.DISABLED)
    _personal(member_user, "mine")
    assert MCPServer.shadowing_names() == frozenset({"live", "demand"})


@pytest.mark.django_db
def test_summarize_counts_whole_result(member_user, admin_user):
    servers = [
        make_server("g-active"),
        make_server("g-active2"),
        make_server("g-demand", status=MCPServer.Status.ON_DEMAND),
        make_server("g-off", status=MCPServer.Status.DISABLED),
        make_server("g-broken", headers=_ENV_HEADER),
        _personal(member_user, "g-active", status=MCPServer.Status.ACTIVE),
        _personal(member_user, "mine"),
        _personal(member_user, "mine-off", status=MCPServer.Status.DISABLED),
    ]
    summary = ServerList(admin_user).summarize(servers)
    assert summary == ListSummary(total=8, active=3, on_demand=1, attention=2, disabled=2)


@pytest.mark.django_db
def test_scope_counts(member_user):
    MCPServer.objects.all().delete()
    make_server("g1")
    make_server("g2")
    _personal(member_user, "mine")
    assert MCPServer.objects.all().scope_counts() == {"all": 3, "global": 2, "personal": 1}


@pytest.mark.django_db
def test_owner_picker_counts_personal_servers(admin_user, member_user):
    make_server("global-one")
    _personal(member_user, "s1")
    assert ServerList(admin_user).owner_picker(None).options() == [(member_user, "1 personal server")]
