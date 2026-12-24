"""Tests for sessions.forms — the RepoListField parsing branches and the
agent-model server-side backstop in AgentRunFieldsMixin.clean."""

from __future__ import annotations

import json
from unittest.mock import patch

from django import forms
from django.core.exceptions import ValidationError

import pytest
from mcp_connectors.models import MCPServer
from sessions.forms import AgentRunFieldsMixin, MCPSelectionField, RepoListField

from automation.agent.validators import AgentOverrideError
from codebase.authorization import RepositoryAccessDenied
from tests.unit_tests.conftest import no_site_model
from tests.unit_tests.mcp_connectors.helpers import only_servers
from tests.unit_tests.plugins.helpers import install, plugin_json

pytestmark = pytest.mark.django_db


def test_repo_list_field_optional_empty_bypasses_validation():
    assert RepoListField(required=False).clean("[]") == []


def test_repo_list_field_required_empty_is_rejected():
    with pytest.raises(ValidationError):
        RepoListField(required=True).clean("[]")


def test_repo_list_field_valid_entries_normalize():
    cleaned = RepoListField(required=False).clean('[{"repo_id": "a/b", "ref": "main"}]')
    assert cleaned == [{"repo_id": "a/b", "ref": "main"}]


def test_repo_list_field_malformed_shape_still_errors_when_optional():
    # Not the exactly-empty list, so it must fall through to validate_repo_list.
    with pytest.raises(ValidationError):
        RepoListField(required=False).clean('[{"repo_id": ""}]')


def test_repo_list_field_prepare_value_serializes_empty_as_bracket():
    field = RepoListField(required=False)
    assert field.prepare_value(None) == "[]"
    assert field.prepare_value([]) == "[]"


def test_mcp_selection_field_keeps_absent_distinct_from_deselect_all():
    """`clean()` diffs a submitted selection against the pool, so "nothing was submitted" must not
    arrive as the empty list — that reads as an explicit deselect-all and disables every server."""
    field = MCPSelectionField(required=False)
    assert field.clean("") is None
    assert field.clean(None) is None
    assert field.clean("[]") == []


def test_mcp_selection_field_accepts_list_of_str():
    assert MCPSelectionField(required=False).clean('["a", "b"]') == ["a", "b"]


def test_mcp_selection_field_rejects_non_list():
    with pytest.raises(ValidationError):
        MCPSelectionField(required=False).clean('{"a": 1}')


def test_mcp_selection_field_rejects_non_str_elements():
    with pytest.raises(ValidationError):
        MCPSelectionField(required=False).clean("[1, 2]")


def test_mcp_selection_field_prepare_value_degrades_malformed_string_to_empty():
    field = MCPSelectionField(required=False)
    # A bound-form re-render feeds the raw submitted string back; a malformed one degrades to [].
    assert field.prepare_value("not json") == []
    assert field.prepare_value('["a"]') == ["a"]
    assert field.prepare_value(["a"]) == ["a"]
    assert field.prepare_value(None) == []


_DENIED = RepositoryAccessDenied(["a/b"])


class _RunFieldsForm(AgentRunFieldsMixin, forms.Form):
    pass


def _form_data(**overrides):
    data = {"prompt": "go", "repos": json.dumps([{"repo_id": "a/b", "ref": ""}])}
    data.update(overrides)
    return data


def test_clean_surfaces_agent_model_backstop_error(member_user):
    """If ensure_agent_model_available rejects (no system default), it is surfaced on agent_model."""
    with patch(
        "automation.agent.validators.ensure_agent_model_available", side_effect=AgentOverrideError("no default model")
    ):
        form = _RunFieldsForm(data=_form_data(), user=member_user)
        assert not form.is_valid()
        assert "agent_model" in form.errors


def test_clean_accepts_a_model_only_the_repository_sets(member_user):
    with no_site_model(**{"a/b": "openrouter:m"}):
        form = _RunFieldsForm(data=_form_data(), user=member_user)
        assert form.is_valid(), form.errors


def test_clean_accepts_the_default_model_of_the_owning_service_account(member_user, service_account):
    service_account.default_agent_model = "openrouter:m"
    with no_site_model():
        form = _RunFieldsForm(data=_form_data(), user=member_user, owner=service_account)
        assert form.is_valid(), form.errors

    assert form.cleaned_data["agent_model"] == ""


