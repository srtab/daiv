from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

import pytest

from core.models import Provider, ProviderFailureKind
from tests.unit_tests.conftest import choose_language

SETTINGS_URL = reverse("site_configuration", kwargs={"group_key": "providers"})


def _mark(slug, kind, when=None, model="gpt-x"):
    when = when or timezone.now()
    Provider.objects.filter(slug=slug).update(
        failure_kind=kind, failure_model=model, last_failed_at=when, failing_since=when, is_enabled=True
    )
    Provider.invalidate_cache()


@pytest.mark.django_db
def test_an_admin_sees_the_banner_with_a_link_to_provider_settings(admin_client):
    _mark("openrouter", ProviderFailureKind.OUT_OF_CREDITS, model="glm-5.2")

    html = admin_client.get(reverse("dashboard")).content.decode()

    assert 'role="alert"' in html
    assert "OpenRouter" in html
    assert "out of credits" in html
    assert "glm-5.2" in html
    assert SETTINGS_URL in html
    assert "Open provider settings" in html


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("kind", "fragment"),
    [
        (ProviderFailureKind.SPEND_LIMIT_REACHED, "has hit its spending limit"),
        (ProviderFailureKind.AUTH_FAILED, "has been rejecting DAIV's API key"),
    ],
)
def test_the_banner_describes_each_admin_kind(admin_client, kind, fragment):
    _mark("anthropic", kind)

    assert fragment in admin_client.get(reverse("dashboard")).content.decode()


@pytest.mark.django_db
def test_a_member_never_sees_the_banner(member_client):
    _mark("openrouter", ProviderFailureKind.OUT_OF_CREDITS)

    html = member_client.get(reverse("dashboard")).content.decode()

    assert "out of credits" not in html
    assert SETTINGS_URL not in html


@pytest.mark.django_db
def test_the_banner_is_gone_after_the_ttl(admin_client):
    _mark("openrouter", ProviderFailureKind.OUT_OF_CREDITS, when=timezone.now() - timedelta(hours=25))

    html = admin_client.get(reverse("dashboard")).content.decode()

    assert "out of credits" not in html
    assert "Open provider settings" not in html


@pytest.mark.django_db
def test_the_banner_escapes_the_provider_name_and_model(admin_client):
    Provider.objects.filter(slug="openrouter").update(display_name="<b>x</b>")
    _mark("openrouter", ProviderFailureKind.OUT_OF_CREDITS, model="<i>m</i>")

    html = admin_client.get(reverse("dashboard")).content.decode()

    assert "&lt;b&gt;x&lt;/b&gt;" in html
    assert "&lt;i&gt;m&lt;/i&gt;" in html
    assert "<b>x</b>" not in html


@pytest.mark.django_db
def test_an_unknown_kind_renders_no_line(admin_client):
    _mark("openrouter", ProviderFailureKind.OUT_OF_CREDITS)
    Provider.objects.filter(slug="openrouter").update(failure_kind="future_kind")
    Provider.invalidate_cache()

    assert "Runs that use it are failing" not in admin_client.get(reverse("dashboard")).content.decode()


@pytest.mark.django_db
def test_no_banner_without_a_marked_provider(admin_client):
    assert "Open provider settings" not in admin_client.get(reverse("dashboard")).content.decode()


@pytest.mark.django_db
def test_a_portuguese_admin_reads_since_when_day_first_with_the_zone(admin_user, admin_client):
    choose_language(admin_user, "pt")
    when = timezone.now() - timedelta(hours=2)
    _mark("openrouter", ProviderFailureKind.OUT_OF_CREDITS, when=when)

    html = admin_client.get(reverse("dashboard")).content.decode()

    local = timezone.localtime(when)
    assert f"{local:%d/%m, %H:%M} {local.tzname()}" in html
