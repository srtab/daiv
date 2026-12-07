import pytest
from mcp_connectors.models import MCPServer
from mcp_connectors.selection import (
    MAX_SERVER_NAME_LENGTH,
    MAX_SERVER_NAMES,
    PoolEntry,
    build_selection_pool,
    default_names,
    diff_selection,
    effective_selection,
    mcp_picker_context,
    overrides_from_switches,
    parse_server_names,
)

POOL = [
    PoolEntry(name="a", scope="global", description="", is_default=True),
    PoolEntry(name="b", scope="global", description="", is_default=False),
    PoolEntry(name="mine", scope="user", description="", is_default=True),
]


def test_default_names():
    assert default_names(POOL) == {"a", "mine"}


def test_parse_server_names_strips_and_dedupes():
    assert parse_server_names([" a ", "a", "b"]) == ["a", "b"]


@pytest.mark.parametrize(
    "raw",
    [
        "a",
        123,
        [["a"]],
        [1],
        [""],
        ["   "],
        list(range(MAX_SERVER_NAMES + 1)),
        ["a"] * (MAX_SERVER_NAMES + 1),
        ["x" * (MAX_SERVER_NAME_LENGTH + 1)],
    ],
)
def test_parse_server_names_rejects_malformed_and_unbounded_payloads(raw):
    """Both callers parse client JSON straight into a column, and ``diff_selection`` drops
    an unknown name only after it has been held — so shape *and* bounds are checked here."""
    with pytest.raises(ValueError):
        parse_server_names(raw)


def test_diff_selection_emits_only_deviations():
    # untouched (default set exactly) → {}
    assert diff_selection({"a", "mine"}, POOL) == {}
    # turn a default off, turn an on-demand on
    assert diff_selection({"b"}, POOL) == {"a": "off", "b": "on", "mine": "off"}
    # unknown checked name ignored
    assert diff_selection({"a", "mine", "ghost"}, POOL) == {}


def test_effective_selection_roundtrips_with_diff():
    for selected in ({"a", "mine"}, {"b"}, set(), {"a", "b", "mine"}):
        overrides = diff_selection(selected, POOL)
        assert effective_selection(overrides, POOL) == selected


def test_effective_selection_self_heals_stale_on():
    # "on" for a name no longer in the pool is dropped.
    assert effective_selection({"gone": "on"}, POOL) == {"a", "mine"}


@pytest.mark.django_db
def test_build_selection_pool_marks_defaults_and_excludes_disabled(member_user):
    MCPServer.objects.filter(source=MCPServer.Source.BUILTIN).delete()
    MCPServer.objects.create(
        name="g-active",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://g1",
        status=MCPServer.Status.ACTIVE,
    )
    MCPServer.objects.create(
        name="g-ond",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://g2",
        status=MCPServer.Status.ON_DEMAND,
    )
    MCPServer.objects.create(
        name="g-off",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://g3",
        status=MCPServer.Status.DISABLED,
    )
    MCPServer.objects.create(
        name="u1",
        scope=MCPServer.Visibility.USER,
        user=member_user,
        transport=MCPServer.Transport.HTTP,
        url="http://u1",
        status=MCPServer.Status.ACTIVE,
    )
    pool = build_selection_pool(member_user.id)
    by_name = {e.name: e for e in pool}
    assert "g-off" not in by_name
    assert by_name["g-active"].is_default is True and by_name["g-active"].scope == "global"
    assert by_name["g-ond"].is_default is False
    assert by_name["u1"].scope == "user" and by_name["u1"].is_default is True


@pytest.mark.django_db
def test_build_selection_pool_global_shadows_same_named_user_row(member_user):
    """A user row is dropped from the *pool* (not just the runtime set) when an on-demand
    global of the same name exists — the picker must not offer a server that never loads."""
    MCPServer.objects.filter(source=MCPServer.Source.BUILTIN).delete()
    MCPServer.objects.create(
        name="dup",
        scope=MCPServer.Visibility.GLOBAL,
        transport=MCPServer.Transport.HTTP,
        url="http://g",
        status=MCPServer.Status.ON_DEMAND,
    )
    MCPServer.objects.create(
        name="dup",
        scope=MCPServer.Visibility.USER,
        user=member_user,
        transport=MCPServer.Transport.HTTP,
        url="http://u",
        status=MCPServer.Status.ACTIVE,
    )
    pool = build_selection_pool(member_user.id)
    dup_entries = [e for e in pool if e.name == "dup"]
    assert len(dup_entries) == 1
    assert dup_entries[0].scope == "global"


def test_mcp_picker_context_empty_when_field_absent():
    class _StubForm:
        fields: dict = {}

    assert mcp_picker_context(_StubForm()) == {"mcp_pool_global": [], "mcp_pool_user": [], "mcp_selected_json": "[]"}


def test_overrides_from_switches_keeps_only_deviations_from_the_defaults():
    assert overrides_from_switches({"a": True, "b": True, "mine": False}, POOL) == {"b": "on", "mine": "off"}


def test_overrides_from_switches_keeps_the_settings_of_servers_it_does_not_name():
    assert overrides_from_switches({"b": True, "a": True}, POOL, {"a": "off", "mine": "off"}) == {
        "b": "on",
        "mine": "off",
    }


def test_overrides_from_switches_names_the_unknown_and_the_valid_servers():
    with pytest.raises(ValueError, match=r"unknown MCP server\(s\) \['c'\]; valid: \['a', 'b', 'mine'\]"):
        overrides_from_switches({"c": True}, POOL)


def _user_server(name: str, owner) -> MCPServer:
    return MCPServer.objects.create(
        name=name,
        scope=MCPServer.Visibility.USER,
        user=owner,
        transport=MCPServer.Transport.HTTP,
        url=f"http://{name}",
        status=MCPServer.Status.ACTIVE,
    )


@pytest.mark.django_db
def test_form_mcp_sheet_context_uses_the_owner_pool(member_user, admin_user):
    from mcp_connectors.selection import form_mcp_sheet_context

    from schedules.forms import ScheduledJobCreateForm

    MCPServer.objects.filter(source=MCPServer.Source.BUILTIN).delete()
    _user_server("owners", member_user)
    _user_server("viewers", admin_user)

    context = form_mcp_sheet_context(ScheduledJobCreateForm(owner=member_user, user=admin_user))

    assert [row["name"] for row in context["mcp_server_rows"]] == ["owners"]
    assert context["mcp_servers_selected"] == ["owners"]


def test_form_mcp_sheet_context_is_empty_without_the_field():
    from mcp_connectors.selection import form_mcp_sheet_context

    class _StubForm:
        fields: dict = {}

    assert form_mcp_sheet_context(_StubForm()) == {"mcp_server_rows": [], "mcp_servers_selected": []}
