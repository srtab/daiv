from __future__ import annotations

import time

from django import forms
from django.http import QueryDict
from django.template.loader import render_to_string

import pytest
from mcp_connectors import forms as mcp_forms
from mcp_connectors.forms import MCPServerForm, ToolFilterItemsField
from mcp_connectors.models import MCPServer


@pytest.mark.django_db
def test_valid_minimal_form_creates_row():
    form = MCPServerForm(
        data={
            "name": "demo",
            "description": "",
            "transport": "http",
            "url": "http://demo.test/mcp",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
        },
        scope=MCPServer.Visibility.GLOBAL,
    )
    assert form.is_valid(), form.errors
    obj = form.save()
    assert obj.name == "demo"
    assert obj.transport == "http"
    assert obj.tool_filter_items == []


@pytest.mark.django_db
def test_url_validator_wired_to_form():
    """The relaxed validator is actually attached to the form's ``url`` field: an
    internal hostname is accepted and a malformed URL surfaces as a ``url`` error.
    Exhaustive URL accept/reject cases live in ``test_validators.py``."""
    base = {
        "name": "demo",
        "description": "",
        "transport": "http",
        "status": "active",
        "tool_filter_mode": "none",
        "tool_filter_items": "",
    }
    assert MCPServerForm(data={**base, "url": "http://mcp_rt:8000/mcp"}, scope=MCPServer.Visibility.GLOBAL).is_valid()
    bad = MCPServerForm(data={**base, "url": "not-a-url"}, scope=MCPServer.Visibility.GLOBAL)
    assert not bad.is_valid()
    assert "url" in bad.errors


@pytest.mark.django_db
def test_invalid_name_pattern_rejected():
    form = MCPServerForm(
        data={
            "name": "BAD NAME",
            "transport": "http",
            "url": "http://x",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
        },
        scope=MCPServer.Visibility.USER,
    )
    assert not form.is_valid()
    assert "name" in form.errors


@pytest.mark.django_db
def test_tool_filter_items_required_when_mode_not_none():
    form = MCPServerForm(
        data={
            "name": "demo",
            "transport": "http",
            "url": "http://demo",
            "status": "active",
            "tool_filter_mode": "allow",
            "tool_filter_items": "",
        },
        scope=MCPServer.Visibility.USER,
    )
    assert not form.is_valid()
    assert "tool_filter_items" in form.errors


@pytest.mark.django_db
def test_tool_filter_items_parsed_from_newline_separated_text():
    form = MCPServerForm(
        data={
            "name": "demo",
            "transport": "http",
            "url": "http://demo.test/mcp",
            "status": "active",
            "tool_filter_mode": "allow",
            "tool_filter_items": "search_events\nfind_organizations\n",
        },
        scope=MCPServer.Visibility.GLOBAL,
    )
    assert form.is_valid(), form.errors
    obj = form.save()
    assert obj.tool_filter_items == ["search_events", "find_organizations"]


@pytest.mark.django_db
def test_no_filter_stores_no_tool_items():
    existing = MCPServer.objects.create(
        name="demo", transport="http", url="http://demo.test/mcp", tool_filter_mode="allow", tool_filter_items=["a"]
    )
    data = {
        "name": "demo",
        "transport": "http",
        "url": "http://demo.test/mcp",
        "status": "active",
        "tool_filter_mode": "none",
        "tool_filter_items": "a\nb",
    }
    form = MCPServerForm(data=data, instance=existing)
    assert form.is_valid(), form.errors
    assert form.cleaned_data["tool_filter_items"] == []
    assert form.save().tool_filter_items == []
    existing.refresh_from_db()
    assert (existing.tool_filter_mode, existing.tool_filter_items) == ("none", [])


def _formset_data(rows, prefix="headers", initial_forms=0):
    """Build POST data for a Django formset with N rows.

    ``initial_forms`` sets INITIAL_FORMS: rows at an index below it are
    server-rendered (not ``empty_permitted``) and so are always validated —
    the edit path (``initial=…``) mirrored here.
    """
    data = {
        f"{prefix}-TOTAL_FORMS": str(len(rows)),
        f"{prefix}-INITIAL_FORMS": str(initial_forms),
        f"{prefix}-MIN_NUM_FORMS": "0",
        f"{prefix}-MAX_NUM_FORMS": "50",
    }
    for i, row in enumerate(rows):
        for key, value in row.items():
            data[f"{prefix}-{i}-{key}"] = value
    return data


