import pytest
from bs4 import BeautifulSoup
from configuration.forms import (
    PROVIDERS_FORMSET_PREFIX,
    ModelEntriesForm,
    ModelEntry,
    ProviderForm,
    SiteConfigurationForm,
    WebFetchAuthHeaderForm,
    build_provider_formset,
    build_web_fetch_auth_header_formset,
)

from core.models import Provider, ProviderType, SiteConfiguration, WebFetchAuthHeader
from tests.unit_tests.configuration.conftest import formset_data
from tests.unit_tests.translation_stub import catalog


def _data(**overrides):
    base = {
        "slug": "myprov",
        "display_name": "My",
        "provider_type": ProviderType.OPENAI,
        "base_url": "https://api.example.com/v1",
        "api_key": "sk-x",
        "extra_headers": "{}",
        "is_enabled": "on",
        "sort_order": 0,
    }
    base.update(overrides)
    return base


@pytest.mark.django_db
def test_form_accepts_valid_data():
    form = ProviderForm(data=_data())
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_form_rejects_reserved_google_slug():
    form = ProviderForm(data=_data(slug="google"))
    assert not form.is_valid()
    assert "slug" in form.errors


@pytest.mark.django_db
@pytest.mark.parametrize("bad", ["UPPER", "with space", "1-leading-digit", "with/slash", "x" * 33])
def test_form_rejects_malformed_slug(bad):
    form = ProviderForm(data=_data(slug=bad))
    assert not form.is_valid()
    assert "slug" in form.errors


@pytest.mark.django_db
def test_form_rejects_non_http_base_url():
    form = ProviderForm(data=_data(base_url="ftp://example.com"))
    assert not form.is_valid()
    assert "base_url" in form.errors


@pytest.mark.django_db
def test_form_rejects_empty_api_key_on_enabled_new_row():
    form = ProviderForm(data=_data(api_key=""))
    assert not form.is_valid()
    assert "api_key" in form.errors


@pytest.mark.django_db
def test_form_allows_empty_api_key_on_disabled_new_row():
    form = ProviderForm(data=_data(api_key="", is_enabled=""))
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_form_rejects_non_dict_extra_headers():
    form = ProviderForm(data=_data(extra_headers="[1, 2]"))
    assert not form.is_valid()
    assert "extra_headers" in form.errors


@pytest.mark.django_db
def test_form_rejects_invalid_header_name():
    form = ProviderForm(data=_data(extra_headers='{"Bad Header": "v"}'))
    assert not form.is_valid()
    assert "extra_headers" in form.errors


@pytest.mark.django_db
def test_form_locked_row_blocks_slug_change():
    """Disabled slug/type fields ignore submitted values; locked rows save unchanged."""
    p = Provider.objects.get(slug="anthropic")
    p.api_key = "k"
    p.save()
    form = ProviderForm(data=_data(slug="renamed", provider_type=ProviderType.OPENAI, api_key=""), instance=p)
    assert form.is_valid(), form.errors
    saved = form.save()
    saved.refresh_from_db()
    assert saved.slug == "anthropic"
    assert saved.provider_type == ProviderType.ANTHROPIC


@pytest.mark.django_db
def test_form_locked_row_allows_toggle_enabled():
    p = Provider.objects.get(slug="openai")
    p.api_key = "k"
    p.save()
    form = ProviderForm(data=_data(slug="openai", provider_type=ProviderType.OPENAI, is_enabled=""), instance=p)
    assert form.is_valid(), form.errors
    saved = form.save()
    assert saved.is_enabled is False


@pytest.mark.django_db
def test_form_keeps_existing_key_when_blank_on_update():
    p = Provider.objects.create(slug="myprov", display_name="My", provider_type=ProviderType.OPENAI, api_key="orig")
    form = ProviderForm(data=_data(api_key=""), instance=p)
    assert form.is_valid(), form.errors
    saved = form.save()
    saved.refresh_from_db()
    assert saved.api_key == "orig"


@pytest.mark.django_db
@pytest.mark.parametrize(("value", "valid"), [("1", False), ("2", True), ("20", True), ("21", False)])
def test_site_form_bounds_the_session_repository_limit(value, valid):
    cfg = SiteConfiguration.objects.get_instance()
    form = SiteConfigurationForm(
        instance=cfg, env_locked_fields=set(), field_defaults={}, data={"jobs_max_session_repositories": value}
    )
    form.is_valid()
    assert ("jobs_max_session_repositories" not in form.errors) is valid


@pytest.mark.django_db
@pytest.mark.parametrize(("value", "valid"), [("0", False), ("1", True), ("100", True), ("101", False)])
def test_site_form_bounds_the_hand_off_repository_limit(value, valid):
    cfg = SiteConfiguration.objects.get_instance()
    form = SiteConfigurationForm(
        instance=cfg, env_locked_fields=set(), field_defaults={}, data={"jobs_max_handoff_repositories": value}
    )
    form.is_valid()
    assert ("jobs_max_handoff_repositories" not in form.errors) is valid


