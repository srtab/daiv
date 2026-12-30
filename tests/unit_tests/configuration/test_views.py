import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from django.contrib.messages import get_messages
from django.contrib.staticfiles import finders
from django.db import transaction
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.test import Client
from django.urls import reverse

import pytest
from bs4 import BeautifulSoup
from configuration.forms import WEB_FETCH_AUTH_HEADERS_FORMSET_PREFIX as PREFIX
from configuration.views import SiteConfigurationGroupView
from skills.models import Skill, SkillScope

from accounts.models import Role, User
from codebase.base import GitPlatform
from core.models import Provider, ProviderType, SiteConfiguration, WebFetchAuthHeader
from core.sandbox.capabilities import BELOW_FLOOR_MESSAGE, NO_BROWSER_MESSAGE, SandboxStatus
from core.site_settings import _docker_secret_cache, site_settings
from schedules.models import Frequency, ScheduledJob
from tests.unit_tests.chat.chat_pages import create_session
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.translation_stub import catalog

DAIV_DIR = Path(__file__).resolve().parents[3] / "daiv"
TEMPLATES_DIR = DAIV_DIR / "configuration" / "templates"
TEMPLATE_REFERENCE = re.compile(r"""\{%\s*(?:include|extends)\s+["']([^"']+)["']""")
STATIC_REFERENCE = re.compile(r"""\{%\s*static\s+["']([^"']+)["']""")


def _enable_seed_provider(slug: str, api_key: str = "sk-test") -> Provider:
    provider = Provider.objects.get(slug=slug)
    provider.api_key = api_key
    provider.is_enabled = True
    provider.save()
    return provider


def _page(response) -> BeautifulSoup:
    return BeautifulSoup(response.content, "html.parser")


def _text(tag) -> str:
    return " ".join(tag.get_text(" ", strip=True).split())


@dataclass(frozen=True)
class MovedGroup:
    """A group edited outside Configuration, with a setting of it, the value it starts from and another to give it."""

    key: str
    url: str
    field: str
    stored: Any
    other: Any

    @property
    def old_url(self) -> str:
        return reverse("site_configuration", kwargs={"group_key": self.key})

    def store(self) -> None:
        SiteConfiguration.objects.update_or_create(pk=1, defaults={self.field: self.stored})

    def value(self) -> Any:
        return getattr(SiteConfiguration.objects.get(pk=1), self.field)


MOVED_GROUPS = [
    MovedGroup("memory", reverse("memory:settings"), "memory_max_lines", 150, 300),
    MovedGroup("sandbox", reverse("sandbox_envs:settings"), "sandbox_timeout", 150.0, 300.0),
    MovedGroup(
        "authentication",
        reverse("user_sign_in_settings"),
        "auth_gitlab_url",
        "https://gitlab.example.com",
        "https://git.example.org",
    ),
]


@pytest.fixture
def admin_user(db):
    return User.objects.create_user(
        username="admin",
        email="admin@test.com",
        password="testpass123",  # noqa: S106
        role=Role.ADMIN,
    )


@pytest.fixture
def member_user(db):
    return User.objects.create_user(
        username="member",
        email="member@test.com",
        password="testpass123",  # noqa: S106
        role=Role.MEMBER,
    )


@pytest.fixture
def url():
    # Default landing URL for the agent group (used by tests that don't care which group).
    return reverse("site_configuration", kwargs={"group_key": "agent"})


@pytest.fixture
def group_url():
    """The address of the page that edits a group, in Configuration or not."""
    return SiteConfigurationGroupView.url_for


@pytest.fixture
def save_concurrently(monkeypatch):
    """Store the given values as another admin's save would, while the request under test is being validated."""
    from configuration.forms import SiteConfigurationForm

    is_valid = SiteConfigurationForm.is_valid

    def _arrange(**values):
        def is_valid_after_a_concurrent_save(form):
            SiteConfiguration.objects.update(**values)
            return is_valid(form)

        monkeypatch.setattr(SiteConfigurationForm, "is_valid", is_valid_after_a_concurrent_save)

    return _arrange


@pytest.fixture
def index_url():
    return reverse("site_configuration_index")


def _providers_mgmt(seed_count: int = 4) -> dict[str, str]:
    """Management form for the providers formset. Submitting unchanged rows requires sending all initial forms."""
    fields: dict[str, str] = {
        "providers-TOTAL_FORMS": str(seed_count),
        "providers-INITIAL_FORMS": str(seed_count),
        "providers-MIN_NUM_FORMS": "0",
        "providers-MAX_NUM_FORMS": "1000",
    }
    for idx, p in enumerate(Provider.objects.order_by("sort_order", "slug")):
        fields[f"providers-{idx}-id"] = str(p.pk)
        fields[f"providers-{idx}-slug"] = p.slug
        fields[f"providers-{idx}-display_name"] = p.display_name
        fields[f"providers-{idx}-provider_type"] = p.provider_type
        fields[f"providers-{idx}-base_url"] = p.base_url
        fields[f"providers-{idx}-extra_headers"] = "{}"
        if p.is_enabled:
            fields[f"providers-{idx}-is_enabled"] = "on"
        fields[f"providers-{idx}-sort_order"] = str(p.sort_order)
    return fields


class TestGetAccess:
    def test_admin_can_access(self, client, admin_user, url):
        client.force_login(admin_user)
        response = client.get(url)
        assert response.status_code == 200

    def test_member_cannot_access(self, client, member_user, url):
        client.force_login(member_user)
        response = client.get(url)
        assert response.status_code == 403

    def test_anonymous_redirected(self, client, url):
        response = client.get(url)
        assert response.status_code == 302