@pytest.mark.django_db
def test_header_formset_literal_and_env_ref_roundtrip():
    from mcp_connectors.forms import MCPServerHeaderFormSet, build_headers_from_formset

    formset_data = _formset_data([
        {"name": "Authorization", "mode": "literal", "value": "Bearer abc"},
        {"name": "X-Trace", "mode": "env_ref", "value": "TRACE"},
    ])
    formset = MCPServerHeaderFormSet(formset_data, prefix="headers")
    assert formset.is_valid(), formset.errors
    headers = build_headers_from_formset(formset, existing=None)
    assert headers == [
        {"name": "Authorization", "mode": "literal", "value": "Bearer abc"},
        {"name": "X-Trace", "mode": "env_ref", "value": "TRACE"},
    ]


@pytest.mark.django_db
def test_header_formset_blank_literal_value_preserves_existing():
    from mcp_connectors.forms import MCPServerHeaderFormSet, build_headers_from_formset

    existing = [{"name": "Authorization", "mode": "literal", "value": "Bearer existing-secret"}]
    # Submitter posts the row but with an empty value — meaning "keep existing".
    formset_data = _formset_data([{"name": "Authorization", "mode": "literal", "value": ""}])
    formset = MCPServerHeaderFormSet(formset_data, prefix="headers")
    assert formset.is_valid(), formset.errors
    merged = build_headers_from_formset(formset, existing=existing)
    assert merged == [{"name": "Authorization", "mode": "literal", "value": "Bearer existing-secret"}]


@pytest.mark.django_db
def test_header_formset_invalid_header_name_rejected():
    from mcp_connectors.forms import MCPServerHeaderFormSet

    formset_data = _formset_data([{"name": "bad header!", "mode": "literal", "value": "x"}])
    formset = MCPServerHeaderFormSet(formset_data, prefix="headers")
    assert not formset.is_valid()


@pytest.mark.django_db
def test_header_formset_env_ref_requires_value():
    """An env_ref with no variable name is useless and must be rejected."""
    from mcp_connectors.forms import MCPServerHeaderFormSet

    formset_data = _formset_data([{"name": "X-Tok", "mode": "env_ref", "value": ""}])
    formset = MCPServerHeaderFormSet(formset_data, prefix="headers")
    assert not formset.is_valid()


@pytest.mark.django_db
def test_header_formset_deletion_drops_header():
    """A row marked for deletion must not be persisted, even if it has a value."""
    from mcp_connectors.forms import MCPServerHeaderFormSet, build_headers_from_formset

    existing = [{"name": "X-Old", "mode": "literal", "value": "secret"}]
    formset_data = _formset_data([{"name": "X-Old", "mode": "literal", "value": "secret", "DELETE": "on"}])
    formset = MCPServerHeaderFormSet(formset_data, prefix="headers")
    assert formset.is_valid(), formset.errors
    assert build_headers_from_formset(formset, existing=existing) == []


@pytest.mark.django_db
def test_header_formset_blank_literal_dropped_on_create():
    """A blank literal with no existing value to preserve (create) is skipped, not persisted empty."""
    from mcp_connectors.forms import MCPServerHeaderFormSet, build_headers_from_formset

    formset_data = _formset_data([{"name": "X-Empty", "mode": "literal", "value": ""}])
    formset = MCPServerHeaderFormSet(formset_data, prefix="headers")
    assert formset.is_valid(), formset.errors
    assert build_headers_from_formset(formset, existing=None) == []


@pytest.mark.django_db
def test_header_formset_blank_extra_row_is_ignored():
    """A blank row (user clicked 'Add header' then left it empty) must be skipped,
    not rejected. The mode ``<select>`` always submits 'literal', which otherwise
    trips ``has_changed`` and fails ``clean_name`` on the empty header name.
    """
    from mcp_connectors.forms import MCPServerHeaderFormSet, build_headers_from_formset

    formset_data = _formset_data([
        {"name": "Authorization", "mode": "literal", "value": "Bearer abc"},
        {"name": "", "mode": "literal", "value": ""},  # blank trailing row
    ])
    formset = MCPServerHeaderFormSet(formset_data, prefix="headers")
    assert formset.is_valid(), formset.errors
    assert build_headers_from_formset(formset, existing=None) == [
        {"name": "Authorization", "mode": "literal", "value": "Bearer abc"}
    ]