def test_clean_says_nothing_of_the_model_a_denied_repository_sets(member_user):
    with no_site_model() as get_config, patch("sessions.admission.assert_can_run", side_effect=_DENIED):
        form = _RunFieldsForm(data=_form_data(), user=member_user)
        assert not form.is_valid()

    assert list(form.errors) == ["repos"]
    get_config.assert_not_called()


def test_clean_passes_when_agent_model_available(member_user):
    with patch("automation.agent.validators.ensure_agent_model_available", return_value=None):
        form = _RunFieldsForm(data=_form_data(), user=member_user)
        assert form.is_valid(), form.errors


def test_clean_reports_a_rejected_override_and_a_denied_repo_together(member_user):
    with patch("sessions.admission.assert_can_run", side_effect=RepositoryAccessDenied(["a/b"])):
        form = _RunFieldsForm(data=_form_data(agent_model="nopesuch:model-x"), user=member_user)
        assert not form.is_valid()

    assert form.errors["repos"] == ["Repository not found or not accessible: a/b."]
    assert "Unknown provider prefix 'nopesuch'" in form.errors["agent_model"][0]


def test_the_repo_error_names_every_denied_repository(member_user):
    with (
        patch("automation.agent.validators.ensure_agent_model_available", return_value=None),
        patch("sessions.admission.assert_can_run", side_effect=RepositoryAccessDenied(["a/b", "c/d"])),
    ):
        form = _RunFieldsForm(data=_form_data(), user=member_user)
        assert not form.is_valid()

    assert form.errors["repos"] == ["Repositories not found or not accessible: a/b, c/d."]


@pytest.mark.parametrize(
    ("submitted", "expected"),
    [
        pytest.param('["b"]', {"a": "off", "b": "on"}, id="retuned"),
        pytest.param('["a"]', {}, id="matches-the-defaults"),
        # `[]` is a real answer — the user unchecked every box — and must still diff.
        pytest.param("[]", {"a": "off"}, id="deselect-all"),
        # Absent (Alpine blocked, a scripted POST) must not read as a deselect-all; with no
        # instance and no `mcp_overrides` kwarg, "what is stored" is the untouched pool.
        pytest.param(None, {}, id="absent"),
    ],
)
def test_run_form_diffs_only_a_submitted_selection(member_user, submitted, expected):
    only_servers(("a", MCPServer.Status.ACTIVE), ("b", MCPServer.Status.ON_DEMAND))
    extra = {} if submitted is None else {"mcp_servers": submitted}

    form = _RunFieldsForm(data=_form_data(**extra), user=member_user)

    assert form.is_valid(), form.errors
    assert form.cleaned_data["mcp_overrides"] == expected


@pytest.mark.parametrize(
    ("submitted", "expected"),
    [
        ('{"always": false, "picked": true}', {"always": "off", "picked": "on", "paused": "off"}),
        ('{"always": false, "picked": false}', {"always": "off", "paused": "off"}),
        ('{"picked": false}', {"paused": "off"}),
        (None, {"picked": "on", "paused": "off"}),
    ],
    ids=["retuned", "all-off", "installed-since-the-page", "absent-keeps-the-stored"],
)
def test_run_form_diffs_only_submitted_plugin_switches(member_user, submitted, expected):
    install(member_user, plugin_json(name="always"))
    install(member_user, plugin_json(name="picked"), status="on-demand")
    install(member_user, plugin_json(name="paused"), status="disabled")
    extra = {} if submitted is None else {"plugins": submitted}

    stored = {"picked": "on", "paused": "off"}
    form = _RunFieldsForm(data=_form_data(**extra), user=member_user, plugin_overrides=stored)

    assert form.is_valid(), form.errors
    assert form.cleaned_data["plugin_overrides"] == expected


def test_run_form_refuses_malformed_plugin_switches(member_user):
    form = _RunFieldsForm(data=_form_data(plugins='{"devkit": "on"}'), user=member_user)

    assert not form.is_valid()
    assert form.errors["plugins"] == ["Malformed plugin selection."]
