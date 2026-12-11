import json
from types import SimpleNamespace

from django.urls import reverse
from django.utils.cache import has_vary_header

import pytest
from sandbox_envs.models import SandboxEnvironment, Visibility

from accounts.models import Role, User
from tests.unit_tests.test_picker_popovers import CONTAINER as POPOVER_CONTAINER


@pytest.fixture
def user(db) -> User:
    SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).delete()
    return User.objects.create_user(username="u", email="u@e.com", password="x")  # noqa: S106


@pytest.fixture
def admin(db) -> User:
    SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).delete()
    return User.objects.create_user(username="a", email="a@e.com", password="x", role=Role.ADMIN)  # noqa: S106


@pytest.mark.django_db
def test_list_shows_user_envs_and_globals(client, user):
    SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="x")
    SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Default", base_image="g", is_default=True)
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:list"))
    assert resp.status_code == 200
    assert b"dev" in resp.content
    assert b"Default" in resp.content


@pytest.mark.django_db
def test_non_admin_cannot_edit_global(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Default", base_image="g", is_default=True)
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]))
    assert resp.status_code == 403


@pytest.mark.django_db
def test_admin_can_edit_global(client, admin):
    env = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Default", base_image="g", is_default=True)
    client.force_login(admin)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200


@pytest.mark.django_db
def test_user_cannot_see_other_users_envs(client, user, db):
    other = User.objects.create_user(username="other", email="o@e.com", password="x")  # noqa: S106
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=other, name="dev", base_image="x")
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]))
    assert resp.status_code == 404


@pytest.mark.django_db
def test_delete_global_default_blocked_renders_inline_error(client, admin):
    env = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Default", base_image="g", is_default=True)
    client.force_login(admin)
    resp = client.post(reverse("sandbox_envs:delete", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    rendered = [t.name for t in resp.templates]
    assert "sandbox_envs/_delete_body.html" in rendered
    assert resp.context["delete_error"]
    assert "default" in resp.context["delete_error"].lower()
    assert SandboxEnvironment.objects.filter(pk=env.id).exists()


@pytest.mark.django_db
def test_set_default_htmx_returns_global_envs_fragment(client, admin):
    old = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Old", base_image="g", is_default=True)
    new = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="New", base_image="g")
    client.force_login(admin)

    resp = client.post(reverse("sandbox_envs:set_default", args=[new.id]), HTTP_HX_REQUEST="true")

    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("text/html")
    rendered = [t.name for t in resp.templates]
    assert "sandbox_envs/_global_envs.html" in rendered
    assert "base_app.html" not in rendered
    new.refresh_from_db()
    old.refresh_from_db()
    assert new.is_default
    assert not old.is_default


@pytest.mark.django_db
def test_set_default_rejects_non_admin(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="g", base_image="x")
    client.force_login(user)

    resp = client.post(reverse("sandbox_envs:set_default", args=[env.id]))

    assert resp.status_code == 403
    env.refresh_from_db()
    assert not env.is_default


@pytest.mark.django_db
def test_set_default_rejects_user_scope_env(client, admin):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=admin, name="dev", base_image="x")
    client.force_login(admin)

    resp = client.post(reverse("sandbox_envs:set_default", args=[env.id]))

    assert resp.status_code == 404


@pytest.mark.django_db
def test_user_cannot_delete_other_users_env(client, user):
    other = User.objects.create_user(username="other", email="o@e.com", password="x")  # noqa: S106
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=other, name="dev", base_image="x")
    client.force_login(user)

    resp = client.post(reverse("sandbox_envs:delete", args=[env.id]))

    assert resp.status_code == 404
    assert SandboxEnvironment.objects.filter(pk=env.id).exists()


@pytest.mark.django_db
def test_set_default_non_htmx_redirects(client, admin):
    SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Old", base_image="g", is_default=True)
    new = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="New", base_image="g")
    client.force_login(admin)

    resp = client.post(reverse("sandbox_envs:set_default", args=[new.id]))

    assert resp.status_code == 302
    assert resp["Location"] == reverse("sandbox_envs:list")


@pytest.mark.django_db
def test_create_htmx_get_returns_form_body_fragment(client, user):
    client.force_login(user)

    resp = client.get(reverse("sandbox_envs:create"), HTTP_HX_REQUEST="true")

    assert resp.status_code == 200
    rendered = [t.name for t in resp.templates]
    assert "sandbox_envs/_form_body.html" in rendered
    assert "base_app.html" not in rendered
    assert b'hx-post="' in resp.content