@pytest.mark.django_db
def test_site_form_flags_model_with_keyless_provider():
    p = Provider.objects.get(slug="openai")
    p.api_key = None
    p.is_enabled = True
    p.save()

    cfg = SiteConfiguration.objects.get_instance()
    form = SiteConfigurationForm(
        instance=cfg, env_locked_fields=set(), field_defaults={}, data={"agent_model_name": "openai:gpt-5.4"}
    )
    form.is_valid()
    assert any("API key" in str(e) for e in form.errors.get("agent_model_name", []))


@pytest.mark.django_db
def test_site_form_flags_model_with_disabled_provider():
    p = Provider.objects.get(slug="openai")
    p.api_key = "k"
    p.is_enabled = False
    p.save()

    cfg = SiteConfiguration.objects.get_instance()
    form = SiteConfigurationForm(
        instance=cfg, env_locked_fields=set(), field_defaults={}, data={"agent_model_name": "openai:gpt-5.4"}
    )
    form.is_valid()
    assert any("disabled" in str(e) for e in form.errors.get("agent_model_name", []))


@pytest.mark.django_db
def test_formset_rejects_duplicate_slug():
    row = {
        "slug": "vllm",
        "display_name": "vLLM",
        "provider_type": ProviderType.OPENAI,
        "base_url": "",
        "api_key": "sk-x",
        "extra_headers": "{}",
        "is_enabled": "on",
        "sort_order": "0",
    }
    data = formset_data(PROVIDERS_FORMSET_PREFIX, [row, row])
    formset = build_provider_formset()(data, queryset=Provider.objects.none(), prefix=PROVIDERS_FORMSET_PREFIX)
    assert not formset.is_valid()
    # ``slug`` is unique so Django's modelformset surfaces the duplicate before
    # the custom check runs; either message is acceptable.
    errors = str(formset.non_form_errors()) + str([f.errors for f in formset.forms])
    assert "duplicate" in errors.lower()


@pytest.mark.django_db
def test_formset_ignores_unsaved_row_removed_from_dom():
    """Phantom form for a DOM-removed empty row must not raise required-field errors."""
    empty_row = {
        "slug": "",
        "display_name": "",
        "provider_type": "",
        "base_url": "",
        "api_key": "",
        "extra_headers": "",
        "is_enabled": "",
        "sort_order": "0",
    }
    data = formset_data(PROVIDERS_FORMSET_PREFIX, [{}, empty_row])
    formset = build_provider_formset()(data, queryset=Provider.objects.none(), prefix=PROVIDERS_FORMSET_PREFIX)
    assert formset.is_valid(), [f.errors for f in formset.forms]


@pytest.mark.django_db
def test_formset_rejects_delete_on_locked_row():
    """A crafted POST that marks a locked seed row for delete must not 500 the request."""
    locked = Provider.objects.get(slug="anthropic")
    data = {
        f"{PROVIDERS_FORMSET_PREFIX}-TOTAL_FORMS": "1",
        f"{PROVIDERS_FORMSET_PREFIX}-INITIAL_FORMS": "1",
        f"{PROVIDERS_FORMSET_PREFIX}-MIN_NUM_FORMS": "0",
        f"{PROVIDERS_FORMSET_PREFIX}-MAX_NUM_FORMS": "1000",
        f"{PROVIDERS_FORMSET_PREFIX}-0-id": str(locked.pk),
        f"{PROVIDERS_FORMSET_PREFIX}-0-slug": locked.slug,
        f"{PROVIDERS_FORMSET_PREFIX}-0-display_name": locked.display_name,
        f"{PROVIDERS_FORMSET_PREFIX}-0-provider_type": locked.provider_type,
        f"{PROVIDERS_FORMSET_PREFIX}-0-base_url": locked.base_url,
        f"{PROVIDERS_FORMSET_PREFIX}-0-extra_headers": "{}",
        f"{PROVIDERS_FORMSET_PREFIX}-0-is_enabled": "on",
        f"{PROVIDERS_FORMSET_PREFIX}-0-sort_order": str(locked.sort_order),
        f"{PROVIDERS_FORMSET_PREFIX}-0-DELETE": "on",
    }
    formset = build_provider_formset()(
        data, queryset=Provider.objects.filter(pk=locked.pk), prefix=PROVIDERS_FORMSET_PREFIX
    )
    assert not formset.is_valid()
    assert any("Locked provider" in str(e) for e in formset.non_form_errors())


@pytest.mark.django_db
def test_form_rejects_slug_rename_on_saved_custom_row():
    """Slug is immutable after creation on any saved row, locked or not."""
    p = Provider.objects.create(slug="my-custom", display_name="My", provider_type=ProviderType.OPENAI, api_key="k")
    form = ProviderForm(data=_data(slug="renamed", provider_type=ProviderType.OPENAI, api_key=""), instance=p)
    assert not form.is_valid()
    assert "slug" in form.errors