class TestGetContent:
    def test_renders_form(self, client, admin_user, url):
        client.force_login(admin_user)
        response = client.get(url)
        assert b"Configuration" in response.content
        assert b"Agent" in response.content
        assert b"Save changes" in response.content

    def test_renders_agent_placeholders(self, client, admin_user, url):
        client.force_login(admin_user)
        response = client.get(url)
        content = response.content.decode()
        assert 'placeholder="500"' in content  # agent_recursion_limit default

    def test_renders_jobs_placeholder(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.get(group_url("jobs"))
        content = response.content.decode()
        assert 'placeholder="20/hour"' in content

    def test_renders_internal_networks_group(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.get(group_url("internal_networks"))
        assert response.status_code == 200
        assert 'name="allowed_internal_networks"' in response.content.decode()


class TestSectionPicker:
    """The section list as a sheet, at the widths where the sidebar is hidden."""

    def test_trigger_names_where_you_are(self, client, admin_user, group_url):
        # The sidebar marks the current section with a highlight, which says nothing until
        # you have scrolled to it. The trigger is the only thing on the first screen that
        # states it, so it carries the category as well as the title — and both strings also
        # render in the sidebar and the card header, so this has to read the trigger itself.
        client.force_login(admin_user)
        content = client.get(group_url("web_search")).content.decode()
        trigger = content.partition('aria-haspopup="dialog"')[2].partition("</button>")[0]
        assert "Agent tools" in trigger
        assert "Web Search" in trigger

    def test_offers_every_section(self, client, admin_user, url):
        # Both lists render every group: a sheet holding a subset would strand the missing
        # sections at widths where the sidebar is hidden. A moved group links to its own page.
        client.force_login(admin_user)
        page = BeautifulSoup(client.get(url).content, "html.parser")
        moved = {group.key: group.url for group in MOVED_GROUPS}
        targets = [
            moved.get(group.key) or reverse("site_configuration", kwargs={"group_key": group.key})
            for group in SiteConfiguration.get_field_groups()
        ]
        for section_list in ("aside[aria-label='Configuration sections']", ".popover\\:hidden .picker-popover"):
            assert [link["href"] for link in page.select(f"{section_list} a")] == targets, section_list

    def test_the_two_lists_switch_on_the_surface_breakpoint(self, client, admin_user, url):
        # Not `lg`: that is 64rem, and it crosses `--breakpoint-popover`'s fixed 1100px once
        # the root font-size passes 17.19px, opening a band where the trigger is showing but
        # `.picker-popover` is still an anchored, headless, unbounded popover.
        client.force_login(admin_user)
        content = client.get(url).content.decode()
        assert 'class="popover:hidden"' in content
        assert 'class="hidden popover:flex flex-col"' in content

    def test_loads_the_component_that_opens_it(self, client, admin_user, url):
        # Without the script the trigger still renders and still looks pressable, so a
        # dropped `<script>` is invisible until someone taps it.
        client.force_login(admin_user)
        assert "configuration/js/config-section-picker.js" in client.get(url).content.decode()


class TestBooleanCheckboxField:
    def test_checked_returns_true(self):
        from configuration.forms import _BooleanCheckboxField

        field = _BooleanCheckboxField()
        assert field.clean("on") is True

    def test_unchecked_returns_false(self):
        from configuration.forms import _BooleanCheckboxField

        field = _BooleanCheckboxField()
        assert field.clean("") is False

    def test_missing_returns_false(self):
        from configuration.forms import _BooleanCheckboxField

        field = _BooleanCheckboxField()
        assert field.clean(None) is False


class TestPostSave:
    def test_save_plain_settings(self, client, admin_user, group_url):
        _enable_seed_provider("anthropic")

        client.force_login(admin_user)
        response = client.post(
            group_url("agent"), {"agent_model_name": "anthropic:claude-sonnet-4-6", "agent_recursion_limit": 100}
        )
        assert response.status_code == 302

        config = SiteConfiguration.objects.get_instance()
        assert config.agent_model_name == "anthropic:claude-sonnet-4-6"
        assert config.agent_recursion_limit == 100

    def test_save_boolean_checked(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.post(group_url("web_search"), {"web_search_enabled": "on"})
        assert response.status_code == 302

        config = SiteConfiguration.objects.get_instance()
        assert config.web_search_enabled is True

    def test_save_boolean_unchecked(self, client, admin_user, group_url):
        """Unchecked checkbox should save False, not None."""
        config = SiteConfiguration.objects.get_instance()
        config.web_search_enabled = True
        config.save()

        client.force_login(admin_user)
        # POST without web_search_enabled = checkbox unchecked
        response = client.post(group_url("web_search"), {})
        assert response.status_code == 302

        config.refresh_from_db()
        assert config.web_search_enabled is False

    def test_save_internal_networks(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.post(group_url("internal_networks"), {"allowed_internal_networks": "10.20.0.0/16"})
        assert response.status_code == 302

        assert SiteConfiguration.objects.get_instance().allowed_internal_networks == "10.20.0.0/16"

    def test_member_cannot_post(self, client, member_user, group_url):
        client.force_login(member_user)
        response = client.post(group_url("agent"), {"agent_model_name": "anthropic:claude-sonnet-4-6"})
        assert response.status_code == 403

    def test_error_banner_renders_when_slug_invalid(self, client, admin_user, group_url):
        """Regression: row with invalid slug drops slug from cleaned_data; banner must
        still render without VariableDoesNotExist. Also assert no partial commit."""
        client.force_login(admin_user)
        seed_count = Provider.objects.count()
        mgmt = _providers_mgmt()
        new_idx = int(mgmt["providers-TOTAL_FORMS"])
        mgmt["providers-TOTAL_FORMS"] = str(new_idx + 1)
        # Submit a slug that fails clean_slug (starts with digit, not a letter).
        bad_row = {
            f"providers-{new_idx}-id": "",
            f"providers-{new_idx}-slug": "9bad",
            f"providers-{new_idx}-display_name": "Bad",
            f"providers-{new_idx}-provider_type": "openrouter",
            f"providers-{new_idx}-base_url": "",
            f"providers-{new_idx}-api_key": "sk-x",
            f"providers-{new_idx}-extra_headers": "{}",
            f"providers-{new_idx}-sort_order": "0",
        }
        response = client.post(group_url("providers"), {**mgmt, **bad_row})
        assert response.status_code == 200
        content = response.content.decode()
        assert "Providers could not be saved" in content
        assert "Slug must start with a lowercase letter" in content
        assert Provider.objects.count() == seed_count

    def test_renders_sort_order_hidden_input(self, client, admin_user, group_url):
        """Row template must emit sort_order as a hidden input so the browser submits it.

        Regression: without this, every row fails validation with "sort_order: This field
        is required." because the field isn't rendered visibly anywhere.
        """
        client.force_login(admin_user)
        response = client.get(group_url("providers"))
        content = response.content.decode()
        for idx in range(Provider.objects.count()):
            assert f'type="hidden" name="providers-{idx}-sort_order"' in content, (
                f"row {idx} missing sort_order hidden input"
            )

    def test_openai_request_settings_show_on_openai_rows_only(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.get(group_url("providers"))
        rows = {form.instance.slug: form for form in response.context["providers_formset"].forms}
        content = response.content.decode()
        for name in ("send_reasoning_effort", "max_output_tokens", "response_timeout_seconds", "max_concurrent_calls"):
            assert f'name="{rows["openai"][name].html_name}"' in content
            assert f'name="{rows["anthropic"][name].html_name}"' not in content

    @pytest.mark.parametrize("field", ["max_output_tokens", "max_concurrent_calls"])
    @pytest.mark.parametrize(("value", "advanced_open"), [("0", "true"), ("64000", "false")])
    def test_advanced_opens_on_an_error_inside_it(self, client, admin_user, group_url, field, value, advanced_open):
        client.force_login(admin_user)
        mgmt = _providers_mgmt()
        idx = next(key.split("-")[1] for key, slug in mgmt.items() if key.endswith("-slug") and slug == "openai")
        # The bad base URL keeps the row in error either way, so only the Advanced field decides.
        mgmt |= {f"providers-{idx}-base_url": "not a url", f"providers-{idx}-{field}": value}

        response = client.post(group_url("providers"), mgmt)

        soup = BeautifulSoup(response.content, "html.parser")
        row = soup.find(attrs={"name": f"providers-{idx}-{field}"}).find_parent(attrs={"data-row": True})
        assert f"open: true, advancedOpen: {advanced_open}" in row["x-data"]

    def test_renders_when_an_api_key_cannot_be_decrypted(self, client, admin_user, group_url):
        provider = _enable_seed_provider("anthropic")
        Provider.objects.filter(pk=provider.pk).update(_api_key_encrypted="not-a-fernet-token")
        client.force_login(admin_user)

        response = client.get(group_url("providers"))

        assert response.status_code == 200

    def test_clear_api_key_via_button(self, client, admin_user, group_url):
        """clear_api_key=on forces api_key=None and is_enabled=False even when the
        POST also re-sends is_enabled=on for that row — disable wins."""
        provider = _enable_seed_provider("anthropic", api_key="sk-existing")
        client.force_login(admin_user)
        mgmt = _providers_mgmt()
        anthropic_idx = next(
            idx for idx, p in enumerate(Provider.objects.order_by("sort_order", "slug")) if p.pk == provider.pk
        )
        # is_enabled=on is already in mgmt (anthropic was enabled); add clear_api_key=on too.
        assert mgmt[f"providers-{anthropic_idx}-is_enabled"] == "on"
        response = client.post(group_url("providers"), {**mgmt, f"providers-{anthropic_idx}-clear_api_key": "on"})
        assert response.status_code == 302

        provider.refresh_from_db()
        assert provider.api_key is None
        assert provider.is_enabled is False

    def test_add_new_row_preserves_existing_enabled_rows(self, client, admin_user, group_url):
        """Regression: adding a new provider row must not reset api_key/is_enabled on existing rows."""
        openai = _enable_seed_provider("openai", api_key="sk-openai-key")
        anthropic = _enable_seed_provider("anthropic", api_key="sk-anthropic-key")

        client.force_login(admin_user)
        mgmt = _providers_mgmt()
        new_idx = int(mgmt["providers-TOTAL_FORMS"])
        mgmt["providers-TOTAL_FORMS"] = str(new_idx + 1)
        new_row = {
            f"providers-{new_idx}-id": "",
            f"providers-{new_idx}-slug": "my-custom",
            f"providers-{new_idx}-display_name": "My Custom",
            f"providers-{new_idx}-provider_type": "openrouter",
            f"providers-{new_idx}-base_url": "https://example.com/v1",
            f"providers-{new_idx}-api_key": "sk-new-key",
            f"providers-{new_idx}-extra_headers": "{}",
            f"providers-{new_idx}-is_enabled": "on",
            f"providers-{new_idx}-sort_order": "100",
        }
        response = client.post(group_url("providers"), {**mgmt, **new_row})
        assert response.status_code == 302

        openai.refresh_from_db()
        anthropic.refresh_from_db()
        assert openai.api_key == "sk-openai-key"
        assert openai.is_enabled is True
        assert anthropic.api_key == "sk-anthropic-key"
        assert anthropic.is_enabled is True

    def test_clear_api_key_on_locked_row(self, client, admin_user, group_url):
        """Locked seed rows can have their api_key cleared — is_locked only guards slug/type/delete."""
        provider = _enable_seed_provider("openai", api_key="sk-openai-key")
        assert provider.is_locked is True

        client.force_login(admin_user)
        mgmt = _providers_mgmt()
        idx = next(i for i, p in enumerate(Provider.objects.order_by("sort_order", "slug")) if p.pk == provider.pk)
        response = client.post(group_url("providers"), {**mgmt, f"providers-{idx}-clear_api_key": "on"})
        assert response.status_code == 302

        provider.refresh_from_db()
        assert provider.api_key is None
        assert provider.is_enabled is False
        assert provider.is_locked is True

    def test_add_new_provider_row(self, client, admin_user, group_url):
        """A JS-added row (index past the seed count, no id) creates a new Provider."""
        client.force_login(admin_user)
        mgmt = _providers_mgmt()
        new_idx = int(mgmt["providers-TOTAL_FORMS"])
        mgmt["providers-TOTAL_FORMS"] = str(new_idx + 1)
        new_row = {
            f"providers-{new_idx}-id": "",
            f"providers-{new_idx}-slug": "custom-router",
            f"providers-{new_idx}-display_name": "Custom Router",
            f"providers-{new_idx}-provider_type": "openrouter",
            f"providers-{new_idx}-base_url": "https://example.test/v1",
            f"providers-{new_idx}-api_key": "sk-custom",
            f"providers-{new_idx}-extra_headers": "{}",
            f"providers-{new_idx}-is_enabled": "on",
            f"providers-{new_idx}-sort_order": "100",
        }
        response = client.post(group_url("providers"), {**mgmt, **new_row})
        assert response.status_code == 302

        created = Provider.objects.get(slug="custom-router")
        assert created.provider_type == "openrouter"
        assert created.is_locked is False
        assert created.is_enabled is True
        assert created.api_key == "sk-custom"

    def test_save_warns_when_openai_base_url_missing_version_segment(self, client, admin_user, group_url):
        """An OpenAI-typed row with a bare-host base_url saves successfully but the
        admin gets a non-blocking warning that the SDK won't add ``/v1`` for them."""
        client.force_login(admin_user)
        mgmt = _providers_mgmt()
        new_idx = int(mgmt["providers-TOTAL_FORMS"])
        mgmt["providers-TOTAL_FORMS"] = str(new_idx + 1)
        new_row = {
            f"providers-{new_idx}-id": "",
            f"providers-{new_idx}-slug": "qwen-test",
            f"providers-{new_idx}-display_name": "Qwen Test",
            f"providers-{new_idx}-provider_type": "openai",
            f"providers-{new_idx}-base_url": "https://qwen.example.com",
            f"providers-{new_idx}-api_key": "sk-x",
            f"providers-{new_idx}-extra_headers": "{}",
            f"providers-{new_idx}-is_enabled": "on",
            f"providers-{new_idx}-sort_order": "100",
        }
        response = client.post(group_url("providers"), {**mgmt, **new_row}, follow=True)
        assert response.status_code == 200
        rendered = response.content.decode()
        assert "missing a version segment" in rendered
        assert Provider.objects.filter(slug="qwen-test").exists()

    def test_collect_provider_warnings_skips_deleted_and_empty_rows(self, db):
        """Rows marked for delete or with empty cleaned_data must not produce warnings."""
        from configuration.forms import PROVIDERS_FORMSET_PREFIX, build_provider_formset
        from configuration.views import SiteConfigurationGroupView

        existing = Provider.objects.create(
            slug="will-delete",
            display_name="Doomed",
            provider_type=ProviderType.OPENAI,
            api_key="sk-x",
            base_url="https://api.example.com",  # would warn if not for DELETE
        )
        data = {
            f"{PROVIDERS_FORMSET_PREFIX}-TOTAL_FORMS": "2",
            f"{PROVIDERS_FORMSET_PREFIX}-INITIAL_FORMS": "1",
            f"{PROVIDERS_FORMSET_PREFIX}-MIN_NUM_FORMS": "0",
            f"{PROVIDERS_FORMSET_PREFIX}-MAX_NUM_FORMS": "1000",
            f"{PROVIDERS_FORMSET_PREFIX}-0-id": str(existing.pk),
            f"{PROVIDERS_FORMSET_PREFIX}-0-slug": existing.slug,
            f"{PROVIDERS_FORMSET_PREFIX}-0-display_name": existing.display_name,
            f"{PROVIDERS_FORMSET_PREFIX}-0-provider_type": existing.provider_type,
            f"{PROVIDERS_FORMSET_PREFIX}-0-base_url": existing.base_url,
            f"{PROVIDERS_FORMSET_PREFIX}-0-extra_headers": "{}",
            f"{PROVIDERS_FORMSET_PREFIX}-0-is_enabled": "on",
            f"{PROVIDERS_FORMSET_PREFIX}-0-sort_order": "0",
            f"{PROVIDERS_FORMSET_PREFIX}-0-DELETE": "on",
            # Phantom empty row (DOM-removed): every field blank.
            f"{PROVIDERS_FORMSET_PREFIX}-1-slug": "",
            f"{PROVIDERS_FORMSET_PREFIX}-1-display_name": "",
            f"{PROVIDERS_FORMSET_PREFIX}-1-provider_type": "",
            f"{PROVIDERS_FORMSET_PREFIX}-1-base_url": "",
            f"{PROVIDERS_FORMSET_PREFIX}-1-extra_headers": "",
            f"{PROVIDERS_FORMSET_PREFIX}-1-is_enabled": "",
            f"{PROVIDERS_FORMSET_PREFIX}-1-sort_order": "0",
        }
        formset = build_provider_formset()(
            data, queryset=Provider.objects.filter(pk=existing.pk), prefix=PROVIDERS_FORMSET_PREFIX
        )
        assert formset.is_valid(), [f.errors for f in formset.forms]
        assert SiteConfigurationGroupView._collect_provider_warnings(formset) == []


class TestModelApiKeyValidation:
    def test_model_without_enabled_provider_rejected(self, db):
        """Default seed rows are disabled when no env var is set; selecting one should fail."""
        from configuration.forms import SiteConfigurationForm

        # Ensure the anthropic seed row is disabled.
        p = Provider.objects.get(slug="anthropic")
        p.api_key = None
        p.is_enabled = True
        p.save()

        config = SiteConfiguration.objects.get_instance()
        form = SiteConfigurationForm(data={"agent_model_name": "anthropic:claude-sonnet-4-6"}, instance=config)
        assert not form.is_valid()
        assert "agent_model_name" in form.errors
        assert "API key" in str(form.errors["agent_model_name"][0])

    def test_disabled_provider_rejected(self, db):
        from configuration.forms import SiteConfigurationForm

        p = Provider.objects.get(slug="anthropic")
        p.api_key = "sk-x"
        p.is_enabled = False
        p.save()

        config = SiteConfiguration.objects.get_instance()
        form = SiteConfigurationForm(data={"agent_model_name": "anthropic:claude-sonnet-4-6"}, instance=config)
        assert not form.is_valid()
        assert "agent_model_name" in form.errors
        assert "disabled" in str(form.errors["agent_model_name"][0])

    def test_enabled_provider_with_key_accepted(self, db):
        from configuration.forms import SiteConfigurationForm

        _enable_seed_provider("anthropic")

        config = SiteConfiguration.objects.get_instance()
        form = SiteConfigurationForm(data={"agent_model_name": "anthropic:claude-sonnet-4-6"}, instance=config)
        assert form.is_valid(), f"Form errors: {form.errors}"

    def test_empty_model_name_skips_validation(self, db):
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        form = SiteConfigurationForm(data={}, instance=config)
        assert form.is_valid(), f"Form errors: {form.errors}"

    def test_multiple_unconfigured_models_each_get_errors(self, db):
        from configuration.forms import SiteConfigurationForm

        p = Provider.objects.get(slug="anthropic")
        p.api_key = None
        p.is_enabled = True
        p.save()

        config = SiteConfiguration.objects.get_instance()
        form = SiteConfigurationForm(
            data={
                "agent_model_name": "anthropic:claude-sonnet-4-6",
                "agent_fallback_model_name": "anthropic:claude-haiku-4-5",
            },
            instance=config,
        )
        assert not form.is_valid()
        assert "agent_model_name" in form.errors
        assert "agent_fallback_model_name" in form.errors

    def test_unknown_provider_prefix_rejected(self, db):
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        form = SiteConfigurationForm(data={"agent_model_name": "no-such-provider:some-model"}, instance=config)
        assert not form.is_valid()
        assert "agent_model_name" in form.errors


class TestWebSearchApiKeyValidation:
    def test_tavily_without_api_key_rejected(self, db):
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        form = SiteConfigurationForm(data={"web_search_engine": "tavily"}, instance=config)
        assert not form.is_valid()
        assert "web_search_engine" in form.errors

    def test_tavily_with_api_key_accepted(self, db):
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        config.web_search_api_key = "tvly-test"
        config.save()

        form = SiteConfigurationForm(data={"web_search_engine": "tavily"}, instance=config)
        assert form.is_valid(), f"Form errors: {form.errors}"

    def test_duckduckgo_without_api_key_accepted(self, db):
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        form = SiteConfigurationForm(data={"web_search_engine": "duckduckgo"}, instance=config)
        assert form.is_valid(), f"Form errors: {form.errors}"


class TestClearSecretViaHttp:
    """clear_secret POST key convention exercised through HTTP client."""

    def test_clear_secret_via_post(self, client, admin_user, group_url, db, monkeypatch):
        monkeypatch.delenv("DAIV_WEB_SEARCH_API_KEY", raising=False)

        config = SiteConfiguration.objects.get_instance()
        config.web_search_api_key = "sk-existing-key"
        config.save()

        client.force_login(admin_user)
        response = client.post(group_url("web_search"), {"clear_web_search_api_key": "1"})
        assert response.status_code == 302

        config.refresh_from_db()
        assert config.web_search_api_key is None
        assert config._web_search_api_key_encrypted is None


class TestEnvLockedSecretSave:
    """Env-locked secrets are not overwritten by form submission."""

    def test_env_locked_secret_not_overwritten(self, db):
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        config.web_search_api_key = "sk-original"
        config.save()

        form = SiteConfigurationForm(
            data={"web_search_api_key": "sk-new-value"}, instance=config, env_locked_fields={"web_search_api_key"}
        )
        assert form.is_valid(), f"Form errors: {form.errors}"
        form.save()

        config.refresh_from_db()
        assert config.web_search_api_key == "sk-original"


class TestAuthCredentialValidation:
    def _make_form(self, data, *, instance=None, cleared_secrets=None, env_locked_fields=None):
        from configuration.forms import SiteConfigurationForm

        from codebase.base import GitPlatform
        from core.models import SiteConfiguration

        config = instance or SiteConfiguration.objects.get_instance()
        with patch("codebase.conf.settings") as mock_codebase:
            mock_codebase.CLIENT = GitPlatform.GITHUB
            return SiteConfigurationForm(
                data=data,
                instance=config,
                cleared_secrets=cleared_secrets or set(),
                env_locked_fields=env_locked_fields or set(),
            )

    def test_client_id_without_secret_rejected(self, db):
        form = self._make_form({"auth_client_id": "my-id"})
        assert not form.is_valid()
        assert "auth_client_secret" in form.errors

    def test_secret_without_client_id_rejected(self, db):
        form = self._make_form({"auth_client_secret": "my-secret"})
        assert not form.is_valid()
        assert "auth_client_id" in form.errors

    def test_both_present_accepted(self, db):
        form = self._make_form({"auth_client_id": "my-id", "auth_client_secret": "my-secret"})
        assert "auth_client_id" not in form.errors
        assert "auth_client_secret" not in form.errors

    def test_neither_present_accepted(self, db):
        form = self._make_form({})
        assert "auth_client_id" not in form.errors
        assert "auth_client_secret" not in form.errors

    def test_secret_in_db_with_client_id_in_form_accepted(self, db):
        from core.models import SiteConfiguration

        config = SiteConfiguration.objects.get_instance()
        config.auth_client_secret = "existing-secret"  # noqa: S105
        config.save()

        form = self._make_form({"auth_client_id": "my-id"}, instance=config)
        assert "auth_client_id" not in form.errors
        assert "auth_client_secret" not in form.errors

    def test_client_id_in_db_with_secret_in_form_accepted(self, db):
        from core.models import SiteConfiguration

        config = SiteConfiguration.objects.get_instance()
        config.auth_client_id = "existing-id"
        config.save()

        form = self._make_form({"auth_client_secret": "my-secret"}, instance=config)
        assert "auth_client_id" not in form.errors
        assert "auth_client_secret" not in form.errors

    @pytest.mark.parametrize(
        "data",
        [{"auth_client_id": "existing-id"}, {"auth_client_id": "existing-id", "auth_client_secret": "new-secret"}],
        ids=["no-typed-secret", "typed-secret"],
    )
    def test_clearing_secret_while_client_id_set_rejected(self, db, data):
        from core.models import SiteConfiguration

        config = SiteConfiguration.objects.get_instance()
        config.auth_client_id = "existing-id"
        config.auth_client_secret = "existing-secret"  # noqa: S105
        config.save()

        form = self._make_form(data, instance=config, cleared_secrets={"auth_client_secret"})
        assert not form.is_valid()
        assert "auth_client_secret" in form.errors


class TestUnsavedChanges:
    def _page(self, response) -> BeautifulSoup:
        return BeautifulSoup(response.content, "html.parser").find(attrs={"x-data": re.compile("^configPage")})

    def test_a_loaded_section_has_none(self, admin_client, group_url):
        assert self._page(admin_client.get(group_url("jobs")))["x-data"] == "configPage({ dirty: false })"

    def test_a_rejected_save_still_has_them(self, admin_client, group_url):
        response = admin_client.post(group_url("sandbox"), {"sandbox_browser_cpus": "0.1"})

        page = self._page(response)
        assert page["x-data"] == "configPage({ dirty: true })"
        assert page.select_one(".save-bar a")["href"] == group_url("sandbox")

    def test_the_section_loads_the_script_that_guards_them(self, admin_client, group_url):
        assert "configuration/js/config-page.js" in admin_client.get(group_url("jobs")).content.decode()


class TestReplaceStoredSecret:
    @pytest.fixture
    def stored_credentials(self, db):
        config = SiteConfiguration.objects.get_instance()
        config.auth_client_id = "old-id"
        config.auth_client_secret = "old-secret-value"  # noqa: S105
        config.save()
        return config

    def test_stored_secret_input_stays_editable(self, client, admin_user, group_url, stored_credentials):
        client.force_login(admin_user)
        soup = BeautifulSoup(client.get(group_url("authentication")).content, "html.parser")

        secret_input = soup.find("input", attrs={"name": "auth_client_secret"})
        assert secret_input is not None
        assert not secret_input.has_attr("disabled")
        assert stored_credentials.get_secret_hint("auth_client_secret") in soup.get_text()

    def test_enter_key_submits_save_not_clear(self, client, admin_user, group_url, stored_credentials):
        client.force_login(admin_user)
        soup = BeautifulSoup(client.get(group_url("authentication")).content, "html.parser")

        form = soup.find("input", attrs={"name": "auth_client_secret"}).find_parent("form")
        default_button = next(b for b in form.find_all("button") if b.get("type", "submit") == "submit")
        assert default_button.get_text(strip=True) == "Save changes"

    def test_replaces_client_id_and_secret_together(self, client, admin_user, group_url, stored_credentials):
        client.force_login(admin_user)
        response = client.post(
            group_url("authentication"), {"auth_client_id": "new-id", "auth_client_secret": "new-secret-value"}
        )
        assert response.status_code == 302

        stored_credentials.refresh_from_db()
        assert stored_credentials.auth_client_id == "new-id"
        assert stored_credentials.auth_client_secret == "new-secret-value"  # noqa: S105


class TestSiteConfigurationFormScoping:
    """When constructed with a ``group=`` kwarg, the form must only expose that group's fields."""

    def test_scoped_to_agent_drops_other_fields(self, db):
        from configuration.forms import SiteConfigurationForm

        from core.models import SiteConfiguration

        agent_group = next(g for g in SiteConfiguration.get_field_groups() if g.key == "agent")
        form = SiteConfigurationForm(instance=SiteConfiguration.objects.get_instance(), group=agent_group)
        # Agent fields present
        assert "agent_model_name" in form.fields
        assert "agent_recursion_limit" in form.fields
        # Non-agent fields removed
        assert "sandbox_timeout" not in form.fields
        assert "web_fetch_enabled" not in form.fields
        assert "rocketchat_enabled" not in form.fields

    def test_unscoped_keeps_all_fields(self, db):
        from configuration.forms import SiteConfigurationForm

        from core.models import SiteConfiguration

        form = SiteConfigurationForm(instance=SiteConfiguration.objects.get_instance())
        # Spot-check: at least one field from each top-level group is present
        for name in ("agent_model_name", "sandbox_timeout", "web_fetch_enabled"):
            assert name in form.fields


class TestRoutingAndAccess:
    def test_index_redirects_to_first_group(self, client, admin_user, index_url, group_url):
        client.force_login(admin_user)
        response = client.get(index_url)
        assert response.status_code == 302
        assert response.url == group_url("general")

    def test_unknown_group_key_returns_404(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.get(group_url("does-not-exist"))
        assert response.status_code == 404

    def test_member_blocked_on_subpage(self, client, member_user, group_url):
        client.force_login(member_user)
        response = client.get(group_url("agent"))
        assert response.status_code == 403

    def test_member_blocked_on_index(self, client, member_user, index_url):
        client.force_login(member_user)
        response = client.get(index_url)
        assert response.status_code == 403


class TestPerGroupContent:
    def test_agent_page_renders_agent_fields_only(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.get(group_url("agent"))
        content = response.content.decode()
        assert "Agent" in content
        # Field labels from other groups must not appear
        assert "id_sandbox_timeout" not in content
        assert "id_web_fetch_enabled" not in content
        assert "id_rocketchat_url" not in content

    def test_sandbox_page_renders_sandbox_fields_only(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.get(group_url("sandbox"))
        content = response.content.decode()
        assert "id_sandbox_timeout" in content
        assert "id_agent_model_name" not in content

    def test_rail_shows_all_groups_with_active_marked(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.get(group_url("agent"))
        content = response.content.decode()
        # Every group title appears in the rail (& is HTML-escaped to &amp; in templates)
        for title in (
            "Agent",
            "Commit &amp; PR Writer",
            "Titling",
            "Providers",
            "Web Search",
            "Web Fetch",
            "Sandbox",
            "Jobs",
            "Rocket Chat",
            "Authentication",
        ):
            assert title in content, f"Rail missing {title!r}"
        # Category headers appear
        for category in ("AI TASKS", "MODELS", "AGENT TOOLS", "RUNTIME", "INTEGRATIONS"):
            assert category in content.upper(), f"Rail missing category {category!r}"


class TestPerGroupSaveIsolation:
    def test_post_agent_does_not_clobber_sandbox(self, client, admin_user, group_url):
        # Arrange: set a non-default sandbox_timeout via the model directly
        config = SiteConfiguration.objects.get_instance()
        config.sandbox_timeout = 1234
        config.save()

        _enable_seed_provider("anthropic")
        client.force_login(admin_user)
        response = client.post(
            group_url("agent"), {"agent_model_name": "anthropic:claude-sonnet-4-6", "agent_recursion_limit": 250}
        )
        assert response.status_code == 302

        config.refresh_from_db()
        # Agent field updated
        assert config.agent_model_name == "anthropic:claude-sonnet-4-6"
        assert config.agent_recursion_limit == 250
        # Sandbox field untouched
        assert config.sandbox_timeout == 1234

    def test_post_invalid_agent_re_renders_and_persists_nothing(self, client, admin_user, group_url):
        config = SiteConfiguration.objects.get_instance()
        config.agent_recursion_limit = 500
        config.save()

        client.force_login(admin_user)
        response = client.post(
            group_url("agent"),
            {"agent_recursion_limit": "-7"},  # PositiveIntegerField rejects negatives
        )
        assert response.status_code == 200

        config.refresh_from_db()
        assert config.agent_recursion_limit == 500  # unchanged

    def test_post_providers_saves_through_formset_and_invalidates_cache(
        self, client, admin_user, group_url, django_capture_on_commit_callbacks
    ):
        from django.core.cache import cache

        from core.models import PROVIDERS_CACHE_KEY

        # Warm the cache so we can verify it gets invalidated
        Provider.get_cached_rows()
        assert cache.get(PROVIDERS_CACHE_KEY) is not None

        client.force_login(admin_user)
        mgmt = _providers_mgmt()
        # Toggle the first row's display_name to force a save
        first_pk = Provider.objects.order_by("sort_order", "slug").first().pk
        idx = next(i for i, p in enumerate(Provider.objects.order_by("sort_order", "slug")) if p.pk == first_pk)
        mgmt[f"providers-{idx}-display_name"] = "Renamed-In-Test"

        # transaction.on_commit defers invalidation to commit; execute=True fires
        # callbacks at the boundary, just like a real request commit would.
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(group_url("providers"), mgmt)
        assert response.status_code == 302

        Provider.objects.get(pk=first_pk)  # exists
        assert Provider.objects.get(pk=first_pk).display_name == "Renamed-In-Test"
        # Cache invalidated by Provider.save signal / formset save
        assert cache.get(PROVIDERS_CACHE_KEY) is None

    def test_enable_provider_then_select_model_on_agent_page(
        self, client, admin_user, group_url, django_capture_on_commit_callbacks
    ):
        """Two-step flow: enable a fresh provider on /providers/, then select its model on /agent/."""
        provider = Provider.objects.get(slug="anthropic")
        provider.is_enabled = False
        provider.api_key = None
        provider.save()

        client.force_login(admin_user)

        # Step 1: enable + key the provider via the providers page
        mgmt = _providers_mgmt()
        idx = next(i for i, p in enumerate(Provider.objects.order_by("sort_order", "slug")) if p.pk == provider.pk)
        mgmt[f"providers-{idx}-is_enabled"] = "on"
        mgmt[f"providers-{idx}-api_key"] = "sk-fresh"
        with django_capture_on_commit_callbacks(execute=True):
            r1 = client.post(group_url("providers"), mgmt)
        assert r1.status_code == 302

        # Step 2: select that provider's model on the agent page
        r2 = client.post(
            group_url("agent"), {"agent_model_name": "anthropic:claude-sonnet-4-6", "agent_recursion_limit": 200}
        )
        assert r2.status_code == 302

        config = SiteConfiguration.objects.get_instance()
        assert config.agent_model_name == "anthropic:claude-sonnet-4-6"
        assert config.agent_recursion_limit == 200

    def test_env_locked_secret_not_overwritten_via_post(self, client, admin_user, group_url, monkeypatch):
        """An env-locked encrypted field POSTed via its group page is ignored — the env value wins."""
        config = SiteConfiguration.objects.get_instance()
        config.sandbox_api_key = "sk-db-original"
        config.save()

        monkeypatch.setenv("DAIV_SANDBOX_API_KEY", "sk-from-env")
        client.force_login(admin_user)
        response = client.post(group_url("sandbox"), {"sandbox_api_key": "sk-attempted-overwrite"})
        assert response.status_code == 302

        config.refresh_from_db()
        assert config.sandbox_api_key == "sk-db-original"

    @pytest.mark.parametrize(
        ("group", "locked", "env_value", "kept", "stored"),
        [
            ("memory", "memory_max_lines", "99", "memory_max_lines", None),
            ("web_search", "web_search_enabled", "false", "web_search_enabled", True),
            ("agent", "agent_thinking_level", "off", "agent_thinking_level", "high"),
            (
                "agent",
                "agent_model_name",
                "anthropic:claude-opus-4-6",
                "agent_model_name",
                "anthropic:claude-sonnet-4-6",
            ),
            ("agent", "agent_model_name", "anthropic:claude-opus-4-6", "agent_thinking_level", ""),
        ],
    )
    def test_a_save_keeps_the_stored_value_behind_an_env_lock(
        self, admin_client, group_url, monkeypatch, group, locked, env_value, kept, stored
    ):
        _enable_seed_provider("anthropic")
        config = SiteConfiguration.objects.get_instance()
        setattr(config, kept, stored)
        config.save()

        monkeypatch.setenv(site_settings.get_env_var_name(locked), env_value)
        response = admin_client.post(group_url(group), {})
        assert response.status_code == 302

        config.refresh_from_db()
        assert getattr(config, kept) == stored

    @pytest.mark.parametrize("switch", ["on", ""], ids=["switch-on", "switch-off"])
    def test_a_refused_value_shows_its_error_whatever_the_switch(self, admin_client, group_url, switch):
        SiteConfiguration.objects.update_or_create(
            pk=1, defaults={"web_search_max_results": 5, "web_search_enabled": True}
        )

        response = admin_client.post(
            group_url("web_search"), {"web_search_enabled": switch, "web_search_max_results": "-1"}
        )

        errors = BeautifulSoup(response.content, "html.parser").select(".field-error")
        assert [error.parent.select_one("input")["name"] for error in errors] == ["web_search_max_results"]
        settings = errors[0].find_parent(attrs={"x-show": True})
        assert settings["x-show"] == "enabled || refused"
        assert "refused: true" in settings.find_parent("section")["x-data"]
        assert "refused = true" in settings["@invalid.capture"]
        config = SiteConfiguration.objects.get(pk=1)
        assert (config.web_search_enabled, config.web_search_max_results) == (True, 5)

    def test_a_save_beside_an_env_locked_setting_still_writes_the_others(self, admin_client, group_url, monkeypatch):
        config = SiteConfiguration.objects.get_instance()
        config.memory_max_lines = 150
        config.save()

        monkeypatch.setenv("DAIV_MEMORY_MAX_LINES", "99")
        response = admin_client.post(group_url("memory"), {"memory_max_lines": "10", "memory_max_bytes": "4096"})
        assert response.status_code == 302

        config.refresh_from_db()
        assert (config.memory_max_lines, config.memory_max_bytes) == (150, 4096)

    def test_cross_group_clear_secret_is_scoped_to_active_group(self, client, admin_user, group_url):
        """``clear_<secret>`` only takes effect when ``<secret>`` belongs to the active group."""
        config = SiteConfiguration.objects.get_instance()
        config.rocketchat_auth_token = "sk-keep-me"  # noqa: S105
        config.save()

        _enable_seed_provider("anthropic")
        client.force_login(admin_user)
        response = client.post(
            group_url("agent"), {"agent_model_name": "anthropic:claude-sonnet-4-6", "clear_rocketchat_auth_token": "on"}
        )
        assert response.status_code == 302

        config.refresh_from_db()
        assert config.rocketchat_auth_token == "sk-keep-me"  # noqa: S105


def test_split_provider_forms_handles_none():
    """Non-providers groups pass formset=None and must get back ([], [])."""
    from configuration.views import SiteConfigurationGroupView

    assert SiteConfigurationGroupView._split_provider_forms(None) == ([], [])


@pytest.mark.django_db
def test_providers_view_renders_built_in_and_custom_section_headings(client, admin_user):
    """The split contexts must surface in the rendered HTML as labelled sections."""
    Provider.objects.create(
        slug="my-azure",
        display_name="My Azure Display",
        provider_type=ProviderType.OPENAI,
        base_url="https://my.example.com/v1",
        api_key="sk-x",
        is_enabled=True,
    )
    client.force_login(admin_user)
    response = client.get(reverse("site_configuration", kwargs={"group_key": "providers"}))
    content = response.content.decode()
    assert "Built-in" in content
    assert "Custom" in content
    assert "My Azure Display" in content


@pytest.mark.django_db
def test_providers_view_splits_built_in_and_custom_forms(client, admin_user):
    """The providers page context must expose built-in and custom rows separately."""
    Provider.objects.create(
        slug="my-azure",
        display_name="My Azure",
        provider_type=ProviderType.OPENAI,
        base_url="https://my.example.com/v1",
        api_key="sk-x",
        is_enabled=True,
    )
    client.force_login(admin_user)
    response = client.get(reverse("site_configuration", kwargs={"group_key": "providers"}))
    assert response.status_code == 200
    built_in_slugs = [f.instance.slug for f in response.context["built_in_provider_forms"]]
    custom_slugs = [f.instance.slug for f in response.context["custom_provider_forms"]]
    assert set(built_in_slugs) == {"anthropic", "openai", "google_genai", "openrouter"}
    assert custom_slugs == ["my-azure"]


@pytest.mark.django_db
def test_providers_view_persists_new_sort_order(client, admin_user):
    """Submitting the formset with new sort_order values reorders rows."""
    client.force_login(admin_user)
    url = reverse("site_configuration", kwargs={"group_key": "providers"})
    response = client.get(url)
    formset = response.context["providers_formset"]
    total = formset.total_form_count()

    post = {
        "providers-TOTAL_FORMS": str(total),
        "providers-INITIAL_FORMS": str(total),
        "providers-MIN_NUM_FORMS": "0",
        "providers-MAX_NUM_FORMS": "1000",
    }
    for idx, form in enumerate(formset.forms):
        inst = form.instance
        new_order = {"anthropic": 999, "openai": 0}.get(inst.slug, inst.sort_order)
        post.update({
            f"providers-{idx}-id": str(inst.pk),
            f"providers-{idx}-slug": inst.slug,
            f"providers-{idx}-display_name": inst.display_name,
            f"providers-{idx}-provider_type": inst.provider_type,
            f"providers-{idx}-base_url": inst.base_url,
            f"providers-{idx}-extra_headers": "{}",
            f"providers-{idx}-is_enabled": "on" if inst.is_enabled else "",
            f"providers-{idx}-sort_order": str(new_order),
        })

    response = client.post(url, data=post, follow=False)
    assert response.status_code == 302
    assert Provider.objects.get(slug="anthropic").sort_order == 999
    assert Provider.objects.get(slug="openai").sort_order == 0


class TestAgentPickerWidget:
    """The shared agent picker now backs every ``MODEL_NAME_FIELDS`` entry in
    settings. These tests pin the contract that distinguishes its settings mode
    from the run-time mode (the latter is covered by the picker-context tests):

      - one POST key per field, carrying the full ``provider:model`` spec
      - paired model+thinking fields submit *both* values from one popover
      - the partner thinking field is suppressed from the standard render loop
      - an unset field's picker names the env default
    """

    def test_paired_model_field_submits_thinking_under_partner_name(self, client, admin_user, group_url):
        """One picker submits both agent_model_name and agent_thinking_level."""
        _enable_seed_provider("anthropic")
        client.force_login(admin_user)
        response = client.post(
            group_url("agent"), {"agent_model_name": "anthropic:claude-sonnet-4-6", "agent_thinking_level": "high"}
        )
        assert response.status_code == 302

        config = SiteConfiguration.objects.get_instance()
        assert config.agent_model_name == "anthropic:claude-sonnet-4-6"
        assert config.agent_thinking_level == "high"

    def test_max_paired_model_field_submits_thinking_under_partner_name(self, client, admin_user, group_url):
        """The second paired pair (``agent_max_*``) shares the same submission contract
        as ``agent_*`` — both POST keys land from one popover. Pinning this guards against
        a partial revert of ``_PAIRED_THINKING_FIELDS`` that would leave one pair behind."""
        _enable_seed_provider("anthropic")
        client.force_login(admin_user)
        response = client.post(
            group_url("agent"),
            {"agent_max_model_name": "anthropic:claude-sonnet-4-6", "agent_max_thinking_level": "medium"},
        )
        assert response.status_code == 302

        config = SiteConfiguration.objects.get_instance()
        assert config.agent_max_model_name == "anthropic:claude-sonnet-4-6"
        assert config.agent_max_thinking_level == "medium"

    def test_paired_thinking_field_is_skipped_in_render_loop(self, client, admin_user, group_url):
        """The standalone Select for the paired thinking-level must not render —
        the picker's levels are the sole UI. ``id_agent_thinking_level``
        belongs to Django's auto-generated Select; if it appears in the rendered
        HTML, two inputs would submit the same POST key."""
        _enable_seed_provider("anthropic")
        client.force_login(admin_user)
        response = client.get(group_url("agent"))
        content = response.content.decode()
        assert 'id="id_agent_thinking_level"' not in content
        assert 'id="id_agent_max_thinking_level"' not in content
        # Sanity: the model field still renders.
        assert "agent_model_name" in content

    def test_an_unset_field_s_picker_names_its_default(self, db):
        from configuration.forms import SiteConfigurationForm

        form = SiteConfigurationForm(
            instance=SiteConfiguration.objects.get_instance(),
            field_defaults={"agent_fallback_model_name": "openrouter:anthropic/claude-haiku-4.5"},
        )
        widget = form.fields["agent_fallback_model_name"].widget
        picker = widget.get_context("agent_fallback_model_name", None, {})["widget"]["picker"]
        assert picker.is_unset
        assert picker.name == "claude-haiku-4.5"

    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            ("", ""),  # empty input → empty output (early-return guard)
            ("anthropic:claude-sonnet-4-6", "claude-sonnet-4-6"),  # provider + bare model
            ("openrouter:anthropic/claude-haiku-4.5", "claude-haiku-4.5"),  # provider + org/model
            ("bare-model-name", "bare-model-name"),  # no provider prefix at all
            ("provider:", ""),  # provider with empty tail — degenerate
            ("provider:org/", "org/"),  # trailing slash falls through to the ``or name`` branch
        ],
    )
    def test_short_model_name(self, spec, expected):
        """Pure-Python coverage of ``short_model_name``'s five branches:
        the ``or name`` fallback at the end is only reached by the trailing-slash
        case, so removing it would silently return ``""`` for that input — caught here."""
        from core.utils import short_model_name

        assert short_model_name(spec) == expected

    def test_paired_widget_receives_thinking_default_and_initial(self, db):
        """Paired pickers must also carry the thinking default + the form's
        initial thinking value so the menu checks the right level."""
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        config.agent_thinking_level = "low"
        config.save()

        form = SiteConfigurationForm(
            instance=config,
            field_defaults={
                "agent_model_name": "openrouter:anthropic/claude-sonnet-4.6",
                "agent_thinking_level": "medium",
            },
        )
        widget = form.fields["agent_model_name"].widget
        assert widget.paired_thinking_field == "agent_thinking_level"
        assert widget.default_thinking == "medium"
        assert widget.initial_thinking == "low"

    def test_clear_persists_null_for_paired_picker(self, client, admin_user, group_url):
        """The "Use default" button posts empty strings for both keys. The form
        must persist NULL on both — not "" — because the field's ``CharField(null=True)``
        formfield sets ``empty_value=None``, so an empty submission goes to the DB
        as NULL rather than empty string. The ORM then reads back ``None``, which
        ``site_settings`` resolves to the field's default."""
        _enable_seed_provider("anthropic")
        config = SiteConfiguration.objects.get_instance()
        config.agent_model_name = "anthropic:claude-sonnet-4-6"
        config.agent_thinking_level = "high"
        config.save()
        client.force_login(admin_user)
        response = client.post(group_url("agent"), {"agent_model_name": "", "agent_thinking_level": ""})
        assert response.status_code == 302

        config.refresh_from_db()
        assert config.agent_model_name is None
        assert config.agent_thinking_level is None

    def test_clear_persists_null_for_standalone_picker(self, db):
        """Same as above for a non-paired model field — ``"" → NULL`` save semantics
        must hold uniformly across the 10 ``MODEL_NAME_FIELDS``. Goes through the
        form layer directly to avoid pulling in the web_fetch headers formset
        management data (the e2e flow is covered for the paired case)."""
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        config.web_fetch_model_name = "openai:gpt-5.4"
        config.save()

        form = SiteConfigurationForm(data={"web_fetch_model_name": ""}, instance=config)
        assert form.is_valid(), form.errors
        saved = form.save()
        assert saved.web_fetch_model_name is None

    def test_env_locked_model_field_renders_locked_pill_with_correct_tooltip(self, db):
        """Env-locked model fields must render the static locked pill (no Alpine
        menu) AND use the env-var tooltip — not the run-time "Fixed for this
        session" text. The latter is the default in the partial; if
        the widget stops threading ``locked_title``, this regresses silently."""
        from configuration.forms import SiteConfigurationForm

        form = SiteConfigurationForm(
            instance=SiteConfiguration.objects.get_instance(), env_locked_fields={"agent_model_name"}
        )
        html = str(form["agent_model_name"])
        assert 'aria-disabled="true"' in html
        # The interactive popover root must not render — otherwise an admin
        # could open the popover and "override" an env-locked value (the env
        # value still wins server-side, but the UI would lie).
        assert "agentPicker(" not in html
        assert "Locked by environment variable" in html
        assert "Fixed for this session" not in html
        assert 'name="agent_thinking_level"' not in html

    def test_standalone_picker_does_not_carry_paired_thinking_state(self, db):
        """A non-paired field must not pick up a thinking-level partner. Pins
        the ``_PAIRED_THINKING_FIELDS.get(name)`` branch that returns None for
        all 8 standalone model fields."""
        from configuration.forms import SiteConfigurationForm

        form = SiteConfigurationForm(instance=SiteConfiguration.objects.get_instance())
        widget = form.fields["web_fetch_model_name"].widget
        assert widget.paired_thinking_field is None
        ctx = widget.get_context("web_fetch_model_name", None, {})
        assert ctx["widget"]["picker"].with_effort is False
        assert 'name="agent_thinking_level"' not in str(form["web_fetch_model_name"])

    def test_paired_widget_initial_thinking_reads_post_on_bound_form(self, db):
        """On a validation-failure re-render, ``initial_thinking`` must reflect
        what the user submitted — not the DB-stored value. Otherwise the level
        silently reverts to the pre-submit state and the user can't tell
        why their pick keeps being lost."""
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        config.agent_thinking_level = "low"
        config.save()

        form = SiteConfigurationForm(
            data={"agent_model_name": "openrouter:bogus", "agent_thinking_level": "high"}, instance=config
        )
        widget = form.fields["agent_model_name"].widget
        assert widget.initial_thinking == "high"

    @pytest.mark.parametrize("field", ["agent_thinking_level", "agent_max_thinking_level"])
    @pytest.mark.parametrize(("submitted", "stored"), [("off", ""), ("", None), ("high", "high")])
    def test_a_thinking_level_saves_off_as_empty_and_unset_as_null(
        self, client, admin_user, group_url, field, submitted, stored
    ):
        client.force_login(admin_user)
        response = client.post(group_url("agent"), {field: submitted})
        assert response.status_code == 302
        assert getattr(SiteConfiguration.objects.get_instance(), field) == stored

    def test_the_fallback_thinking_level_rejects_off(self, client, admin_user, group_url):
        client.force_login(admin_user)
        response = client.post(group_url("agent"), {"agent_fallback_thinking_level": "off"})
        assert response.status_code == 200
        assert "agent_fallback_thinking_level" in response.context["form"].errors

    def test_an_env_locked_off_seeds_the_picker(self, client, admin_user, group_url, monkeypatch):
        monkeypatch.setenv("DAIV_AGENT_THINKING_LEVEL", "OFF")
        client.force_login(admin_user)

        page = client.get(group_url("agent"))
        assert page.context["form"].fields["agent_model_name"].widget.initial_thinking == "off"

    def test_a_stored_off_seeds_the_picker_with_off(self, db):
        from configuration.forms import SiteConfigurationForm

        config = SiteConfiguration.objects.get_instance()
        config.agent_thinking_level = ""
        config.save()

        form = SiteConfigurationForm(instance=config)
        widget = form.fields["agent_model_name"].widget
        assert widget.initial_thinking == "off"

    @pytest.mark.parametrize(
        ("model_field", "has_off"),
        [("agent_model_name", True), ("agent_max_model_name", True), ("agent_fallback_model_name", False)],
    )
    def test_the_agent_page_renders_off_only_for_the_site_thinking_levels(
        self, client, admin_user, group_url, model_field, has_off
    ):
        client.force_login(admin_user)
        response = client.get(group_url("agent"))
        assert response.status_code == 200

        field = BeautifulSoup(str(response.context["form"][model_field]), "html.parser")
        levels = json.loads(field.select_one("[data-picker]")["data-picker"])["levels"]
        assert (["off", "Off"] in levels) is has_off

    def test_the_agent_page_offers_the_viewer_s_recent_models(self, client, admin_user, group_url):
        _enable_seed_provider("openai")
        create_session(admin_user, agent_model="openai:gpt-5.4")
        client.force_login(admin_user)

        response = client.get(group_url("agent"))

        for form, name in (
            (response.context["form"], "agent_model_name"),
            (response.context["subagent_models_form"], "agent_subagent_models__explore"),
        ):
            assert form.fields[name].widget.recent_models == ["openai:gpt-5.4"]


@pytest.mark.django_db
def test_providers_view_creates_custom_provider(client, admin_user):
    """A formset POST with an extra row creates a new (unlocked) custom provider."""
    client.force_login(admin_user)
    url = reverse("site_configuration", kwargs={"group_key": "providers"})
    response = client.get(url)
    formset = response.context["providers_formset"]
    total = formset.total_form_count()
    new_idx = total

    post = {
        "providers-TOTAL_FORMS": str(total + 1),
        "providers-INITIAL_FORMS": str(total),
        "providers-MIN_NUM_FORMS": "0",
        "providers-MAX_NUM_FORMS": "1000",
    }
    for idx, form in enumerate(formset.forms):
        inst = form.instance
        post.update({
            f"providers-{idx}-id": str(inst.pk),
            f"providers-{idx}-slug": inst.slug,
            f"providers-{idx}-display_name": inst.display_name,
            f"providers-{idx}-provider_type": inst.provider_type,
            f"providers-{idx}-base_url": inst.base_url,
            f"providers-{idx}-extra_headers": "{}",
            f"providers-{idx}-is_enabled": "on" if inst.is_enabled else "",
            f"providers-{idx}-sort_order": str(inst.sort_order),
        })
    post.update({
        f"providers-{new_idx}-slug": "my-azure",
        f"providers-{new_idx}-display_name": "My Azure",
        f"providers-{new_idx}-provider_type": "openai",
        f"providers-{new_idx}-base_url": "https://my.example.com/v1",
        f"providers-{new_idx}-api_key": "sk-new",
        f"providers-{new_idx}-extra_headers": "{}",
        f"providers-{new_idx}-is_enabled": "on",
        f"providers-{new_idx}-sort_order": "1000",
    })

    response = client.post(url, data=post, follow=False)
    assert response.status_code == 302
    created = Provider.objects.get(slug="my-azure")
    assert created.is_locked is False
    assert created.api_key == "sk-new"


def _management(total: int, initial: int = 0) -> dict[str, str]:
    return {
        f"{PREFIX}-TOTAL_FORMS": str(total),
        f"{PREFIX}-INITIAL_FORMS": str(initial),
        f"{PREFIX}-MIN_NUM_FORMS": "0",
        f"{PREFIX}-MAX_NUM_FORMS": "1000",
    }


@pytest.mark.django_db
class TestSiteConfigurationViewWithAuthHeaders:
    def test_get_renders_formset(self, admin_client, make_auth_header):
        make_auth_header("context7.com", "X-API-Key", "sk-abc")
        response = admin_client.get(reverse("site_configuration", kwargs={"group_key": "web_fetch"}))
        assert response.status_code == 200
        body = response.content.decode()
        assert "context7.com" in body
        assert "X-API-Key" in body
        # Raw value not in body
        assert "sk-abc" not in body
        assert f'name="{PREFIX}-TOTAL_FORMS"' in body

    def test_post_creates_row(self, admin_client):
        data = {
            **_management(total=1),
            f"{PREFIX}-0-domain": "context7.com",
            f"{PREFIX}-0-header_name": "X-API-Key",
            f"{PREFIX}-0-header_value": "sk-abc",
        }
        response = admin_client.post(reverse("site_configuration", kwargs={"group_key": "web_fetch"}), data=data)
        assert response.status_code == 302
        assert WebFetchAuthHeader.objects.filter(domain="context7.com", header_name="X-API-Key").exists()

    def test_post_deletes_marked_row(self, admin_client, make_auth_header):
        row = make_auth_header("context7.com", "X-API-Key", "sk-abc")
        data = {
            **_management(total=1, initial=1),
            f"{PREFIX}-0-id": str(row.pk),
            f"{PREFIX}-0-domain": "context7.com",
            f"{PREFIX}-0-header_name": "X-API-Key",
            f"{PREFIX}-0-header_value": "",
            f"{PREFIX}-0-DELETE": "on",
        }
        admin_client.post(reverse("site_configuration", kwargs={"group_key": "web_fetch"}), data=data)
        assert not WebFetchAuthHeader.objects.filter(pk=row.pk).exists()

    def test_save_is_atomic_when_headers_formset_invalid(self, admin_client):
        """When the headers formset has an invalid row, nothing is saved."""
        # A row with a domain but no header_name is invalid (header_name is required).
        data = {
            **_management(total=1),
            f"{PREFIX}-0-domain": "context7.com",
            f"{PREFIX}-0-header_name": "",  # required field missing → formset invalid
            f"{PREFIX}-0-header_value": "sk-abc",
        }
        admin_client.post(reverse("site_configuration", kwargs={"group_key": "web_fetch"}), data=data)
        assert not WebFetchAuthHeader.objects.exists()

    def test_env_locked_ignores_submitted_formset(self, admin_client, make_auth_header, monkeypatch):
        """When ``DAIV_WEB_FETCH_AUTH_HEADERS`` is set, a POST that tries to
        create a row OR delete an existing one must be ignored — env-locked
        config must not be mutable through the UI.
        """
        from core import site_settings as ss_module

        existing = make_auth_header("kept.example.com", "X-Old", "old-value")
        monkeypatch.setenv("DAIV_WEB_FETCH_AUTH_HEADERS", '{"x.com": {"H": "v"}}')
        ss_module._docker_secret_cache.clear()

        data = {
            **_management(total=2, initial=1),
            # Try to delete the existing row.
            f"{PREFIX}-0-id": str(existing.pk),
            f"{PREFIX}-0-domain": "kept.example.com",
            f"{PREFIX}-0-header_name": "X-Old",
            f"{PREFIX}-0-header_value": "",
            f"{PREFIX}-0-DELETE": "on",
            # Try to create a new row.
            f"{PREFIX}-1-domain": "evil.example.com",
            f"{PREFIX}-1-header_name": "X-New",
            f"{PREFIX}-1-header_value": "smuggled",
        }
        admin_client.post(reverse("site_configuration", kwargs={"group_key": "web_fetch"}), data=data)

        assert WebFetchAuthHeader.objects.filter(pk=existing.pk).exists()
        assert not WebFetchAuthHeader.objects.filter(domain="evil.example.com").exists()


@pytest.mark.django_db
class TestWebFetchFallbackModel:
    FIELD = "web_fetch_fallback_model_name"

    def test_an_admin_saves_it_until_its_variable_locks_it(
        self, admin_client, group_url, monkeypatch, django_capture_on_commit_callbacks
    ):
        _enable_seed_provider("openai")
        with django_capture_on_commit_callbacks(execute=True):
            saved = admin_client.post(group_url("web_fetch"), {**_management(total=0), self.FIELD: "openai:gpt-6-luna"})
        assert saved.status_code == 302
        assert site_settings.web_fetch_fallback_model_name == "openai:gpt-6-luna"
        assert self._form(admin_client, group_url).fields[self.FIELD].is_env_locked is False

        monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", "openai:from-env")
        _docker_secret_cache.clear()

        assert site_settings.web_fetch_fallback_model_name == "openai:from-env"
        assert self._form(admin_client, group_url).fields[self.FIELD].is_env_locked is True

    @pytest.mark.parametrize(("submitted", "stored"), [("off", ""), ("", None)])
    def test_off_is_saved_as_empty_and_shown_again(self, admin_client, group_url, submitted, stored):
        saved = admin_client.post(group_url("web_fetch"), {**_management(total=0), self.FIELD: submitted})

        assert saved.status_code == 302
        assert getattr(SiteConfiguration.objects.get_instance(), self.FIELD) == stored
        assert (self._form(admin_client, group_url)[self.FIELD].value() or "") == submitted

    def test_a_variable_set_empty_shows_as_off(self, admin_client, group_url, monkeypatch):
        monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", "")

        field = BeautifulSoup(str(self._form(admin_client, group_url)[self.FIELD]), "html.parser")

        assert field.select_one(".agent-pill__name").get_text() == "Off"

    def test_no_other_model_takes_off(self, admin_client, group_url):
        page = admin_client.post(group_url("web_fetch"), {**_management(total=0), "web_fetch_model_name": "off"})

        assert page.status_code == 200
        assert "web_fetch_model_name" in page.context["form"].errors

    def test_its_page_names_it_and_its_default(self, admin_client, group_url):
        response = admin_client.get(group_url("web_fetch"))

        page = _page(response)
        assert page.select_one(f'form [name="{self.FIELD}"]') is not None
        assert "Web fetch fallback model" in _text(page.select_one("form section"))
        assert response.context["form"].fields[self.FIELD].widget.default_model == "openrouter:openai/gpt-6-luna"

    @staticmethod
    def _form(client, group_url):
        return client.get(group_url("web_fetch")).context["form"]


@pytest.mark.django_db
class TestTelegramGroupPage:
    URL = "/dashboard/configuration/telegram/"

    def test_page_renders_the_token_input_but_neither_generated_nor_derived_field(self, admin_client):
        response = admin_client.get(self.URL)
        assert response.status_code == 200
        content = response.content.decode()
        assert 'name="telegram_bot_token"' in content
        assert 'name="telegram_webhook_secret"' not in content
        assert 'name="telegram_bot_username"' not in content

    def test_page_flags_an_underived_bot_username(self, admin_client):
        # An empty derived username is the ONLY signal an admin gets that derivation
        # has not run — which is exactly the silent deep-link breakage it prevents.
        response = admin_client.get(self.URL)
        assert "Not derived yet" in response.content.decode()

    def test_page_shows_the_derived_bot_username_when_present(self, admin_client):
        config = SiteConfiguration.objects.get_instance()
        config.telegram_bot_username = "daiv_test_bot"
        config.save()
        SiteConfiguration._invalidate_cache()
        try:
            content = admin_client.get(self.URL).content.decode()
            assert "@daiv_test_bot" in content
            assert "Not derived yet" not in content
        finally:
            SiteConfiguration._invalidate_cache()

    def test_members_are_denied(self, member_client):
        assert member_client.get(self.URL).status_code == 403


ROCKETCHAT_RENAMED_MSGIDS = {
    "core": ("Rocket.Chat account ID", "The Rocket.Chat account's _id, sent as the X-User-Id header."),
    "configuration": ("The Rocket.Chat account's personal access token (X-Auth-Token).",),
}


@pytest.mark.django_db
class TestRocketChatGroupPage:
    URL = reverse("site_configuration", kwargs={"group_key": "rocketchat"})

    def test_the_settings_name_the_rocket_chat_account(self, admin_client):
        text = BeautifulSoup(admin_client.get(self.URL).content, "html.parser").get_text()

        for msgid in (*ROCKETCHAT_RENAMED_MSGIDS["core"], *ROCKETCHAT_RENAMED_MSGIDS["configuration"]):
            assert msgid in text
        assert "bot user" not in text.lower()

    @pytest.mark.parametrize(
        ("app", "msgid"), [(app, msgid) for app, msgids in ROCKETCHAT_RENAMED_MSGIDS.items() for msgid in msgids]
    )
    def test_the_portuguese_catalog_names_the_rocket_chat_account(self, app, msgid):
        catalog = (DAIV_DIR / app / "locale" / "pt" / "LC_MESSAGES" / "django.po").read_text(encoding="utf-8")
        entry = re.search(rf'^((?:#.*\n)*)msgid "{re.escape(msgid)}"\nmsgstr "(.*)"$', catalog, re.MULTILINE)

        assert entry, f"{app}'s pt catalog has no entry for {msgid!r}"
        flags, msgstr = entry.groups()
        assert "fuzzy" not in flags
        assert "conta Rocket.Chat" in msgstr
        assert "utilizador do bot" not in msgstr


def _template_sources() -> dict[str, str]:
    return {str(path): path.read_text(encoding="utf-8") for path in sorted(TEMPLATES_DIR.rglob("*.html"))}


def test_every_template_reference_resolves():
    """An include behind an untaken ``{% if %}`` (the env-lock badge) is never loaded by a page test."""
    sources = _template_sources()
    assert sources, f"no templates under {TEMPLATES_DIR}"
    unresolved = []
    for path, source in sources.items():
        for name in TEMPLATE_REFERENCE.findall(source):
            try:
                get_template(name)
            except TemplateDoesNotExist:
                unresolved.append(f"{path}: {name}")
    assert not unresolved, "Unresolvable template references:\n" + "\n".join(unresolved)


def test_every_static_reference_is_found():
    """The test storage renders any ``{% static %}`` path; the production manifest storage raises on a missing one."""
    sources = _template_sources()
    assert sources, f"no templates under {TEMPLATES_DIR}"
    missing = [
        f"{path}: {name}"
        for path, source in sources.items()
        for name in STATIC_REFERENCE.findall(source)
        if finders.find(name) is None
    ]
    assert not missing, "Static files not found:\n" + "\n".join(missing)


AGENT_GROUP_URL = reverse("site_configuration", kwargs={"group_key": "agent"})
EXPLORE_FIELD = "subagent_models-agent_subagent_models__explore"
GENERAL_PURPOSE_FIELD = "subagent_models-agent_subagent_models__general-purpose"


@pytest.mark.django_db
class TestAgentGroupSubagentModels:
    def test_the_group_shows_the_built_in_subagents_and_points_to_the_skill_pages(self, admin_client):
        content = admin_client.get(AGENT_GROUP_URL).content.decode()

        assert "Subagent models" in content
        assert f'name="{EXPLORE_FIELD}"' in content
        assert f'name="{GENERAL_PURPOSE_FIELD}"' in content
        assert reverse("skills:list") in content

    def test_the_built_in_rows_offer_levels_and_post_theirs(self, admin_client):
        _enable_seed_provider("openai")
        form = admin_client.get(AGENT_GROUP_URL).context["subagent_models_form"]

        for name in ("explore", "general-purpose"):
            picker = form.fields[f"agent_subagent_models__{name}"].widget.get_context("x", "", {})["widget"]["picker"]
            assert picker.with_effort is True
            assert picker.allow_off is True

        admin_client.post(
            AGENT_GROUP_URL, {EXPLORE_FIELD: "", GENERAL_PURPOSE_FIELD: "", f"{GENERAL_PURPOSE_FIELD}__thinking": "low"}
        )

        assert SiteConfiguration.objects.get_instance().agent_subagent_models == {
            "general-purpose": {"thinking_level": "low"}
        }

    def test_saving_writes_the_entries_beside_the_map_s_others(self, admin_client):
        config = SiteConfiguration.objects.get_instance()
        config.agent_subagent_models = {"cr-security": "openai:gpt-5.4"}
        config.save()
        _enable_seed_provider("openai")

        admin_client.post(AGENT_GROUP_URL, {EXPLORE_FIELD: "openai:gpt-5.4-mini", GENERAL_PURPOSE_FIELD: ""})

        assert SiteConfiguration.objects.get_instance().agent_subagent_models == {
            "cr-security": "openai:gpt-5.4",
            "explore": "openai:gpt-5.4-mini",
        }

    def test_an_unknown_level_is_shown_and_saves_nothing(self, admin_client):
        response = admin_client.post(
            AGENT_GROUP_URL, {EXPLORE_FIELD: "", GENERAL_PURPOSE_FIELD: "", f"{EXPLORE_FIELD}__thinking": "extreme"}
        )

        assert response.status_code == 200
        assert "Unknown thinking level: extreme." in response.content.decode()
        assert SiteConfiguration.objects.get_instance().agent_subagent_models == {}

    def test_an_entry_its_provider_cannot_serve_saves_nothing(self, admin_client):
        response = admin_client.post(AGENT_GROUP_URL, {EXPLORE_FIELD: "nosuch:model", GENERAL_PURPOSE_FIELD: ""})

        assert response.status_code == 200
        assert "Unsupported model" in response.content.decode()
        assert SiteConfiguration.objects.get_instance().agent_subagent_models == {}

    def test_a_post_without_the_rows_leaves_the_map_alone(self, admin_client):
        config = SiteConfiguration.objects.get_instance()
        config.agent_subagent_models = {"explore": "openai:gpt-5.4"}
        config.save()

        admin_client.post(AGENT_GROUP_URL, {"agent_recursion_limit": 100})

        assert SiteConfiguration.objects.get_instance().agent_subagent_models == {"explore": "openai:gpt-5.4"}

    def test_the_environment_locks_the_rows(self, admin_client, monkeypatch):
        from core import site_settings as ss_module

        _enable_seed_provider("openai")
        monkeypatch.setenv("DAIV_AGENT_SUBAGENT_MODELS", '{"explore": "openai:gpt-5.4-mini"}')
        ss_module._docker_secret_cache.clear()

        page = admin_client.get(AGENT_GROUP_URL).content.decode()
        admin_client.post(AGENT_GROUP_URL, {EXPLORE_FIELD: "openai:gpt-5.4", GENERAL_PURPOSE_FIELD: ""})

        assert "DAIV_AGENT_SUBAGENT_MODELS" in page
        assert f'name="{EXPLORE_FIELD}"' not in page
        assert SiteConfiguration.objects.get_instance().agent_subagent_models == {}

    def _explore_default(self, admin_client) -> str:
        form = admin_client.get(AGENT_GROUP_URL).context["subagent_models_form"]
        return form.fields["agent_subagent_models__explore"].widget.default_name

    def test_explore_s_default_is_its_own_model_when_a_provider_serves_it(self, admin_client):
        _enable_seed_provider("openrouter")

        assert self._explore_default(admin_client) == "claude-haiku-5.5"

    def test_explore_s_default_is_the_run_s_model_when_no_provider_serves_its_own(self, admin_client):
        assert self._explore_default(admin_client) == "Run's model"

    def test_explore_s_default_is_the_legacy_variable_s_model(self, admin_client, monkeypatch):
        from core import site_settings as ss_module

        _enable_seed_provider("openai")
        monkeypatch.setenv("DAIV_AGENT_EXPLORE_MODEL_NAME", "openai:gpt-5.4-mini")
        ss_module._docker_secret_cache.clear()

        assert self._explore_default(admin_client) == "gpt-5.4-mini"

    def test_saving_keeps_a_model_entry_saved_while_the_request_ran(self, admin_client, save_concurrently):
        save_concurrently(agent_skill_models={"plan": "openai:gpt-5.4"})

        admin_client.post(AGENT_GROUP_URL, {"agent_recursion_limit": 100})

        assert SiteConfiguration.objects.get_instance().agent_skill_models == {"plan": "openai:gpt-5.4"}

    def test_a_repositorys_entry_stays_listed_when_a_person_has_a_skill_of_that_name(self, admin_client, member_user):
        Skill.objects.create(name="repo-only", scope=SkillScope.USER, user=member_user, size_bytes=1, file_count=1)
        config = SiteConfiguration.objects.get_instance()
        config.agent_skill_models = {"repo-only": "openai:gpt-5.4"}
        config.save()

        page = admin_client.get(AGENT_GROUP_URL).content.decode()

        assert 'name="subagent_models-agent_skill_models__repo-only"' in page

    def test_entries_no_page_lists_can_be_cleared(self, admin_client):
        config = SiteConfiguration.objects.get_instance()
        config.agent_subagent_models = {"my-reviewer": "openai:gpt-5.4", "cr-security": "openai:gpt-5.4"}
        config.agent_skill_models = {"repo-only": "openai:gpt-5.4", "plan": "openai:gpt-5.4"}
        config.save()
        reviewer = "subagent_models-agent_subagent_models__my-reviewer"
        repo_skill = "subagent_models-agent_skill_models__repo-only"

        page = admin_client.get(AGENT_GROUP_URL).content.decode()
        admin_client.post(AGENT_GROUP_URL, {EXPLORE_FIELD: "", GENERAL_PURPOSE_FIELD: "", reviewer: "", repo_skill: ""})

        assert f'name="{reviewer}"' in page
        assert f'name="{repo_skill}"' in page
        assert "agent_subagent_models__cr-security" not in page
        assert "agent_skill_models__plan" not in page
        config = SiteConfiguration.objects.get_instance()
        assert config.agent_subagent_models == {"cr-security": "openai:gpt-5.4"}
        assert config.agent_skill_models == {"plan": "openai:gpt-5.4"}


@pytest.mark.django_db
class TestMovedGroups:
    """What every group whose settings left Configuration for the page they affect has in common."""

    @pytest.fixture(params=MOVED_GROUPS, ids=lambda group: group.key)
    def moved(self, request) -> MovedGroup:
        return request.param

    def test_only_a_section_with_a_switch_keeps_its_heading(self, admin_client, moved):
        page = _page(admin_client.get(moved.url))

        group = SiteConfiguration.get_group_by_key(moved.key)
        headings = [heading.get_text(strip=True) for heading in page.select("form h2.schedule-card__title")]
        assert headings == ([group.title] if group.toggle_field else [])

    def test_a_section_in_configuration_keeps_its_heading(self, admin_client, group_url):
        page = _page(admin_client.get(group_url("titling")))

        assert [heading.get_text(strip=True) for heading in page.select("form h2.schedule-card__title")] == ["Titling"]

    def test_an_environment_variable_shows_its_value_locked(self, admin_client, monkeypatch, moved):
        moved.store()
        monkeypatch.setenv(site_settings.get_env_var_name(moved.field), str(moved.other))

        field = _page(admin_client.get(moved.url)).select_one(f'input[name="{moved.field}"]')

        assert field["value"] == str(moved.other)
        assert field.has_attr("disabled")

    def test_a_save_is_confirmed_there_and_keeps_another_admins_concurrent_change(
        self, admin_client, save_concurrently, moved
    ):
        save_concurrently(agent_model_name="openai:gpt-5.4")

        response = admin_client.post(moved.url, {moved.field: str(moved.other)}, follow=True)

        assert response.redirect_chain == [(moved.url, 302)]
        assert [str(message) for message in response.context["messages"]] == ["Settings saved."]
        assert moved.value() == moved.other
        assert SiteConfiguration.objects.get(pk=1).agent_model_name == "openai:gpt-5.4"

    @pytest.mark.parametrize("address", ["url", "old_url"])
    def test_a_member_can_neither_open_nor_save_it(self, member_client, moved, address):
        moved.store()

        opened = member_client.get(getattr(moved, address))
        saved = member_client.post(getattr(moved, address), {moved.field: str(moved.other)})

        assert (opened.status_code, saved.status_code) == (403, 403)
        assert moved.value() == moved.stored

    def test_the_old_address_opens_it(self, admin_client, moved):
        response = admin_client.get(moved.old_url, follow=True)

        assert response.request["PATH_INFO"] == moved.url
        assert response.status_code == 200

    def test_a_page_opened_at_the_old_address_still_saves(self, admin_client, moved):
        response = admin_client.post(moved.old_url, {moved.field: str(moved.other)}, follow=True)

        assert response.request["PATH_INFO"] == moved.url
        assert moved.value() == moved.other


@pytest.mark.django_db
class TestMemorySettings:
    URL = reverse("memory:settings")

    LIMITS = {
        "memory_consolidation_min_pending": "10",
        "memory_consolidation_max_pending_age_days": "7",
        "memory_consolidation_min_interval_hours": "24",
        "memory_max_lines": "200",
        "memory_max_bytes": "10240",
    }
    MODELS = {
        "memory_extraction_model_name": "openrouter:openai/gpt-6-luna",
        "memory_extraction_fallback_model_name": "openrouter:anthropic/claude-haiku-5.5",
        "memory_consolidation_model_name": "",
    }

    def test_shows_the_eight_settings_with_their_labels_help_and_defaults(self, admin_client):
        response = admin_client.get(self.URL)

        page = _page(response)
        text = _text(page.select_one("form section"))
        for name in (*self.LIMITS, *self.MODELS):
            field = SiteConfiguration._meta.get_field(name)
            assert page.select_one(f'form [name="{name}"]') is not None, name
            assert field.verbose_name.capitalize() in text
            assert str(field.help_text) in text
        for name, default in self.LIMITS.items():
            assert page.select_one(f'input[name="{name}"]')["placeholder"] == default
        for name, default in self.MODELS.items():
            assert response.context["form"].fields[name].widget.default_model == default

    @pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])
    def test_the_settings_stay_in_reach_and_the_switch_out_of_them(self, admin_client, enabled):
        SiteConfiguration.objects.update_or_create(pk=1, defaults={"memory_enabled": enabled})

        page = _page(admin_client.get(self.URL))

        assert page.select('[name="memory_enabled"]') == []
        assert page.select_one('input[name="memory_max_lines"]').find_parent(attrs={"x-show": True}) is None
        notices = page.select("main .notice--found")
        assert [link["href"] for notice in notices for link in notice.select("a")] == (
            [] if enabled else [reverse("memory:list")]
        )

    def test_a_save_never_changes_the_switch(self, admin_client):
        SiteConfiguration.objects.update_or_create(pk=1, defaults={"memory_enabled": True})

        admin_client.post(self.URL, {"memory_enabled": "", "memory_max_lines": "150"})

        config = SiteConfiguration.objects.get(pk=1)
        assert (config.memory_enabled, config.memory_max_lines) == (True, 150)

    def test_a_refused_value_shows_its_error_and_stores_nothing(self, admin_client):
        SiteConfiguration.objects.update_or_create(pk=1, defaults={"memory_max_lines": 150})

        response = admin_client.post(self.URL, {"memory_max_lines": "0", "memory_max_bytes": "4096"})

        errors = _page(response).select(".field-error")
        assert [error.parent.select_one("input")["name"] for error in errors] == ["memory_max_lines"]
        config = SiteConfiguration.objects.get(pk=1)
        assert (config.memory_max_lines, config.memory_max_bytes) == (150, None)


@pytest.mark.django_db
class TestSandboxSettings:
    URL = reverse("sandbox_envs:settings")
    MIB = 1024 * 1024

    @pytest.fixture(autouse=True)
    def editable_api_key(self, monkeypatch):
        """The test settings set the key's variable, which would lock the field."""
        monkeypatch.delenv("DAIV_SANDBOX_API_KEY", raising=False)

    def test_shows_the_five_settings_with_their_labels_help_and_defaults(self, admin_client):
        page = _page(admin_client.get(self.URL))

        section = page.select_one("form section")
        text = _text(section)
        for label, help_text in (
            ("Sandbox timeout", "Timeout for sandbox requests, in seconds."),
            ("Sandbox API key", "API key for the sandbox service."),
            ("Browser", "Let the agent use a headless browser in sandbox environments that turn Browser on."),
            ("Browser memory", "Memory limit of each run's browser"),
            ("Browser CPUs", "CPU limit of each run's browser, separate from the environment's. At least 0.25."),
        ):
            assert label in text
            assert help_text in text
        names = {field["name"] for field in section.select('[name^="sandbox_"]')}
        assert names == {
            "sandbox_timeout",
            "sandbox_api_key",
            "sandbox_browser_enabled",
            "sandbox_browser_memory_bytes",
            "sandbox_browser_memory_bytes_unit",
            "sandbox_browser_cpus",
        }
        assert {
            name: section.select_one(f'input[name="{name}"]')["placeholder"]
            for name in ("sandbox_timeout", "sandbox_browser_memory_bytes", "sandbox_browser_cpus")
        } == {"sandbox_timeout": "600", "sandbox_browser_memory_bytes": "1", "sandbox_browser_cpus": "1.0"}

    def test_a_save_stores_the_timeout_and_the_browser_memory(self, admin_client):
        admin_client.post(
            self.URL,
            {"sandbox_timeout": "300", "sandbox_browser_memory_bytes": "2", "sandbox_browser_memory_bytes_unit": "GiB"},
        )

        config = SiteConfiguration.objects.get(pk=1)
        assert (config.sandbox_timeout, config.sandbox_browser_memory_bytes) == (300, 2048 * self.MIB)

    def test_a_refused_value_shows_its_error_and_stores_nothing(self, admin_client):
        SiteConfiguration.objects.update_or_create(pk=1, defaults={"sandbox_timeout": 150})

        response = admin_client.post(
            self.URL,
            {
                "sandbox_timeout": "300",
                "sandbox_browser_memory_bytes": "100",
                "sandbox_browser_memory_bytes_unit": "MiB",
            },
        )

        errors = _page(response).select(".field-error")
        assert [error.parent.select_one("input")["name"] for error in errors] == ["sandbox_browser_memory_bytes"]
        config = SiteConfiguration.objects.get(pk=1)
        assert (config.sandbox_timeout, config.sandbox_browser_memory_bytes) == (150, None)

    def test_the_api_key_shows_masked_and_stays_until_it_is_cleared(self, admin_client):
        config = SiteConfiguration.objects.get_instance()
        config.sandbox_api_key = "sk-sandbox-0123456789"
        config.save()

        response = admin_client.get(self.URL)

        assert "sk-sandbox-0123456789" not in response.content.decode()
        assert config.get_secret_hint("sandbox_api_key") in _text(_page(response).select_one("form section"))

        admin_client.post(self.URL, {"sandbox_api_key": "", "clear_sandbox_api_key": "", "sandbox_timeout": "300"})
        assert SiteConfiguration.objects.get(pk=1).sandbox_api_key == "sk-sandbox-0123456789"

        admin_client.post(self.URL, {"sandbox_api_key": "", "clear_sandbox_api_key": "on"})
        assert SiteConfiguration.objects.get(pk=1).sandbox_api_key is None


@pytest.mark.django_db
class TestSignInSettings:
    URL = reverse("user_sign_in_settings")

    SETTINGS = {"auth_signup_open", "auth_client_id", "auth_client_secret"}
    GITLAB_SETTINGS = {"auth_gitlab_url", "auth_gitlab_server_url"}
    CLIENT_ID = "made-up-id"
    CLIENT_SECRET = "made-up-secret-0123456789"  # noqa: S105

    def test_shows_the_connected_platforms_settings_with_their_labels_help_and_defaults(self, admin_client, platform):
        SiteConfiguration.objects.update_or_create(pk=1, defaults={"auth_login_enabled": True})

        response = admin_client.get(self.URL)

        section = _page(response).select_one("form section")
        expected = self.SETTINGS | (self.GITLAB_SETTINGS if platform == GitPlatform.GITLAB else set())
        assert {field["name"] for field in section.select('[name^="auth_"]')} == {"auth_login_enabled", *expected}
        assert section.select_one('input[type="checkbox"][name="auth_login_enabled"]').has_attr("checked")
        text = _text(section)
        for name in expected:
            field = response.context["form"].fields[name]
            assert str(field.label) in text
            assert str(field.help_text) in text
        if platform == GitPlatform.GITLAB:
            assert section.select_one('input[name="auth_gitlab_url"]')["placeholder"] == "https://gitlab.com"

    def test_a_save_without_the_secret_keeps_it_and_it_only_shows_masked(self, admin_client):
        config = SiteConfiguration.objects.get_instance()
        config.auth_client_id = self.CLIENT_ID
        config.auth_client_secret = self.CLIENT_SECRET
        config.save()

        response = admin_client.post(
            self.URL,
            {
                "auth_login_enabled": "on",
                "auth_signup_open": "on",
                "auth_client_id": self.CLIENT_ID,
                "auth_client_secret": "",
                "clear_auth_client_secret": "",
            },
            follow=True,
        )

        config = SiteConfiguration.objects.get(pk=1)
        assert (config.auth_signup_open, config.auth_client_secret) == (True, self.CLIENT_SECRET)
        assert self.CLIENT_SECRET not in response.content.decode()
        assert config.get_secret_hint("auth_client_secret") in _text(_page(response).select_one("form section"))

    def test_the_oauth_app_set_in_the_environment_shows_locked(self, admin_client, monkeypatch):
        monkeypatch.setenv("ALLAUTH_CLIENT_ID", self.CLIENT_ID)
        monkeypatch.setenv("ALLAUTH_CLIENT_SECRET", self.CLIENT_SECRET)

        response = admin_client.get(self.URL)

        page = _page(response)
        client_id = page.select_one('input[name="auth_client_id"]')
        assert (client_id["value"], client_id.has_attr("disabled")) == (self.CLIENT_ID, True)
        assert page.select_one('input[name="auth_client_secret"]') is None
        assert self.CLIENT_SECRET not in response.content.decode()

    @pytest.mark.parametrize(
        ("typed", "missing"),
        [
            ({"auth_client_id": CLIENT_ID}, "auth_client_secret"),
            ({"auth_client_secret": CLIENT_SECRET}, "auth_client_id"),
        ],
        ids=["only-an-id", "only-a-secret"],
    )
    def test_half_an_oauth_app_is_refused_with_the_error_on_the_other_half(self, admin_client, typed, missing):
        response = admin_client.post(self.URL, {"auth_signup_open": "on", **typed})

        errors = _page(response).select(".field-error")
        assert [error.parent.select_one("input")["name"] for error in errors] == [missing]
        config = SiteConfiguration.objects.get_instance()
        assert config.auth_client_id is None
        assert config.auth_client_secret is None
        assert config.auth_signup_open is None


@pytest.mark.django_db
class TestSandboxBrowserWarning:
    WARNING = NO_BROWSER_MESSAGE

    def _get(self, client, admin_user, group_url, *, browser: bool | None):
        client.force_login(admin_user)
        status = None if browser is None else SandboxStatus(browser=browser)
        with patch("configuration.views.SandboxCapabilityProbe.aget", AsyncMock(return_value=status)) as probe:
            response = client.get(group_url("sandbox"))
        return response.content.decode(), probe

    def test_warns_when_the_switch_is_on_and_the_service_cannot_run_a_browser(
        self, client, admin_user, group_url, monkeypatch
    ):
        monkeypatch.setenv("DAIV_SANDBOX_BROWSER_ENABLED", "true")

        content, probe = self._get(client, admin_user, group_url, browser=False)

        assert self.WARNING in content
        probe.assert_awaited_once()

    @pytest.mark.parametrize("browser", [True, None], ids=["capable", "unreachable"])
    def test_no_warning_unless_the_service_says_it_has_no_browser(
        self, client, admin_user, group_url, monkeypatch, browser
    ):
        monkeypatch.setenv("DAIV_SANDBOX_BROWSER_ENABLED", "true")

        content, probe = self._get(client, admin_user, group_url, browser=browser)

        assert self.WARNING not in content
        probe.assert_awaited_once()

    def test_no_browser_warning_while_the_switch_is_off_though_the_service_is_asked(
        self, client, admin_user, group_url
    ):
        content, probe = self._get(client, admin_user, group_url, browser=False)

        assert self.WARNING not in content
        probe.assert_awaited_once()

    def test_other_groups_do_not_ask_the_sandbox_service(self, admin_client, group_url, sandbox_probe):
        admin_client.get(group_url("agent"))

        sandbox_probe.assert_not_awaited()


@pytest.mark.django_db
class TestSandboxServiceStatus:
    FLOOR_WARNING = BELOW_FLOOR_MESSAGE % {"version": "v0.6.1"}
    CLOCK_PREFIX = "The sandbox service reports:"

    @pytest.fixture
    def page(self, admin_client, group_url, sandbox_probe):
        """Renders the sandbox settings as the sandbox service answering ``status`` leaves them."""

        def render(status: SandboxStatus | None) -> str:
            sandbox_probe.return_value = status
            return admin_client.get(group_url("sandbox")).content.decode()

        return render

    def test_warns_below_1_0_with_the_browser_setting_off(self, page):
        content = page(SandboxStatus(browser=False, version="v0.6.1"))

        assert self.FLOOR_WARNING in content
        assert NO_BROWSER_MESSAGE not in content

    def test_warns_below_1_0_beside_the_no_browser_warning(self, page, monkeypatch):
        monkeypatch.setenv("DAIV_SANDBOX_BROWSER_ENABLED", "true")

        content = page(SandboxStatus(browser=False, version="v0.6.1"))

        assert self.FLOOR_WARNING in content
        assert NO_BROWSER_MESSAGE in content

    def test_no_floor_warning_while_the_service_is_unreachable(self, page):
        content = page(None)

        assert "daiv-sandbox 1.0 or later" not in content
        assert "Docker in sandboxes" not in content
        assert "Sandbox runtime" not in content
        assert self.CLOCK_PREFIX not in content

    def test_shows_the_runtime_after_the_fields(self, page):
        content = page(SandboxStatus(browser=True, runtime="runc"))

        soup = BeautifulSoup(content, "html.parser")
        label = soup.find("span", string="Sandbox runtime")
        row = label.parent
        assert row.find("p", class_="font-mono").get_text(strip=True) == "runc"
        assert "shares the host kernel" in row.get_text(" ", strip=True)
        fields = row.parent
        assert row is fields.find_all(recursive=False)[-1]
        assert fields.find("input", attrs={"name": "sandbox_timeout"}) is not None

    @pytest.mark.parametrize(("docker", "shown"), [(True, "Supported"), (False, "Not supported")])
    def test_shows_whether_the_service_supports_docker(self, page, docker, shown):
        soup = BeautifulSoup(page(SandboxStatus(docker=docker)), "html.parser")

        row = soup.find("span", string="Docker in sandboxes").parent
        assert row.find("p").get_text(strip=True) == shown

    def test_shows_the_clock_warning_right_after_the_browser_field(self, page):
        status = SandboxStatus(browser=True, runtime="runsc", clock_warning="clocksource is hpet")

        content = page(status)

        soup = BeautifulSoup(content, "html.parser")
        browser_field = soup.find("input", attrs={"name": "sandbox_browser_enabled", "type": "checkbox"})
        notice = browser_field.find_parent("label").parent.find_next_sibling()
        assert "notice--found" in notice["class"]
        assert notice.get_text(" ", strip=True) == f"{self.CLOCK_PREFIX} clocksource is hpet"

    def test_shows_nothing_on_1_0_without_a_node_answer(self, page):
        content = page(SandboxStatus(browser=True, version="v1.0.0"))

        assert "daiv-sandbox 1.0 or later" not in content
        assert "Sandbox runtime" not in content
        assert self.CLOCK_PREFIX not in content


class TestGeneralGroup:
    def test_saving_a_time_zone_moves_the_schedules_to_their_clock_time_there(
        self, client, admin_user, group_url, monkeypatch, django_capture_on_commit_callbacks
    ):
        monkeypatch.setattr("django.utils.timezone.now", lambda: datetime(2026, 12, 10, 12, tzinfo=UTC))
        schedule = ScheduledJob.objects.create(
            user=admin_user,
            name="Nightly audit",
            prompt="p",
            repos=[{"repo_id": "daiv/test", "ref": ""}],
            frequency=Frequency.DAILY,
            time=time(9),
            next_run_at=datetime(2026, 12, 11, 9, tzinfo=UTC),
            time_zone="Europe/Lisbon",
        )
        client.force_login(admin_user)

        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(group_url("general"), {"time_zone": "Europe/Berlin"})

        assert response.status_code == 302
        assert SiteConfiguration.objects.get(pk=1).time_zone == "Europe/Berlin"
        schedule.refresh_from_db()
        assert schedule.next_run_at == datetime(2026, 12, 11, 8, tzinfo=UTC)
        assert "Next run Fri, Dec 11, 09:00" in client.get(reverse("schedule_list")).content.decode()

    def _language_select(self, response):
        return BeautifulSoup(response.content, "html.parser").select_one('select[name="language"]')

    def test_the_language_offers_each_shipped_language_and_shows_english_while_none_is_saved(
        self, admin_client, group_url
    ):
        select = self._language_select(admin_client.get(group_url("general")))

        assert [(option["value"], option.get_text(strip=True)) for option in select("option")] == [
            ("en", "English"),
            ("pt", "Português (Portugal)"),
        ]
        assert select.select_one("option[selected]")["value"] == "en"

    def test_saving_a_language_builds_the_message_in_it_and_teammates_follow(
        self, admin_client, member_client, group_url, monkeypatch
    ):
        # The view's atomic block is the outermost one in production, so its callbacks run as it exits.
        monkeypatch.setattr(transaction, "on_commit", lambda func, using=None, robust=False: func())

        with catalog({"Configuration saved.": "Configuração guardada."}, code="pt"):
            response = admin_client.post(group_url("general"), {"time_zone": "UTC", "language": "pt"})
            teammate_page = member_client.get(reverse("dashboard"))
            sign_in_page = Client().get(reverse("account_login"))

        assert response.status_code == 302
        assert SiteConfiguration.objects.get(pk=1).language == "pt"
        assert [message.message for message in get_messages(response.wsgi_request)] == ["Configuração guardada."]
        assert teammate_page["Content-Language"] == "pt"
        assert sign_in_page["Content-Language"] == "pt"

    def test_a_language_daiv_does_not_ship_is_refused(self, admin_client, group_url):
        response = admin_client.post(group_url("general"), {"time_zone": "UTC", "language": "fr"})

        assert response.status_code == 200
        assert SiteConfiguration.objects.get(pk=1).language is None
        assert self._language_select(response).find_next("p")["class"] == ["field-error"]

    def test_the_environment_locks_the_language(self, admin_client, group_url, portuguese_default):
        select = self._language_select(admin_client.get(group_url("general")))

        assert select.has_attr("disabled")
        assert select.select_one("option[selected]")["value"] == "pt"
        assert "Set by environment variable" in select.find_previous("label").get_text()


@pytest.mark.django_db
def test_a_portuguese_reader_reads_the_environment_lock_in_portuguese(admin_user, admin_client, group_url, monkeypatch):
    choose_language(admin_user, "pt")
    monkeypatch.setenv("DAIV_JOBS_THROTTLE_RATE", "10/min")

    with catalog({"Set by environment variable": "Definido por variável de ambiente"}, code="pt"):
        page = BeautifulSoup(admin_client.get(group_url("jobs")).content, "html.parser")

    label = page.find("label", attrs={"for": "id_jobs_throttle_rate"})
    assert "Definido por variável de ambiente" in label.get_text()