@pytest.mark.django_db
def test_header_formset_blank_initial_row_is_rejected_not_ignored():
    """The ``has_changed`` skip is gated on ``empty_permitted``: a blank row at an
    initial index (a server-rendered row the user cleared) must still be rejected,
    not silently dropped. Guards against simplifying the override to an
    unconditional 'blank row is unchanged'.
    """
    from mcp_connectors.forms import MCPServerHeaderFormSet

    # INITIAL_FORMS=1 → index 0 is not empty_permitted, so the blank name surfaces.
    formset_data = _formset_data([{"name": "", "mode": "literal", "value": ""}], initial_forms=1)
    formset = MCPServerHeaderFormSet(formset_data, prefix="headers")
    assert not formset.is_valid()
    assert "name" in formset.errors[0]


@pytest.mark.django_db
def test_header_formset_value_without_name_is_rejected():
    """A value with no header name is a mistake, not an empty row — it must error
    (distinguishes the 'both blank → skip' override from 'value present, name blank').
    """
    from mcp_connectors.forms import MCPServerHeaderFormSet

    formset_data = _formset_data([{"name": "", "mode": "literal", "value": "orphan"}])
    formset = MCPServerHeaderFormSet(formset_data, prefix="headers")
    assert not formset.is_valid()
    assert "name" in formset.errors[0]


@pytest.mark.django_db
def test_reserved_name_rejected():
    """Names that collide with non-slug URL segments are rejected at the form layer."""
    form = MCPServerForm(
        data={
            "name": "test",
            "transport": "http",
            "url": "http://x.test",
            "status": "active",
            "tool_filter_mode": "none",
        },
        scope=MCPServer.Visibility.USER,
    )
    assert not form.is_valid()
    assert "name" in form.errors


@pytest.mark.django_db
def test_name_cannot_change_on_edit():
    from mcp_connectors.models import MCPServer

    obj = MCPServer.objects.create(name="orig", transport="http", url="http://x.test")
    form = MCPServerForm(
        instance=obj,
        data={
            "name": "renamed",
            "transport": "http",
            "url": "http://x.test",
            "status": "active",
            "tool_filter_mode": "none",
            "tool_filter_items": "",
        },
    )
    assert not form.is_valid()
    assert "name" in form.errors


@pytest.mark.django_db
def test_name_widget_readonly_on_edit_not_on_create():
    create_form = MCPServerForm(scope=MCPServer.Visibility.USER)
    assert "readonly" not in create_form.fields["name"].widget.attrs

    obj = MCPServer.objects.create(name="fixed", transport="http", url="http://x.test")
    edit_form = MCPServerForm(instance=obj)
    assert edit_form.fields["name"].widget.attrs.get("readonly")


@pytest.mark.django_db
def test_form_renders_textarea_when_no_discovered_tools():
    from mcp_connectors.models import MCPServer

    obj = MCPServer.objects.create(name="demo", transport="http", url="http://demo.test")
    form = MCPServerForm(instance=obj)
    assert isinstance(form.fields["tool_filter_items"], ToolFilterItemsField)
    assert isinstance(form.fields["tool_filter_items"].widget, forms.Textarea)


@pytest.mark.django_db
def test_tools_discovered_produce_checkbox_rows():
    from mcp_connectors.forms import build_tool_choices

    rows = build_tool_choices(
        [{"name": "search_events", "description": "Find events"}, {"name": "find_orgs", "description": "Look up orgs"}],
        [],
    )
    names = {r["name"] for r in rows}
    assert {"search_events", "find_orgs"} <= names


@pytest.mark.django_db
def test_form_with_checkboxes_saves_selected_items():
    from mcp_connectors.models import MCPServer

    obj = MCPServer.objects.create(name="demo", transport="http", url="http://demo.test")
    form = MCPServerForm(
        instance=obj,
        data={
            "name": "demo",
            "transport": "http",
            "url": "http://demo.test",
            "status": "active",
            "tool_filter_mode": "allow",
            "tool_filter_items": ["search_events"],
        },
    )
    assert form.is_valid(), form.errors
    obj = form.save()
    assert obj.tool_filter_items == ["search_events"]


@pytest.mark.django_db
def test_persisted_not_discovered_item_still_listed():
    from mcp_connectors.forms import build_tool_choices

    rows = build_tool_choices([{"name": "current_tool", "description": ""}], ["renamed_tool"])
    row = next(r for r in rows if r["name"] == "renamed_tool")
    assert row["available"] is False  # rendered by the template as "not in current tool list"
    assert row["checked"] is True