@pytest.mark.django_db
@pytest.mark.parametrize(
    "base_url", ["https://llm.example.com", "https://api.example.com/", "https://api.example.com/openai"]
)
def test_form_warns_on_openai_base_url_missing_version_segment(base_url):
    form = ProviderForm(data=_data(base_url=base_url, provider_type=ProviderType.OPENAI))
    assert form.is_valid(), form.errors
    assert form.base_url_version_warning is not None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.example.com/v1",
        "https://api.example.com/v1/",
        "https://api.example.com/v2beta/openai",
        "https://api.example.com/v1beta1",
        "https://api.example.com/v10",
        "https://api.example.com/V1/",  # case-insensitive — admins typing /V1 should not trip a false-positive
    ],
)
def test_form_no_warning_when_base_url_has_version_segment(base_url):
    form = ProviderForm(data=_data(base_url=base_url, provider_type=ProviderType.OPENAI))
    assert form.is_valid(), form.errors
    assert form.base_url_version_warning is None


@pytest.mark.django_db
def test_form_no_warning_for_non_openai_type():
    """Anthropic/Google/OpenRouter rows aren't subject to the OpenAI path-append quirk."""
    form = ProviderForm(data=_data(base_url="https://api.example.com", provider_type=ProviderType.ANTHROPIC))
    assert form.is_valid(), form.errors
    assert form.base_url_version_warning is None


@pytest.mark.django_db
def test_form_no_warning_when_base_url_empty():
    form = ProviderForm(data=_data(base_url="", provider_type=ProviderType.OPENAI, is_enabled=""))
    assert form.is_valid(), form.errors
    assert form.base_url_version_warning is None


@pytest.mark.django_db
def test_form_persists_use_responses_api_flag():
    form = ProviderForm(data=_data(use_responses_api="on"))
    assert form.is_valid(), form.errors
    saved = form.save()
    saved.refresh_from_db()
    assert saved.use_responses_api is True


@pytest.mark.django_db
def test_form_persists_openai_request_settings():
    form = ProviderForm(
        data=_data(
            send_reasoning_effort="on",
            max_output_tokens="64000",
            response_timeout_seconds="300",
            max_concurrent_calls="4",
        )
    )
    assert form.is_valid(), form.errors
    saved = form.save()
    saved.refresh_from_db()
    assert saved.send_reasoning_effort is True
    assert saved.max_output_tokens == 64_000
    assert saved.response_timeout_seconds == 300
    assert saved.max_concurrent_calls == 4


@pytest.mark.django_db
def test_form_clears_openai_request_settings():
    provider = Provider.objects.create(
        slug="myprov",
        display_name="My",
        provider_type=ProviderType.OPENAI,
        api_key="k",
        send_reasoning_effort=True,
        max_output_tokens=64_000,
        response_timeout_seconds=300,
        max_concurrent_calls=4,
    )
    form = ProviderForm(
        data=_data(max_output_tokens="", response_timeout_seconds="", max_concurrent_calls=""), instance=provider
    )
    assert form.is_valid(), form.errors
    saved = form.save()
    saved.refresh_from_db()
    assert saved.send_reasoning_effort is False
    assert saved.max_output_tokens is None
    assert saved.response_timeout_seconds is None
    assert saved.max_concurrent_calls is None


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["max_output_tokens", "response_timeout_seconds", "max_concurrent_calls"])
@pytest.mark.parametrize("bad", ["0", "-1", "lots"])
def test_form_rejects_a_request_limit_that_is_not_positive(field, bad):
    form = ProviderForm(data=_data(**{field: bad}))
    assert not form.is_valid()
    assert field in form.errors


@pytest.mark.django_db
def test_form_persists_verify_ssl_disabled():
    """Unchecking the box stores ``verify_ssl=False`` (admin opted out of TLS verification)."""
    form = ProviderForm(data=_data())  # _data omits verify_ssl → unchecked
    assert form.is_valid(), form.errors
    saved = form.save()
    saved.refresh_from_db()
    assert saved.verify_ssl is False


@pytest.mark.django_db
def test_form_persists_verify_ssl_enabled():
    form = ProviderForm(data=_data(verify_ssl="on"))
    assert form.is_valid(), form.errors
    saved = form.save()
    saved.refresh_from_db()
    assert saved.verify_ssl is True


@pytest.mark.django_db
def test_form_verify_ssl_initial_is_true_on_new_row():
    """The form's checkbox renders checked by default — admins must opt out, not in."""
    form = ProviderForm()
    assert form.fields["verify_ssl"].initial is True


@pytest.mark.django_db
@pytest.mark.parametrize("ptype", [ProviderType.GOOGLE_GENAI, ProviderType.ANTHROPIC])
def test_form_warns_when_verify_ssl_disabled_on_unsupported_type(ptype):
    """Toggling verify_ssl=False on Google/Anthropic is a silent no-op at the SDK layer;
    the form surfaces this so the admin doesn't think they've opted out when they haven't."""
    form = ProviderForm(data=_data(provider_type=ptype, base_url=""))
    assert form.is_valid(), form.errors
    assert form.verify_ssl_warning is not None


@pytest.mark.django_db
def test_form_no_verify_ssl_warning_on_supported_type():
    """OpenAI / OpenRouter rows do thread the http_client through, so no warning."""
    form = ProviderForm(data=_data(provider_type=ProviderType.OPENAI))
    assert form.is_valid(), form.errors
    assert form.verify_ssl_warning is None


