from __future__ import annotations

import pytest
from mcp_connectors.listing import ListSummary, RowState, row_state, scope_counts, shadowing_names, summarize
from mcp_connectors.models import MCPServer

from .helpers import make_server

_ENV_HEADER = [{"name": "Authorization", "mode": MCPServer.HeaderMode.ENV_REF, "value": "MISSING_TOKEN_VAR_XYZ"}]


def _personal(user, name, **kwargs):
    return make_server(name, scope=MCPServer.Visibility.USER, user=user, **kwargs)


def _state(server, shadowing=frozenset(), details_visible=True):
    return row_state(server, shadowing_names=shadowing, details_visible=details_visible)


@pytest.mark.django_db
def test_disabled_row():
    server = make_server("a", status=MCPServer.Status.DISABLED, headers=_ENV_HEADER)
    assert _state(server) == RowState("disabled", "pending", "Disabled")


@pytest.mark.django_db
def test_shadowed_personal_row(member_user):
    server = _personal(member_user, "twin", headers=_ENV_HEADER)
    assert _state(server, frozenset({"twin"})) == RowState("attention", "waiting", "Shadowed by global twin")


@pytest.mark.django_db
def test_unhealthy_row_with_details():
    assert _state(make_server("a", headers=_ENV_HEADER)) == RowState(
        "attention", "failed", "Missing env var(s): MISSING_TOKEN_VAR_XYZ"
    )


@pytest.mark.django_db
def test_unhealthy_row_without_details():
    assert _state(make_server("a", headers=_ENV_HEADER), details_visible=False) == RowState(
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
    assert _state(make_server("twin"), frozenset({"twin"})).bucket == "active"


@pytest.mark.django_db
def test_shadowing_names_counts_only_loadable_globals(member_user):
    MCPServer.objects.exclude(source=MCPServer.Source.BUILTIN).delete()
    MCPServer.objects.filter(source=MCPServer.Source.BUILTIN).delete()
    make_server("live")
    make_server("demand", status=MCPServer.Status.ON_DEMAND)
    make_server("off", status=MCPServer.Status.DISABLED)
    _personal(member_user, "mine")
    assert shadowing_names() == frozenset({"live", "demand"})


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
    summary = summarize(servers, shadowing_names=frozenset({"g-active"}), viewer=member_user)
    assert summary == ListSummary(total=8, active=3, on_demand=1, attention=2, disabled=2)


@pytest.mark.django_db
def test_scope_counts(member_user):
    MCPServer.objects.all().delete()
    make_server("g1")
    make_server("g2")
    _personal(member_user, "mine")
    assert scope_counts(MCPServer.objects.all()) == {"all": 3, "global": 2, "personal": 1}