@pytest.mark.django_db
def test_form_falls_back_to_textarea_when_discovery_returns_empty():
    """Empty discovered_tools must keep the textarea — a transient discovery failure must not wipe the filter."""
    from mcp_connectors.models import MCPServer

    obj = MCPServer.objects.create(
        name="demo", transport="http", url="http://demo.test", tool_filter_mode="allow", tool_filter_items=["t1", "t2"]
    )
    form = MCPServerForm(instance=obj)
    assert isinstance(form.fields["tool_filter_items"], ToolFilterItemsField)
    assert isinstance(form.fields["tool_filter_items"].widget, forms.Textarea)
    assert "t1" in form.fields["tool_filter_items"].initial
    assert "t2" in form.fields["tool_filter_items"].initial


def _base_form_data(**overrides):
    data = {
        "name": "multi",
        "description": "",
        "transport": "http",
        "url": "http://multi.test/mcp",
        "status": "active",
        "tool_filter_mode": "allow",
    }
    data.update(overrides)
    return data


@pytest.mark.django_db
def test_tool_filter_items_accepts_repeated_checkbox_values():
    qd = QueryDict(mutable=True)
    qd.update(_base_form_data())
    qd.setlist("tool_filter_items", ["tool_a", "tool_b"])
    form = MCPServerForm(qd, scope=MCPServer.Visibility.GLOBAL)
    assert form.is_valid(), form.errors
    assert form.cleaned_data["tool_filter_items"] == ["tool_a", "tool_b"]


@pytest.mark.django_db
def test_tool_filter_items_accepts_newline_joined_textarea():
    qd = QueryDict(mutable=True)
    qd.update(_base_form_data(tool_filter_items="tool_a\n tool_b \n\n"))
    form = MCPServerForm(qd, scope=MCPServer.Visibility.GLOBAL)
    assert form.is_valid(), form.errors
    assert form.cleaned_data["tool_filter_items"] == ["tool_a", "tool_b"]


@pytest.mark.django_db
def test_tool_filter_items_empty_with_mode_still_errors():
    qd = QueryDict(mutable=True)
    qd.update(_base_form_data(tool_filter_items=""))
    form = MCPServerForm(qd, scope=MCPServer.Visibility.GLOBAL)
    assert not form.is_valid()
    assert "tool_filter_items" in form.errors


def test_build_tool_choices_marks_discovered_and_selected():
    from mcp_connectors.forms import build_tool_choices

    rows = build_tool_choices(
        [{"name": "search_events", "description": "Find events"}, {"name": "find_orgs", "description": "Look up orgs"}],
        ["search_events"],
    )
    by_name = {r["name"]: r for r in rows}
    assert by_name["search_events"]["checked"] is True
    assert by_name["search_events"]["available"] is True
    assert by_name["search_events"]["description"] == "Find events"
    assert by_name["find_orgs"]["checked"] is False
    assert by_name["find_orgs"]["available"] is True


def test_build_tool_choices_carries_read_only_hint():
    """readOnlyHint flows through tri-state; unannotated and not-discovered rows are None."""
    from mcp_connectors.forms import build_tool_choices

    rows = build_tool_choices(
        [
            {"name": "reader", "description": "", "read_only": True},
            {"name": "writer", "description": "", "read_only": False},
            {"name": "unknown", "description": ""},  # server didn't annotate
        ],
        ["gone"],  # selected but not discovered
    )
    by_name = {r["name"]: r for r in rows}
    assert by_name["reader"]["read_only"] is True
    assert by_name["writer"]["read_only"] is False
    assert by_name["unknown"]["read_only"] is None
    assert by_name["gone"]["read_only"] is None
    assert by_name["gone"]["available"] is False


def test_build_tool_choices_appends_persisted_not_discovered_last():
    from mcp_connectors.forms import build_tool_choices

    rows = build_tool_choices([{"name": "current_tool", "description": ""}], ["renamed_tool"])
    by_name = {r["name"]: r for r in rows}
    assert by_name["renamed_tool"]["available"] is False
    assert by_name["renamed_tool"]["checked"] is True
    assert rows[-1]["name"] == "renamed_tool"  # extras appended after discovered


def test_build_tool_choices_empty_when_no_discovery():
    """No live list → empty result, so the caller falls back to the textarea and
    never wipes a persisted allow/block filter."""
    from mcp_connectors.forms import build_tool_choices

    assert build_tool_choices([], ["t1", "t2"]) == []
    assert build_tool_choices(None, ["t1"]) == []