@pytest.mark.django_db
def test_form_no_verify_ssl_warning_when_enabled():
    form = ProviderForm(data=_data(provider_type=ProviderType.GOOGLE_GENAI, base_url="", verify_ssl="on"))
    assert form.is_valid(), form.errors
    assert form.verify_ssl_warning is None


@pytest.mark.django_db
def test_unbound_form_warnings_are_none():
    """Regression: ``_collect_provider_warnings`` must never raise on an empty/unbound form."""
    form = ProviderForm()
    assert form.base_url_version_warning is None
    assert form.verify_ssl_warning is None


@pytest.mark.django_db
class TestWebFetchAuthHeaderForm:
    def test_valid_row_saves_encrypted_value(self):
        form = WebFetchAuthHeaderForm(
            data={"domain": "context7.com", "header_name": "X-API-Key", "header_value": "sk-abc"}
        )
        assert form.is_valid(), form.errors
        instance = form.save()
        instance.refresh_from_db()
        assert instance.header_value == "sk-abc"

    def test_rejects_domain_with_scheme(self):
        form = WebFetchAuthHeaderForm(
            data={"domain": "https://context7.com", "header_name": "X-API-Key", "header_value": "v"}
        )
        assert not form.is_valid()
        assert "domain" in form.errors

    def test_rejects_domain_with_path(self):
        form = WebFetchAuthHeaderForm(
            data={"domain": "context7.com/v1", "header_name": "X-API-Key", "header_value": "v"}
        )
        assert not form.is_valid()
        assert "domain" in form.errors

    def test_rejects_invalid_header_name(self):
        form = WebFetchAuthHeaderForm(data={"domain": "context7.com", "header_name": "X API Key", "header_value": "v"})
        assert not form.is_valid()
        assert "header_name" in form.errors

    def test_partial_row_required_together(self):
        form = WebFetchAuthHeaderForm(data={"domain": "context7.com", "header_name": "X-API-Key", "header_value": ""})
        assert not form.is_valid()
        assert "header_value" in form.errors

    def test_existing_row_keeps_value_when_header_value_blank(self, make_auth_header):
        existing = make_auth_header("context7.com", "X-API-Key", "keep-me")
        form = WebFetchAuthHeaderForm(
            data={"domain": "context7.com", "header_name": "X-API-Key", "header_value": ""}, instance=existing
        )
        assert form.is_valid(), form.errors
        instance = form.save()
        instance.refresh_from_db()
        assert instance.header_value == "keep-me"


def _management(total: int, initial: int = 0) -> dict[str, str]:
    return {
        "form-TOTAL_FORMS": str(total),
        "form-INITIAL_FORMS": str(initial),
        "form-MIN_NUM_FORMS": "0",
        "form-MAX_NUM_FORMS": "1000",
    }


@pytest.mark.django_db
class TestWebFetchAuthHeaderFormset:
    def test_empty_formset_is_valid(self):
        formset = build_web_fetch_auth_header_formset()(
            data=_management(total=0), queryset=WebFetchAuthHeader.objects.none()
        )
        assert formset.is_valid(), formset.errors

    def test_duplicate_pair_within_formset_rejected(self):
        data = {
            **_management(total=2),
            "form-0-domain": "context7.com",
            "form-0-header_name": "X-API-Key",
            "form-0-header_value": "a",
            "form-1-domain": "context7.com",
            "form-1-header_name": "X-API-Key",
            "form-1-header_value": "b",
        }
        formset = build_web_fetch_auth_header_formset()(data=data, queryset=WebFetchAuthHeader.objects.none())
        assert not formset.is_valid()

    def test_blank_row_dropped(self):
        data = {**_management(total=1), "form-0-domain": "", "form-0-header_name": "", "form-0-header_value": ""}
        formset = build_web_fetch_auth_header_formset()(data=data, queryset=WebFetchAuthHeader.objects.none())
        assert formset.is_valid(), formset.errors
        formset.save()
        assert WebFetchAuthHeader.objects.count() == 0


@pytest.mark.django_db
class TestTelegramForm:
    def test_webhook_secret_is_never_a_form_field(self):
        # It is DAIV-generated. Rendering it as a typed secret input would invite an admin
        # to overwrite the value the fail-closed webhook route compares against.
        assert "telegram_webhook_secret" not in SiteConfigurationForm.SECRET_FIELDS
        assert "telegram_bot_token" in SiteConfigurationForm.SECRET_FIELDS

    def test_bot_username_is_not_editable(self):
        assert "telegram_bot_username" not in SiteConfigurationForm.Meta.fields

    def test_group_form_offers_only_the_toggle_and_the_token(self):
        group = SiteConfiguration.get_group_by_key("telegram")
        form = SiteConfigurationForm(instance=SiteConfiguration.objects.get_instance(), group=group)
        assert set(form.fields) == {"telegram_enabled", "telegram_bot_token"}


@pytest.fixture
def usable_openai(db):
    provider = Provider.objects.get(slug="openai")
    provider.api_key = "k"
    provider.is_enabled = True
    provider.save()
    return provider


