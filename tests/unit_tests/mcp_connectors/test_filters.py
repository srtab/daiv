from __future__ import annotations

from django.test import RequestFactory

import pytest
from mcp_connectors.filters import MCPServerFilter
from mcp_connectors.models import MCPServer

from accounts.models import User

from .helpers import make_server


def _personal(user, name="u1", **kwargs):
    return make_server(name, scope=MCPServer.Visibility.USER, user=user, **kwargs)


def _filterset(data, user):
    request = RequestFactory().get("/dashboard/mcp-servers/", data)
    request.user = user
    queryset = MCPServer.objects.exclude(source=MCPServer.Source.BUILTIN)
    return MCPServerFilter(data, queryset=queryset, request=request)


def _names(data, user):
    return [s.name for s in _filterset(data, user).qs]


@pytest.mark.django_db
def test_member_sees_globals_and_own_only(member_user, admin_user):
    make_server("g1")
    _personal(member_user, "mine")
    _personal(admin_user, "theirs")
    assert _names({}, member_user) == ["g1", "mine"]


@pytest.mark.django_db
def test_admin_default_is_every_owner(admin_user, member_user):
    make_server("g1")
    _personal(admin_user, "mine")
    _personal(member_user, "theirs")
    assert _names({}, admin_user) == ["g1", "mine", "theirs"]


@pytest.mark.django_db
def test_owner_me_keeps_globals_and_own(admin_user, member_user):
    make_server("g1")
    _personal(admin_user, "mine")
    _personal(member_user, "theirs")
    assert _names({"owner": "me"}, admin_user) == ["g1", "mine"]


@pytest.mark.django_db
def test_owner_pk_keeps_globals_and_that_members(admin_user, member_user):
    make_server("g1")
    _personal(admin_user, "mine")
    _personal(member_user, "theirs")
    assert _names({"owner": str(member_user.pk)}, admin_user) == ["g1", "theirs"]


@pytest.mark.django_db
def test_scope_personal_drops_globals(admin_user):
    make_server("g1")
    _personal(admin_user, "mine")
    assert _names({"scope": "personal"}, admin_user) == ["mine"]


@pytest.mark.django_db
def test_scope_global_ignores_owner(admin_user, member_user):
    make_server("g1")
    _personal(member_user, "theirs")
    assert _names({"scope": "global", "owner": str(member_user.pk)}, admin_user) == ["g1"]


@pytest.mark.django_db
def test_q_matches_name_and_description(member_user):
    make_server("alpha")
    make_server("beta", description="Finds ALPHA things")
    make_server("gamma")
    assert _names({"q": "alpha"}, member_user) == ["alpha", "beta"]


@pytest.mark.django_db
def test_member_q_never_matches_a_global_url(member_user):
    make_server("g1", url="https://secret-host.test")
    assert _names({"q": "secret-host"}, member_user) == []


@pytest.mark.django_db
def test_member_q_matches_own_url(member_user):
    _personal(member_user, "mine", url="https://own-host.test")
    assert _names({"q": "own-host"}, member_user) == ["mine"]


@pytest.mark.django_db
def test_admin_q_matches_any_url(admin_user, member_user):
    make_server("g1", url="https://secret-host.test")
    _personal(member_user, "theirs", url="https://their-host.test")
    assert _names({"q": "secret-host"}, admin_user) == ["g1"]
    assert _names({"q": "their-host"}, admin_user) == ["theirs"]


@pytest.mark.django_db
def test_order_puts_global_before_personal_of_same_name(member_user):
    _personal(member_user, "twin")
    make_server("twin")
    rows = [(s.name, s.scope) for s in _filterset({}, member_user).qs]
    assert rows == [("twin", "global"), ("twin", "user")]


@pytest.mark.django_db
@pytest.mark.parametrize("owner", ["abc", "999999"])
def test_invalid_owner_param_falls_back(admin_user, member_user, owner):
    make_server("g1")
    _personal(admin_user, "mine")
    _personal(member_user, "theirs")
    assert _names({"owner": owner}, admin_user) == _names({}, admin_user)


@pytest.mark.django_db
def test_invalid_scope_keeps_search_and_owner(admin_user, member_user):
    make_server("linear-global")
    make_server("other-global")
    _personal(member_user, "linear-mine")
    _personal(admin_user, "linear-admin")
    fs = _filterset({"q": "linear", "owner": str(member_user.pk), "scope": "bogus"}, admin_user)
    assert [s.name for s in fs.qs] == ["linear-global", "linear-mine"]
    assert fs.cleaned("scope") == ""


@pytest.mark.django_db
def test_inactive_owner_is_ignored(admin_user, member_user):
    make_server("g1")
    _personal(admin_user, "mine")
    _personal(member_user, "theirs")
    inactive = User.objects.create_user(username="gone", email="gone@example.com", is_active=False)
    _personal(inactive, "ghost")
    assert _names({"owner": str(inactive.pk)}, admin_user) == _names({}, admin_user)


@pytest.mark.django_db
def test_member_owner_param_is_ignored(member_user, admin_user):
    make_server("g1")
    _personal(member_user, "mine")
    _personal(admin_user, "theirs")
    assert _names({"owner": str(admin_user.pk)}, member_user) == ["g1", "mine"]


@pytest.mark.django_db
def test_qs_without_scope_ignores_scope(admin_user):
    make_server("g1")
    _personal(admin_user, "mine")
    fs = _filterset({"scope": "global"}, admin_user)
    assert [s.name for s in fs.qs] == ["g1"]
    assert [s.name for s in fs.qs_without_scope] == ["g1", "mine"]


@pytest.mark.django_db
def test_querysets_are_built_once(admin_user, member_user, django_assert_num_queries):
    fs = _filterset({"owner": str(member_user.pk), "scope": "personal"}, admin_user)
    with django_assert_num_queries(1):
        assert fs.qs is fs.qs
        assert fs.qs_without_scope is fs.qs_without_scope
    assert fs.owner_user == member_user