def test_build_tool_choices_skips_empty_and_deduplicates():
    from mcp_connectors.forms import build_tool_choices

    rows = build_tool_choices(
        [{"name": "a", "description": "x"}, {"name": ""}, {"name": "a", "description": "dup"}], ["a", "a", "extra"]
    )
    names = [r["name"] for r in rows]
    assert names == ["a", "extra"]  # blank dropped, "a" deduped, extra appended once


# ---------------------------------------------------------------------------
# Scope is not a form field: the create view passes it as the ``scope=`` kwarg
# (members always get "user"), and on edit it comes from the instance.
# ---------------------------------------------------------------------------


def _data(**over):
    d = {
        "name": "srv",
        "description": "",
        "transport": "http",
        "url": "https://x.test/mcp",
        "status": "active",
        "tool_filter_mode": "none",
    }
    d.update(over)
    return d


@pytest.mark.django_db
def test_user_server_save_sets_owner(member_user):
    form = MCPServerForm(data=_data(), user=member_user, scope=MCPServer.Visibility.USER)
    assert form.is_valid(), form.errors
    obj = form.save()
    assert obj.scope == MCPServer.Visibility.USER
    assert obj.user_id == member_user.id


@pytest.mark.django_db
def test_editing_a_service_accounts_server_keeps_its_owner(service_account, admin_user):
    server = MCPServer.objects.create(
        name="srv", scope=MCPServer.Visibility.USER, user=service_account, transport="http", url="https://x.test/mcp"
    )
    form = MCPServerForm(data=_data(description="edited"), instance=server, user=admin_user)
    assert form.is_valid(), form.errors
    form.save()
    server.refresh_from_db()
    assert server.user_id == service_account.id


@pytest.mark.django_db
def test_user_create_rejects_name_of_existing_global(member_user):
    MCPServer.objects.create(
        name="taken", scope=MCPServer.Visibility.GLOBAL, transport=MCPServer.Transport.HTTP, url="https://g.test/mcp"
    )
    form = MCPServerForm(data=_data(name="taken"), user=member_user, scope=MCPServer.Visibility.USER)
    assert not form.is_valid()
    assert "name" in form.errors


@pytest.mark.django_db
def test_global_create_rejects_duplicate_global_name():
    """A second global server with an existing global name is a duplicate under
    ``mcp_global_name_unique``. Because ``scope`` isn't a form field, the conditional
    constraint is skipped in ModelForm validation — the form's ``clean()`` must catch
    it so the user gets a field error instead of a 500 (IntegrityError) on ``save()``."""
    MCPServer.objects.create(
        name="taken", scope=MCPServer.Visibility.GLOBAL, transport=MCPServer.Transport.HTTP, url="https://g.test/mcp"
    )
    form = MCPServerForm(data=_data(name="taken"), scope=MCPServer.Visibility.GLOBAL)
    assert not form.is_valid()
    assert "name" in form.errors


@pytest.mark.django_db
def test_user_create_rejects_duplicate_own_name(member_user):
    """A user can't have two personal servers sharing a name (``mcp_user_name_unique``);
    caught in ``clean()`` rather than surfacing as a ``save()`` IntegrityError."""
    MCPServer.objects.create(
        name="mine",
        scope=MCPServer.Visibility.USER,
        user=member_user,
        transport=MCPServer.Transport.HTTP,
        url="https://u.test/mcp",
    )
    form = MCPServerForm(data=_data(name="mine"), user=member_user, scope=MCPServer.Visibility.USER)
    assert not form.is_valid()
    assert "name" in form.errors


@pytest.mark.django_db
def test_user_create_allows_name_used_by_another_user(member_user, admin_user):
    """The same personal name for two different users is legal — the constraint is
    per (user, name). The ``clean()`` duplicate check must be user-scoped, not a
    blanket per-name check that would wrongly reject this."""
    MCPServer.objects.create(
        name="shared",
        scope=MCPServer.Visibility.USER,
        user=admin_user,
        transport=MCPServer.Transport.HTTP,
        url="https://u.test/mcp",
    )
    form = MCPServerForm(data=_data(name="shared"), user=member_user, scope=MCPServer.Visibility.USER)
    assert form.is_valid(), form.errors