ENTRIES = [
    ModelEntry("agent_skill_models", "code-review", "Skill", ""),
    ModelEntry("agent_subagent_models", "cr-security", "cr-security", ""),
]
SKILL_FIELD = "agent_skill_models__code-review"
DETECTOR_FIELD = "agent_subagent_models__cr-security"


def _stored(**maps) -> SiteConfiguration:
    config = SiteConfiguration.objects.get_instance()
    for field, entries in maps.items():
        setattr(config, field, entries)
    config.save()
    return config


@pytest.mark.django_db
class TestModelEntriesForm:
    def test_a_changed_entry_is_written_beside_the_map_s_other_entries(self, usable_openai):
        config = _stored(agent_subagent_models={"explore": "openai:gpt-5.4-mini"})
        form = ModelEntriesForm(ENTRIES, {SKILL_FIELD: "", DETECTOR_FIELD: "openai:gpt-5.4"}, stored=config)

        assert form.is_valid(), form.errors
        assert form.apply_to(config) == ["agent_subagent_models"]
        assert config.agent_subagent_models == {"explore": "openai:gpt-5.4-mini", "cr-security": "openai:gpt-5.4"}
        assert config.agent_skill_models == {}

    def test_clearing_an_entry_removes_it(self, usable_openai):
        config = _stored(agent_skill_models={"code-review": "openai:gpt-5.4", "plan": "openai:gpt-5.4"})
        form = ModelEntriesForm(ENTRIES, {SKILL_FIELD: "", DETECTOR_FIELD: ""}, stored=config)

        assert form.is_valid(), form.errors
        form.apply_to(config)
        assert config.agent_skill_models == {"plan": "openai:gpt-5.4"}

    def test_an_object_entry_shows_its_model_and_level_and_stores_what_the_row_posts(self, usable_openai):
        config = _stored(agent_skill_models={"code-review": {"model": "openai:gpt-5.4", "thinking_level": "low"}})
        unchanged = ModelEntriesForm(
            ENTRIES,
            {SKILL_FIELD: "openai:gpt-5.4", f"{SKILL_FIELD}__thinking": "low", DETECTOR_FIELD: ""},
            stored=config,
        )
        changed = ModelEntriesForm(
            ENTRIES,
            {SKILL_FIELD: "openai:gpt-5.4-mini", f"{SKILL_FIELD}__thinking": "high", DETECTOR_FIELD: ""},
            stored=config,
        )

        assert unchanged.is_valid() and unchanged.changed_data == []
        assert changed.is_valid(), changed.errors
        changed.apply_to(config)
        assert config.agent_skill_models == {"code-review": {"model": "openai:gpt-5.4-mini", "thinking_level": "high"}}

    def test_clearing_the_model_keeps_an_entry_that_still_has_a_level(self, usable_openai):
        config = _stored(agent_subagent_models={"cr-security": {"model": "openai:gpt-5.4", "thinking_level": "low"}})
        form = ModelEntriesForm(
            ENTRIES, {SKILL_FIELD: "", DETECTOR_FIELD: "", f"{DETECTOR_FIELD}__thinking": "low"}, stored=config
        )

        assert form.is_valid(), form.errors
        form.apply_to(config)
        assert config.agent_subagent_models == {"cr-security": {"thinking_level": "low"}}

    def test_clearing_the_model_and_the_level_removes_the_entry(self, usable_openai):
        config = _stored(agent_subagent_models={"cr-security": {"model": "openai:gpt-5.4", "thinking_level": "low"}})
        form = ModelEntriesForm(ENTRIES, {SKILL_FIELD: "", DETECTOR_FIELD: ""}, stored=config)

        assert form.is_valid(), form.errors
        form.apply_to(config)
        assert "cr-security" not in config.agent_subagent_models

    def test_a_level_is_stored_lowercase_and_an_unknown_one_is_refused(self, db):
        config = _stored()
        form = ModelEntriesForm(ENTRIES, {SKILL_FIELD: "", f"{SKILL_FIELD}__thinking": "High"}, stored=config)
        bad = ModelEntriesForm(ENTRIES, {SKILL_FIELD: "", f"{SKILL_FIELD}__thinking": "extreme"}, stored=config)

        assert form.is_valid(), form.errors
        form.apply_to(config)
        assert config.agent_skill_models == {"code-review": {"thinking_level": "high"}}
        assert not bad.is_valid()
        assert f"{SKILL_FIELD}__thinking" in bad.errors

    def test_the_picker_posts_the_level_under_the_row_s_prefixed_thinking_field(self, db):
        form = ModelEntriesForm(ENTRIES, {f"p-{SKILL_FIELD}__thinking": "low"}, stored=_stored(), prefix="p")

        widget = form.fields[SKILL_FIELD].widget
        assert widget.paired_thinking_field == f"p-{SKILL_FIELD}__thinking"
        assert widget.initial_thinking == "low"

    @pytest.mark.parametrize(
        ("change", "model", "expected"),
        [
            ({}, "nosuch:model", "Unsupported model"),
            ({"is_enabled": False}, "openai:gpt-5.4", "disabled"),
            ({"api_key": None}, "openai:gpt-5.4", "API key"),
        ],
        ids=["unknown-provider", "disabled-provider", "keyless-provider"],
    )
    def test_a_changed_entry_its_provider_cannot_serve_is_refused(self, usable_openai, change, model, expected):
        for field, value in change.items():
            setattr(usable_openai, field, value)
        usable_openai.save()
        form = ModelEntriesForm(ENTRIES, {SKILL_FIELD: model, DETECTOR_FIELD: ""}, stored=_stored())

        assert not form.is_valid()
        assert expected in form.errors[SKILL_FIELD][0]

    def test_an_unchanged_entry_whose_provider_went_away_is_kept_and_flagged(self, usable_openai):
        config = _stored(agent_skill_models={"code-review": "openai:gpt-5.4"})
        usable_openai.is_enabled = False
        usable_openai.save()
        form = ModelEntriesForm(ENTRIES, {SKILL_FIELD: "openai:gpt-5.4", DETECTOR_FIELD: ""}, stored=config)

        assert form.is_valid(), form.errors
        assert form.apply_to(config) == []
        assert "disabled" in form.stale_reasons[SKILL_FIELD]
        assert form.fields[SKILL_FIELD].widget.stale is True

    def test_a_map_its_environment_variable_sets_is_locked(self, usable_openai, monkeypatch):
        from core import site_settings as ss_module

        monkeypatch.setenv("DAIV_AGENT_SKILL_MODELS", '{"code-review": "openai:gpt-5.4-mini"}')
        ss_module._docker_secret_cache.clear()
        config = _stored()
        form = ModelEntriesForm(ENTRIES, {SKILL_FIELD: "openai:gpt-5.4", DETECTOR_FIELD: ""}, stored=config)

        assert form.fields[SKILL_FIELD].disabled
        assert form.fields[SKILL_FIELD].initial == "openai:gpt-5.4-mini"
        assert form.is_valid(), form.errors
        assert form.apply_to(config) == []
        assert form.is_editable

    def test_a_post_without_its_pickers_is_not_a_submission(self, db):
        form = ModelEntriesForm(ENTRIES, stored=_stored(), prefix="subagent_models")

        assert not form.is_submitted({"agent_recursion_limit": "100"})
        assert form.is_submitted({f"subagent_models-{DETECTOR_FIELD}": ""})

    def test_an_unset_entry_s_picker_names_the_default(self, db):
        entry = ModelEntry("agent_subagent_models", "explore", "explore", "", default_label="claude-haiku-5-5")
        form = ModelEntriesForm([entry], stored=_stored())

        picker = form.fields["agent_subagent_models__explore"].widget.get_context("x", "", {})["widget"]["picker"]
        assert picker.is_unset
        assert picker.name == "claude-haiku-5-5"