@pytest.mark.django_db
def test_create_htmx_post_success_fires_env_created(client, user):
    client.force_login(user)

    resp = client.post(
        reverse("sandbox_envs:create"),
        data={
            "name": "drawer-env",
            "description": "",
            "scope": Visibility.USER,
            "base_image": "alpine:latest",
            "network_choice": "off",
            "memory_value": "",
            "memory_unit": "MiB",
            "env_vars_json": "[]",
        },
        HTTP_HX_REQUEST="true",
    )

    assert resp.status_code == 204
    trigger = json.loads(resp.headers["HX-Trigger"])
    env = SandboxEnvironment.objects.get(name="drawer-env")
    payload = trigger["env-created"]
    assert payload == {
        "id": str(env.id),
        "name": "drawer-env",
        "scope": Visibility.USER,
        "scope_display": env.get_scope_display(),
        "is_default": env.is_default,
        "summary": env.summary,
    }
    assert env.user == user


@pytest.mark.django_db
def test_create_htmx_post_invalid_returns_form_body_with_errors(client, user):
    client.force_login(user)

    resp = client.post(
        reverse("sandbox_envs:create"),
        data={"name": "", "base_image": "", "env_vars_json": "[]"},
        HTTP_HX_REQUEST="true",
    )

    assert resp.status_code == 200
    rendered = [t.name for t in resp.templates]
    assert "sandbox_envs/_form_body.html" in rendered
    assert "base_app.html" not in rendered
    assert "HX-Trigger" not in resp.headers
    assert resp.context["form"].errors
    assert b"field-error" in resp.content
    assert not SandboxEnvironment.objects.filter(scope=Visibility.USER, user=user).exists()


@pytest.mark.django_db
def test_edit_htmx_fragment_shows_delete_button(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="x")
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    assert b"'open-env-drawer'" in resp.content
    assert reverse("sandbox_envs:delete", args=[env.id]).encode() in resp.content


@pytest.mark.django_db
def test_create_htmx_fragment_does_not_show_delete_button(client, user):
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:create"), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    assert b"btn-danger-outline" not in resp.content


@pytest.mark.django_db
def test_edit_template_does_not_leak_secret_values(client, user):
    env = SandboxEnvironment.objects.create(
        scope=Visibility.USER,
        user=user,
        name="dev",
        base_image="alpine:latest",
        env_vars=[{"name": "TOKEN", "value": "real-secret", "is_secret": True}],
    )
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    assert b"real-secret" not in resp.content


@pytest.mark.django_db
def test_create_context_includes_global_default_summary(client, user):
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:create"), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    summary = resp.context["global_default_summary"]
    assert set(summary.keys()) == {"memory", "cpus", "has_memory", "has_cpus"}