def _taken_names(user):
    MCPServer.objects.create(
        name="taken", scope=MCPServer.Visibility.GLOBAL, transport=MCPServer.Transport.HTTP, url="https://g.test/mcp"
    )
    MCPServer.objects.create(
        name="mine",
        scope=MCPServer.Visibility.USER,
        user=user,
        transport=MCPServer.Transport.HTTP,
        url="https://u.test/mcp",
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("Bad Name", "Use lowercase letters, digits and dashes, starting with a letter or digit."),
        ("new", "'new' is a reserved name and cannot be used."),
        ("taken", "'taken' is already used by a global MCP server. Choose a different name."),
        ("mine", "An MCP server named 'mine' already exists. Choose a different name."),
    ],
    ids=["bad-shape", "reserved", "global-collision", "own-duplicate"],
)
def test_name_problem_matches_form_errors(member_user, name, message):
    _taken_names(member_user)
    form = MCPServerForm(data=_data(name=name), user=member_user, scope=MCPServer.Visibility.USER)

    assert mcp_forms.name_problem(name, scope=MCPServer.Visibility.USER, user=member_user) == message
    assert not form.is_valid()
    assert form.errors["name"] == [message]


@pytest.mark.django_db
def test_name_problem_for_everyone_checks_only_global_names(member_user, admin_user):
    _taken_names(member_user)

    assert mcp_forms.name_problem("fresh", scope=MCPServer.Visibility.USER, user=member_user) is None
    assert mcp_forms.name_problem("mine", scope=MCPServer.Visibility.GLOBAL, user=admin_user) is None
    assert (
        mcp_forms.name_problem("taken", scope=MCPServer.Visibility.GLOBAL, user=admin_user)
        == "An MCP server named 'taken' already exists. Choose a different name."
    )


# ---------------------------------------------------------------------------
# Fix 2: MCPServerHeaderForm literal_only
# ---------------------------------------------------------------------------


def test_header_form_literal_only_excludes_env_ref():
    """MCPServerHeaderForm(literal_only=True) must restrict mode to LITERAL only."""
    from mcp_connectors.forms import MCPServerHeaderForm
    from mcp_connectors.models import MCPServer

    form = MCPServerHeaderForm(literal_only=True)
    choice_values = [v for v, _label in form.fields["mode"].choices]
    assert MCPServer.HeaderMode.ENV_REF.value not in choice_values
    assert MCPServer.HeaderMode.LITERAL.value in choice_values


def test_header_form_literal_only_rejects_env_ref_submission():
    """A bound literal_only form submitting mode=env_ref must be invalid."""
    from mcp_connectors.forms import MCPServerHeaderForm

    form = MCPServerHeaderForm(data={"name": "Authorization", "mode": "env_ref", "value": "MY_VAR"}, literal_only=True)
    assert not form.is_valid()
    assert "mode" in form.errors


@pytest.mark.django_db
def test_edit_ignores_smuggled_scope_in_post_data(member_user):
    """Scope is not a form field on edit: a POSTed 'scope' key (e.g. a tampered
    request) has nothing to bind to and is silently ignored. ``save()`` only
    assigns ``self.scope`` to the instance for NEW rows (``instance.pk is None``),
    so an edit's instance.scope is never touched by the form at all."""
    obj = MCPServer.objects.create(
        name="scoped", scope=MCPServer.Visibility.USER, user=member_user, transport="http", url="https://x.test/mcp"
    )
    form = MCPServerForm(
        instance=obj,
        user=member_user,
        data={
            "name": "scoped",
            "transport": "http",
            "url": "https://x.test/mcp",
            "status": "active",
            "tool_filter_mode": "none",
            "scope": "global",  # attacker-controlled value — must be ignored; not a form field
        },
    )
    assert "scope" not in form.fields
    assert form.is_valid(), form.errors
    saved = form.save()
    assert saved.scope == MCPServer.Visibility.USER


@pytest.mark.django_db
def test_form_persists_status(admin_user):
    form = MCPServerForm(
        data={
            "name": "srv",
            "description": "",
            "transport": "http",
            "url": "http://x",
            "status": "on-demand",
            "tool_filter_mode": "none",
        },
        user=admin_user,
        scope=MCPServer.Visibility.GLOBAL,
    )
    assert form.is_valid(), form.errors
    obj = form.save()
    assert obj.status == MCPServer.Status.ON_DEMAND


# ---------------------------------------------------------------------------
# Segmented controls must carry their value without JS
# ---------------------------------------------------------------------------


def _radio_for(html: str, value: str) -> str:
    marker = f'value="{value}"'
    start = html.index(marker)
    return html[start : html.index(">", start)]