@pytest.mark.django_db
class TestSearXNGForm:
    def form(self, data, **kwargs):
        return SiteConfigurationForm(
            data=data,
            instance=SiteConfiguration.objects.get_instance(),
            group=SiteConfiguration.get_group_by_key("web_search"),
            **kwargs,
        )

    @pytest.mark.parametrize("host", ["searxng", "my_searxng"])
    def test_saves_complete_internal_endpoint_without_an_api_key(self, host):
        endpoint = f"http://{host}:8080/prefix/search"
        form = self.form({
            "web_search_engine": "searxng",
            "web_search_searxng_url": endpoint,
            "web_search_searxng_timeout_seconds": "25",
        })
        assert form.is_valid(), form.errors
        saved = form.save()
        saved.refresh_from_db()
        assert saved.web_search_engine == "searxng"
        assert saved.web_search_searxng_url == endpoint
        assert saved.web_search_searxng_timeout_seconds == 25
        assert saved.web_search_api_key is None

    def test_requires_endpoint_when_searxng_is_selected(self):
        form = self.form({"web_search_engine": "searxng"})
        assert not form.is_valid()
        assert "web_search_searxng_url" in form.errors

    @pytest.mark.parametrize("engine", ["duckduckgo", "tavily"])
    def test_other_engines_do_not_require_a_searxng_endpoint(self, engine):
        form = self.form({"web_search_engine": engine, "web_search_api_key": "test-key"})
        assert form.is_valid(), form.errors

    @pytest.mark.parametrize("url", ["file:///search", "https://user:secret@search.example.com/search"])
    def test_rejects_invalid_endpoint(self, url):
        form = self.form({"web_search_engine": "searxng", "web_search_searxng_url": url})
        assert not form.is_valid()
        assert "web_search_searxng_url" in form.errors

    def test_environment_locked_endpoint_is_used_instead_of_submitted_value(self, monkeypatch):
        monkeypatch.setenv("DAIV_WEB_SEARCH_SEARXNG_URL", "http://searxng:8080/prefix/search")
        form = self.form(
            {"web_search_engine": "searxng", "web_search_searxng_url": "https://ignored.example.com/search"},
            env_locked_fields={"web_search_searxng_url"},
        )
        assert form.is_valid(), form.errors
        assert form.cleaned_data["web_search_searxng_url"] == "http://searxng:8080/prefix/search"
        assert form["web_search_searxng_url"].field.disabled