@pytest.mark.django_db
def test_edit_htmx_get_returns_form_body_fragment(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine")
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    rendered = [t.name for t in resp.templates]
    assert "sandbox_envs/_form_body.html" in rendered
    assert "base_app.html" not in rendered


@pytest.mark.django_db
def test_edit_htmx_post_success_fires_env_updated(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine")
    client.force_login(user)
    resp = client.post(
        reverse("sandbox_envs:edit", args=[env.id]),
        data={
            "name": "dev-renamed",
            "description": "",
            "scope": Visibility.USER,
            "base_image": "alpine:latest",
            "memory_value": "",
            "memory_unit": "MiB",
            "network_choice": "off",
            "env_vars_json": "[]",
        },
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 204
    trigger = json.loads(resp.headers["HX-Trigger"])
    env.refresh_from_db()
    assert trigger["env-updated"] == {
        "id": str(env.id),
        "name": "dev-renamed",
        "scope": Visibility.USER,
        "scope_display": env.get_scope_display(),
        "is_default": env.is_default,
        "summary": env.summary,
    }


@pytest.mark.django_db
def test_edit_htmx_post_invalid_returns_form_body_with_errors(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine")
    client.force_login(user)
    resp = client.post(
        reverse("sandbox_envs:edit", args=[env.id]),
        data={"name": "", "base_image": "", "env_vars_json": "[]"},
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 200
    rendered = [t.name for t in resp.templates]
    assert "sandbox_envs/_form_body.html" in rendered
    assert "HX-Trigger" not in resp.headers
    assert resp.context["form"].errors


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("repo_ids_json", "message"),
    [('["acme/foo"]', "already claimed by environment 'a'"), ('["acme/bar", "acme/bar"]', "Duplicate repo id")],
)
def test_create_post_rejected_repo_ids_render_as_field_error(client, user, repo_ids_json, message):
    SandboxEnvironment.objects.create(
        scope=Visibility.USER, user=user, name="a", base_image="alpine", repo_ids=["acme/foo"]
    )
    client.force_login(user)
    resp = client.post(
        reverse("sandbox_envs:create"),
        data={
            "name": "b",
            "scope": Visibility.USER,
            "base_image": "alpine",
            "network_choice": "off",
            "memory_unit": "MiB",
            "env_vars_json": "[]",
            "repo_ids_json": repo_ids_json,
        },
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 200
    assert "HX-Trigger" not in resp.headers
    assert message in resp.context["form"].errors["repo_ids_json"][0]
    assert not SandboxEnvironment.objects.filter(name="b").exists()


@pytest.mark.django_db
def test_edit_global_default_sets_is_default_form_true(client, admin):
    SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).delete()
    env = SandboxEnvironment.objects.create(
        scope=Visibility.GLOBAL, name="Default", base_image="python:3.14", is_default=True
    )
    client.force_login(admin)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    assert resp.context["is_default_form"] is True


@pytest.mark.django_db
def test_edit_global_default_post_preserves_is_default(client, admin):
    env = SandboxEnvironment.objects.create(
        scope=Visibility.GLOBAL, name="Default", base_image="python:3.14", is_default=True
    )
    client.force_login(admin)
    resp = client.post(
        reverse("sandbox_envs:edit", args=[env.id]),
        data={
            "name": "Default",
            "description": "edited",
            "scope": Visibility.GLOBAL,
            "base_image": "python:3.14",
            "memory_value": "",
            "memory_unit": "MiB",
            "network_choice": "off",
            "env_vars_json": "[]",
        },
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 204
    env.refresh_from_db()
    assert env.is_default is True
    assert env.description == "edited"


@pytest.mark.django_db
def test_edit_post_cannot_promote_via_is_default_field(client, admin):
    """Promotion is owned by ``EnvSetDefaultView``; submitting ``is_default=true``
    in an edit POST must be ignored."""
    SandboxEnvironment.objects.create(
        scope=Visibility.GLOBAL, name="Current", base_image="python:3.14", is_default=True
    )
    candidate = SandboxEnvironment.objects.create(
        scope=Visibility.GLOBAL, name="Candidate", base_image="python:3.14", is_default=False
    )
    client.force_login(admin)
    resp = client.post(
        reverse("sandbox_envs:edit", args=[candidate.id]),
        data={
            "name": "Candidate",
            "description": "",
            "scope": Visibility.GLOBAL,
            "base_image": "python:3.14",
            "memory_value": "",
            "memory_unit": "MiB",
            "network_choice": "off",
            "env_vars_json": "[]",
            "is_default": "true",
        },
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 204
    candidate.refresh_from_db()
    assert candidate.is_default is False


@pytest.mark.django_db
def test_edit_non_default_user_env_sets_is_default_form_false(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine")
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    assert resp.context["is_default_form"] is False


@pytest.mark.django_db
def test_create_context_sets_is_default_form_false(client, user):
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:create"), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    assert resp.context["is_default_form"] is False


@pytest.mark.django_db
def test_invalid_create_post_preserves_submitted_env_vars(client, user):
    client.force_login(user)
    submitted_json = '[{"name": "API_KEY", "value": "sk-typed", "is_secret": false}]'
    resp = client.post(
        reverse("sandbox_envs:create"),
        data={
            "name": "",
            "base_image": "alpine",
            "scope": Visibility.USER,
            "network_choice": "off",
            "memory_value": "",
            "memory_unit": "MiB",
            "env_vars_json": submitted_json,
        },
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 200
    assert resp.context["form"]["env_vars_json"].value() == submitted_json


@pytest.mark.django_db
def test_create_get_non_htmx_redirects_with_open_param(client, user):
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:create"))
    assert resp.status_code == 302
    assert resp["Location"] == reverse("sandbox_envs:list") + "?open=create"


@pytest.mark.django_db
def test_edit_get_non_htmx_redirects_with_open_param(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine")
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]))
    assert resp.status_code == 302
    assert resp["Location"] == reverse("sandbox_envs:list") + f"?open=edit:{env.id}"


@pytest.mark.django_db
def test_delete_get_non_htmx_redirects_with_open_param(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine")
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:delete", args=[env.id]))
    assert resp.status_code == 302
    assert resp["Location"] == reverse("sandbox_envs:list") + f"?open=delete:{env.id}"


@pytest.mark.django_db
def test_delete_htmx_get_returns_delete_body_fragment(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine")
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:delete", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    rendered = [t.name for t in resp.templates]
    assert "sandbox_envs/_delete_body.html" in rendered
    assert "base_app.html" not in rendered


@pytest.mark.django_db
def test_delete_htmx_post_success_fires_env_deleted(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine")
    env_id = env.id
    env_name = env.name
    env_summary = env.summary
    client.force_login(user)
    resp = client.post(reverse("sandbox_envs:delete", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 204
    trigger = json.loads(resp.headers["HX-Trigger"])
    assert trigger == {
        "env-deleted": {
            "id": str(env_id),
            "name": env_name,
            "scope": Visibility.USER,
            "scope_display": "User",
            "is_default": False,
            "summary": env_summary,
        }
    }
    assert not SandboxEnvironment.objects.filter(pk=env_id).exists()


@pytest.mark.django_db
def test_edit_renders_existing_env_vars_with_escaped_quotes(client, user):
    """Regression: previously rendered with ``|safe``, so the JSON's literal ``"``
    closed the ``x-data`` attribute and Alpine got an empty rows list. The escaped
    form (``&quot;``) is what the browser decodes back to ``"`` *inside* the
    attribute value, leaving Alpine to parse the JSON correctly."""
    env = SandboxEnvironment.objects.create(
        scope=Visibility.USER,
        user=user,
        name="dev",
        base_image="alpine",
        env_vars=[{"name": "API_KEY", "value": "plain-value", "is_secret": False}],
    )
    client.force_login(user)
    resp = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    body = resp.content.decode()
    # The unescaped JSON ending the attribute early is the bug we're guarding
    # against — any ``[{"name"`` substring would have closed ``x-data="…"``.
    assert '[{"name"' not in body
    assert "&quot;name&quot;" in body
    assert "&quot;API_KEY&quot;" in body


@pytest.mark.django_db
def test_invalid_edit_post_preserves_submitted_env_vars(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine")
    client.force_login(user)
    submitted_json = '[{"name": "ABC", "value": "v", "is_secret": false}]'
    resp = client.post(
        reverse("sandbox_envs:edit", args=[env.id]),
        data={
            "name": "",
            "base_image": "alpine",
            "scope": Visibility.USER,
            "network_choice": "off",
            "memory_value": "",
            "memory_unit": "MiB",
            "env_vars_json": submitted_json,
        },
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 200
    assert resp.context["form"]["env_vars_json"].value() == submitted_json


@pytest.mark.django_db
def test_edit_form_get_does_not_leak_egress_secret(client):
    from accounts.models import User

    user = User.objects.create_user(username="leak", email="leak@e.com", password="x")  # noqa: S106
    client.force_login(user)
    env = SandboxEnvironment.objects.create(
        scope=Visibility.USER,
        user=user,
        name="dev",
        base_image="alpine:latest",
        egress_policy={
            "default": "deny",
            "intercept": "all",
            "rules": [{"host": "api.openai.com", "methods": ["*"], "inject": "s1"}],
        },
        egress_secrets={"s1": {"header": "Authorization", "value": "sk-TOPSECRET"}},
    )
    url = reverse("sandbox_envs:edit", args=[env.id])
    resp = client.get(url, HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "sk-TOPSECRET" not in body  # plaintext value never rendered
    assert "api.openai.com" in body  # the host itself is fine to show


# ---------------------------------------------------------------------------
# _env_picker.html rendering variants
# ---------------------------------------------------------------------------


def _render_picker(**ctx) -> str:
    from django.template.loader import render_to_string

    return render_to_string("sandbox_envs/_env_picker.html", {"envs": [], "selected_id": "", **ctx})


@pytest.mark.django_db
def test_picker_defaults_to_the_pill_and_popover():
    """The Run form shares this partial as a labeled field; its pill must not change."""
    html = _render_picker()

    assert "env-pill" in html
    assert "picker-popover" in html
    assert "sheet-disclosure" not in html


@pytest.mark.django_db
def test_sheet_variant_expands_in_place_instead_of_floating():
    """Inside the composer's options sheet a popover has nowhere to go — the sheet sits
    flush with the viewport bottom — so the sheet variant uses the same disclosure +
    contained-scroll list the Tools group does."""
    html = _render_picker(variant="sheet")

    assert "sheet-disclosure" in html
    assert "sheet-panel__scroll" in html
    assert "picker-popover__search" in html  # the search input's styling is still shared
    assert not POPOVER_CONTAINER.search(html)  # ...but nothing floats


@pytest.mark.django_db
def test_field_variant_is_a_select_that_floats_its_list():
    """The Workspace card labels the env like a form field; its list floats like the pill's."""
    html = _render_picker(variant="field")

    assert "env-field" in html
    assert POPOVER_CONTAINER.search(html)
    assert "env-pill" not in html
    assert "sheet-disclosure" not in html


@pytest.mark.django_db
def test_field_variant_names_auto_from_the_callers_expression():
    """While Auto is picked the caller can say what it resolves to; an empty answer reads "Auto"."""
    html = _render_picker(variant="field", auto_label_expr="autoEnvLabel")

    assert "_isAutoSelected() ? (autoEnvLabel) || 'Auto' : pillLabel.name" in html


@pytest.mark.django_db
@pytest.mark.parametrize("selected_env", [None, SimpleNamespace(name="ci-heavy", scope="user")])
def test_locked_sheet_variant_states_the_env_rather_than_offering_it(selected_env):
    """The lock reason rides an `sr-only` line rather than `title`, which the env name would
    otherwise overwrite — `aria-disabled` on a div and the greyed styling are weak on their own."""
    html = _render_picker(variant="sheet", disabled=True, selected_env=selected_env)

    assert "sheet-disclosure--locked" in html
    assert 'aria-disabled="true"' in html
    assert "sheet-panel" not in html
    assert "Locked for this conversation" in html
    if selected_env is not None:
        assert "ci-heavy" in html


SITE_OFF_NOTE = "The site's Browser setting is off, so this has no effect yet."


@pytest.mark.django_db
def test_the_browser_radio_notes_when_the_site_switch_is_off(client, user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="x")
    client.force_login(user)

    content = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true").content.decode()

    assert 'name="browser_choice"' in content
    assert SITE_OFF_NOTE in content
    assert 'name="browser_choice" value="on" x-model="browser" class="sr-only" disabled' not in content


@pytest.mark.django_db
def test_the_browser_radio_has_no_note_when_the_site_switch_is_on(client, user, monkeypatch):
    monkeypatch.setenv("DAIV_SANDBOX_BROWSER_ENABLED", "true")
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="x")
    client.force_login(user)

    content = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true").content.decode()

    assert 'name="browser_choice"' in content
    assert SITE_OFF_NOTE not in content


SERVICE_CPUS_NOTE = "The sandbox service's own CPU limit applies (DAIV_SANDBOX_DEFAULT_CPUS)."


@pytest.mark.django_db
def test_the_global_default_offers_the_service_cpu_default(client, admin):
    env = SandboxEnvironment.objects.create(
        scope=Visibility.GLOBAL, name="Default", base_image="x", is_default=True, cpus=2
    )
    client.force_login(admin)

    content = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true").content.decode()

    assert "Service default" in content
    assert SERVICE_CPUS_NOTE in content


@pytest.mark.django_db
@pytest.mark.parametrize(("default_cpus", "noted"), [(None, True), (1.5, False)])
def test_use_default_notes_the_service_cpu_limit_only_when_the_global_default_sets_none(
    client, user, default_cpus, noted
):
    SandboxEnvironment.objects.create(
        scope=Visibility.GLOBAL, name="Default", base_image="x", is_default=True, cpus=default_cpus
    )
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="x")
    client.force_login(user)

    content = client.get(reverse("sandbox_envs:edit", args=[env.id]), HTTP_HX_REQUEST="true").content.decode()

    assert (SERVICE_CPUS_NOTE in content) is noted


@pytest.mark.django_db
@pytest.mark.parametrize("url_name", ["sandbox_envs:create", "sandbox_envs:edit", "sandbox_envs:delete"])
def test_drawer_views_vary_on_the_htmx_header(client, user, url_name):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="x")
    client.force_login(user)
    args = [] if url_name == "sandbox_envs:create" else [env.id]

    assert has_vary_header(client.get(reverse(url_name, args=args)), "HX-Request")