@pytest.mark.django_db
def test_segmented_control_renders_checked_for_the_stored_value():
    """The radios are the only carrier of `status`, which is required with no blank choice.
    Relying on Alpine alone to check one makes the form unsubmittable the moment the var
    behind `x-model` is unavailable — which is exactly how it shipped."""
    server = MCPServer.objects.create(
        name="graded", transport=MCPServer.Transport.HTTP, url="http://g", status=MCPServer.Status.ON_DEMAND
    )
    html = render_to_string(
        "core/_segmented_field.html", {"field": MCPServerForm(instance=server)["status"], "model": "serverStatus"}
    )

    assert "checked" in _radio_for(html, "on-demand")
    assert "checked" not in _radio_for(html, "active")
    assert "checked" not in _radio_for(html, "disabled")


@pytest.mark.django_db
def test_segmented_control_checks_the_field_default_on_a_create_form():
    form = MCPServerForm(scope=MCPServer.Visibility.GLOBAL)
    html = render_to_string("core/_segmented_field.html", {"field": form["status"], "model": "serverStatus"})

    assert "checked" in _radio_for(html, "active")
    assert "checked" not in _radio_for(html, "disabled")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url", ["http://169.254.169.254/mcp", "http://127.1:8000/mcp", "http://[::ffff:10.0.0.1]/mcp", "http://localhost/"]
)
def test_personal_server_on_an_internal_address_is_refused(member_user, url):
    form = MCPServerForm(data=_data(url=url), user=member_user, scope=MCPServer.Visibility.USER)

    assert not form.is_valid()
    assert "public address" in form.errors["url"][0]


@pytest.mark.django_db
def test_personal_server_whose_name_resolves_internally_is_refused(member_user, fake_dns):
    fake_dns.add("mcp_rt", "172.18.0.9")

    form = MCPServerForm(data=_data(url="http://mcp_rt:8000/mcp"), user=member_user, scope=MCPServer.Visibility.USER)

    assert not form.is_valid()
    assert "mcp_rt" in form.errors["url"][0]
    assert "172.18.0.9" not in form.errors["url"][0]


@pytest.mark.django_db
def test_personal_server_whose_lookup_hangs_is_refused_once_the_check_times_out(member_user, monkeypatch, hung_dns):
    monkeypatch.setattr(mcp_forms, "_URL_CHECK_TIMEOUT_SECONDS", 0.1)
    started = time.monotonic()

    form = MCPServerForm(data=_data(url="https://slow.test/mcp"), user=member_user, scope=MCPServer.Visibility.USER)

    assert not form.is_valid()
    assert "slow.test" in form.errors["url"][0]
    assert time.monotonic() - started < 2


@pytest.mark.django_db
def test_personal_server_on_a_public_address_is_accepted(member_user, fake_dns):
    fake_dns.add("mcp.example.com", "93.184.216.34")

    form = MCPServerForm(
        data=_data(url="https://mcp.example.com/mcp"), user=member_user, scope=MCPServer.Visibility.USER
    )

    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_personal_server_whose_name_does_not_resolve_gets_the_answer_an_internal_one_gets(member_user, fake_dns):
    fake_dns.add("internal.test", "10.0.0.5")
    errors = {}
    for host in ("internal.test", "unknown.test"):
        form = MCPServerForm(data=_data(url=f"https://{host}/mcp"), user=member_user, scope=MCPServer.Visibility.USER)
        assert not form.is_valid()
        errors[host] = form.errors["url"][0].replace(host, "HOST")

    assert errors["internal.test"] == errors["unknown.test"]


@pytest.mark.django_db
@pytest.mark.parametrize("url", ["https://internal.test/mcp", "http://127.0.0.1/mcp", "https://unknown.test/mcp"])
def test_a_refused_address_is_marked_the_same_whatever_the_reason(member_user, fake_dns, url):
    fake_dns.add("internal.test", "10.0.0.5")

    form = MCPServerForm(data=_data(url=url), user=member_user, scope=MCPServer.Visibility.USER)

    assert form.address_blocked


@pytest.mark.django_db
def test_a_malformed_url_is_not_a_refused_address(member_user):
    form = MCPServerForm(data=_data(url="ftp://x.test/mcp"), user=member_user, scope=MCPServer.Visibility.USER)

    assert form.errors["url"]
    assert not form.address_blocked