@pytest.mark.django_db
class TestSiteConfigurationNumericWidgets:
    def test_model_validator_bounds_reach_the_numeric_widgets(self):
        form = SiteConfigurationForm(instance=SiteConfiguration.objects.get_instance())
        timeout = form.fields["web_search_searxng_timeout_seconds"].widget
        assert timeout.attrs["min"] == 1
        assert timeout.attrs["max"] == 120
        assert form.fields["agent_recursion_limit"].widget.attrs["min"] == 1

    def test_stricter_widget_bounds_and_unrelated_attributes_are_preserved(self, monkeypatch):
        field = SiteConfigurationForm.base_fields["web_search_searxng_timeout_seconds"]
        monkeypatch.setattr(field.widget, "attrs", {"min": "2", "max": "60", "data-bound": "custom"})
        form = SiteConfigurationForm(instance=SiteConfiguration.objects.get_instance())
        attrs = form.fields["web_search_searxng_timeout_seconds"].widget.attrs
        assert attrs["min"] == "2"
        assert attrs["max"] == "60"
        assert attrs["data-bound"] == "custom"


@pytest.mark.django_db
class TestSandboxBrowserFields:
    def _form(self, **data):
        return self._sandbox_form(data={"sandbox_timeout": "600", **data})

    def _sandbox_form(self, **kwargs):
        return SiteConfigurationForm(
            instance=SiteConfiguration.objects.get_instance(),
            group=SiteConfiguration.get_group_by_key("sandbox"),
            **{"env_locked_fields": set(), "field_defaults": {}, **kwargs},
        )

    def test_the_sandbox_group_offers_the_browser_switch_and_limits(self):
        form = self._form()
        assert {"sandbox_browser_enabled", "sandbox_browser_memory_bytes", "sandbox_browser_cpus"} <= set(form.fields)

    @pytest.mark.parametrize(
        ("field", "value"), [("sandbox_browser_memory_bytes", "268435455"), ("sandbox_browser_cpus", "0.2")]
    )
    def test_limits_below_the_minimum_are_rejected(self, field, value):
        form = self._form(**{field: value})
        assert not form.is_valid()
        assert field in form.errors

    def test_limits_at_the_minimum_are_accepted(self):
        form = self._form(sandbox_browser_memory_bytes="268435456", sandbox_browser_cpus="0.25")
        assert form.is_valid(), form.errors

    @staticmethod
    def _rendered(form) -> dict[str, str]:
        """What a browser posts back for the memory field, as the page shows it."""
        soup = BeautifulSoup(str(form["sandbox_browser_memory_bytes"]), "html.parser")
        number, unit = soup.find("input"), soup.find("select")
        return {number["name"]: number["value"], unit["name"]: unit.select_one("option[selected]")["value"]}

    @pytest.mark.parametrize(
        ("number", "unit", "stored"), [("512", "MiB", 512 * 2**20), ("2", "GiB", 2 * 2**30), ("", "GiB", None)]
    )
    def test_browser_memory_is_typed_in_a_unit_and_stored_in_bytes(self, number, unit, stored):
        form = self._form(sandbox_browser_memory_bytes=number, sandbox_browser_memory_bytes_unit=unit)

        assert form.is_valid(), form.errors
        assert form.save().sandbox_browser_memory_bytes == stored

    @pytest.mark.parametrize(
        ("stored", "number", "unit"),
        [
            (2**30, "1", "GiB"),
            (1536 * 2**20, "1536", "MiB"),
            (10**9, "1000000000", "bytes"),
            (2**30 + 1, "1073741825", "bytes"),
        ],
    )
    def test_an_unrelated_save_keeps_the_stored_browser_memory(self, stored, number, unit):
        instance = SiteConfiguration.objects.get_instance()
        instance.sandbox_browser_memory_bytes = stored
        instance.save()

        shown = self._rendered(self._sandbox_form())
        form = self._form(sandbox_browser_cpus="2", **shown)

        assert shown == {"sandbox_browser_memory_bytes": number, "sandbox_browser_memory_bytes_unit": unit}
        assert form.is_valid(), form.errors
        assert "sandbox_browser_memory_bytes" not in form.changed_data
        form.save()
        assert SiteConfiguration.objects.get(pk=instance.pk).sandbox_browser_memory_bytes == stored

    def test_an_unset_browser_memory_shows_its_default_as_a_placeholder(self):
        form = self._sandbox_form(field_defaults={"sandbox_browser_memory_bytes": str(2**30)})
        soup = BeautifulSoup(str(form["sandbox_browser_memory_bytes"]), "html.parser")

        assert (soup.input["value"], soup.input["placeholder"]) == ("", "1")
        assert soup.select_one("option[selected]")["value"] == "GiB"

    def test_a_rejected_browser_memory_is_shown_as_typed(self):
        typed = {"sandbox_browser_memory_bytes": "255", "sandbox_browser_memory_bytes_unit": "MiB"}
        form = self._form(**typed)

        assert form.errors["sandbox_browser_memory_bytes"] == ["Enter at least 256 MiB."]
        assert self._rendered(form) == typed

    def test_an_unknown_memory_unit_is_rejected(self):
        form = self._form(sandbox_browser_memory_bytes="1", sandbox_browser_memory_bytes_unit="TiB")

        assert form.errors["sandbox_browser_memory_bytes"] == ["Choose MiB or GiB."]

    def test_an_environment_variable_locks_the_browser_memory_and_its_unit(self, monkeypatch):
        monkeypatch.setenv("DAIV_SANDBOX_BROWSER_MEMORY_BYTES", str(2**31))
        form = self._sandbox_form(env_locked_fields={"sandbox_browser_memory_bytes"})
        soup = BeautifulSoup(str(form["sandbox_browser_memory_bytes"]), "html.parser")

        assert self._rendered(form) == {"sandbox_browser_memory_bytes": "2", "sandbox_browser_memory_bytes_unit": "GiB"}
        assert soup.input.has_attr("disabled") and soup.select_one("select").has_attr("disabled")