@pytest.mark.django_db
def test_personal_server_in_an_allowed_internal_network_is_accepted(member_user, fake_dns, allow_internal_networks):
    allow_internal_networks("10.0.0.0/8")
    fake_dns.add("mcp.corp.example", "10.1.2.3")

    form = MCPServerForm(
        data=_data(url="https://mcp.corp.example/mcp"), user=member_user, scope=MCPServer.Visibility.USER
    )

    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_personal_server_refusal_names_allowed_internal_addresses_once_an_internal_network_is_allowed(
    member_user, fake_dns, allow_internal_networks
):
    allow_internal_networks("10.0.0.0/8")
    fake_dns.add("mcp.corp.example", "192.168.1.5")

    form = MCPServerForm(
        data=_data(url="https://mcp.corp.example/mcp"), user=member_user, scope=MCPServer.Visibility.USER
    )

    assert not form.is_valid()
    assert form.errors["url"] == [
        "Personal MCP servers must use a host that resolves to public or allowed internal addresses only; "
        "mcp.corp.example does not."
    ]


@pytest.mark.django_db
def test_global_server_may_use_an_internal_address(fake_dns):
    fake_dns.add("mcp_rt", "172.18.0.9")

    form = MCPServerForm(data=_data(url="http://mcp_rt:8000/mcp"), scope=MCPServer.Visibility.GLOBAL)

    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_editing_a_personal_server_rechecks_its_address(member_user, fake_dns):
    server = MCPServer.objects.create(
        name="srv", scope=MCPServer.Visibility.USER, user=member_user, transport="http", url="https://old.test/mcp"
    )
    fake_dns.add("new.test", "10.0.0.7")

    form = MCPServerForm(data=_data(url="https://new.test/mcp"), instance=server, user=member_user)

    assert not form.is_valid()
    assert "url" in form.errors


@pytest.mark.django_db
@pytest.mark.parametrize("url", ["https://a..b/mcp", "https://" + "x" * 64 + ".com/mcp"])
def test_personal_server_with_an_unencodable_host_is_refused(member_user, url):
    form = MCPServerForm(data=_data(url=url), user=member_user, scope=MCPServer.Visibility.USER)

    assert not form.is_valid()
    assert "public addresses only" in form.errors["url"][0]


@pytest.mark.django_db
def test_editing_a_personal_server_without_changing_its_address_skips_the_lookup(member_user, fake_dns):
    server = MCPServer.objects.create(
        name="srv", scope=MCPServer.Visibility.USER, user=member_user, transport="http", url="https://x.test/mcp"
    )

    form = MCPServerForm(data=_data(description="renamed"), instance=server, user=member_user)

    assert form.is_valid(), form.errors
    assert fake_dns.lookups == []


@pytest.mark.django_db
def test_allow_with_no_tools_says_switch_one_on_or_disable():
    form = MCPServerForm(
        data={
            "name": "demo",
            "transport": "http",
            "url": "http://demo",
            "status": "active",
            "tool_filter_mode": "allow",
            "tool_filter_items": "",
        },
        scope=MCPServer.Visibility.USER,
    )
    assert not form.is_valid()
    assert form.errors["tool_filter_items"] == ["Switch on at least one tool, or set the server to Disabled."]


def _synced_global(*tools):
    return MCPServer.objects.create(
        name="srv",
        scope=MCPServer.Visibility.GLOBAL,
        transport="http",
        url="https://x.test/mcp",
        discovered_tools=[{"name": t} for t in tools],
    )


@pytest.mark.django_db
def test_block_naming_every_discovered_tool_says_switch_one_on_or_disable(admin_user):
    server = _synced_global("a", "b")
    form = MCPServerForm(
        data=_data(tool_filter_mode="block", tool_filter_items="a\nb\ngone"), instance=server, user=admin_user
    )
    assert not form.is_valid()
    assert form.errors["tool_filter_items"] == ["Switch on at least one tool, or set the server to Disabled."]


@pytest.mark.django_db
def test_allow_naming_only_gone_tools_says_switch_one_on_or_disable(admin_user):
    server = _synced_global("a", "b")
    form = MCPServerForm(
        data=_data(tool_filter_mode="allow", tool_filter_items="gone"), instance=server, user=admin_user
    )
    assert not form.is_valid()
    assert form.errors["tool_filter_items"] == ["Switch on at least one tool, or set the server to Disabled."]


@pytest.mark.django_db
def test_allow_keeping_one_discovered_tool_on_is_valid(admin_user):
    server = _synced_global("a", "b")
    form = MCPServerForm(
        data=_data(tool_filter_mode="allow", tool_filter_items="gone\nb"), instance=server, user=admin_user
    )
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_block_leaving_one_discovered_tool_on_is_valid(admin_user):
    server = _synced_global("a", "b")
    form = MCPServerForm(data=_data(tool_filter_mode="block", tool_filter_items="a"), instance=server, user=admin_user)
    assert form.is_valid(), form.errors