def _internal_networks_form(data=None, **kwargs):
    group = next(group for group in SiteConfiguration.get_field_groups() if group.key == "internal_networks")
    kwargs.setdefault("env_locked_fields", set())
    return SiteConfigurationForm(
        data=data, instance=SiteConfiguration.objects.get_instance(), field_defaults={}, group=group, **kwargs
    )


@pytest.mark.django_db
def test_site_form_stores_one_network_per_line():
    form = _internal_networks_form({
        "allowed_internal_networks": " 10.20.0.0/16\n\n192.168.40.7\nFD00::/8 \n::ffff:10.30.0.0/112"
    })

    assert form.is_valid(), form.errors
    form.save()
    assert SiteConfiguration.objects.get_instance().allowed_internal_networks == (
        "10.20.0.0/16\n192.168.40.7/32\nfd00::/8\n10.30.0.0/16"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("bad", ["10.0.0.1/8", "intranet", "10.0.0.0/33"])
def test_site_form_refuses_a_line_that_is_not_a_network(bad):
    form = _internal_networks_form({"allowed_internal_networks": f"10.20.0.0/16\n{bad}"})

    assert not form.is_valid()
    assert form.errors["allowed_internal_networks"] == [
        f"\u201c{bad}\u201d is not a network in CIDR notation, such as 10.20.0.0/16."
    ]


@pytest.mark.django_db
def test_site_form_stores_no_networks_as_unset():
    config = SiteConfiguration.objects.get_instance()
    config.allowed_internal_networks = "10.20.0.0/16"
    config.save()

    form = _internal_networks_form({"allowed_internal_networks": " \n"})

    assert form.is_valid(), form.errors
    form.save()
    assert SiteConfiguration.objects.get_instance().allowed_internal_networks is None


@pytest.mark.django_db
def test_site_form_shows_networks_the_environment_locks_one_per_line(monkeypatch):
    monkeypatch.setenv("DAIV_ALLOWED_INTERNAL_NETWORKS", '["10.20.0.0/16", "fd00::/8"]')

    form = _internal_networks_form(env_locked_fields={"allowed_internal_networks"})

    assert form.fields["allowed_internal_networks"].disabled
    assert form["allowed_internal_networks"].value() == "10.20.0.0/16\nfd00::/8"


@pytest.mark.django_db
@pytest.mark.parametrize(("value", "valid"), [("Europe/Berlin", True), ("", True), ("Mars/Olympus", False)])
def test_site_form_takes_an_iana_time_zone(value, valid):
    cfg = SiteConfiguration.objects.get_instance()
    form = SiteConfigurationForm(instance=cfg, env_locked_fields=set(), field_defaults={}, data={"time_zone": value})
    form.is_valid()
    assert ("time_zone" not in form.errors) is valid


@pytest.mark.django_db
def test_site_form_suggests_every_time_zone_and_shows_the_default():
    cfg = SiteConfiguration.objects.get_instance()
    form = SiteConfigurationForm(
        instance=cfg, env_locked_fields=set(), field_defaults={"time_zone": "Europe/Lisbon"}, data=None
    )

    rendered = str(form["time_zone"])

    assert 'list="id_time_zone_options"' in rendered
    assert 'placeholder="Europe/Lisbon"' in rendered
    assert '<datalist id="id_time_zone_options">' in rendered
    assert '<option value="Europe/Berlin"></option>' in rendered


@pytest.mark.django_db
@pytest.mark.parametrize("stored", [None, "xx"])
def test_site_form_shows_english_while_no_shipped_language_is_saved(stored):
    cfg = SiteConfiguration.objects.get_instance()
    cfg.language = stored
    form = SiteConfigurationForm(instance=cfg, env_locked_fields=set(), field_defaults={}, data=None)

    assert form["language"].value() == "en"
    assert [value for value, _label in form.fields["language"].choices] == ["en", "pt"]


@pytest.mark.django_db
def test_a_portuguese_reader_reads_the_default_choice_in_portuguese():
    cfg = SiteConfiguration.objects.get_instance()

    with catalog({"Default (%(value)s)": "Predefinição (%(value)s)"}, code="pt"):
        form = SiteConfigurationForm(
            instance=cfg, env_locked_fields=set(), field_defaults={"web_search_engine": "DuckDuckGo"}, data=None
        )

    assert form.fields["web_search_engine"].choices[0] == ("", "Predefinição (DuckDuckGo)")
