from django.core.cache import cache
from django.test import Client
from django.urls import reverse

import pytest


@pytest.mark.parametrize(
    ("name", "status"),
    [("oauth2_provider:authorize", 302), ("oauth2_provider:token", 405), ("oauth2_provider:revoke-token", 405)],
)
@pytest.mark.django_db
def test_oauth_routes_daiv_uses_are_mounted(name, status):
    assert Client().get(reverse(name)).status_code == status


@pytest.mark.parametrize(
    "path",
    [
        "/oauth/applications/",
        "/oauth/applications/register/",
        "/oauth/authorized_tokens/",
        "/oauth/introspect/",
        "/oauth/device-authorization/",
        "/oauth/device/",
        "/oauth/register/",
        "/oauth/.well-known/oauth-authorization-server",
    ],
)
def test_unused_oauth_routes_are_not_mounted(member_client, path):
    assert member_client.get(path).status_code == 404


@pytest.mark.django_db
def test_pages_refuse_to_be_framed():
    assert Client().get(reverse("account_login"))["X-Frame-Options"] == "DENY"


@pytest.mark.django_db
def test_login_code_rate_limit_counts_each_client_behind_the_proxy_apart():
    cache.clear()

    def request_code(i: int, proxy_saw: str):
        return Client().post(
            reverse("account_request_login_code"),
            {"email": f"user{i}@example.com"},
            HTTP_X_FORWARDED_FOR=f"10.0.0.{i}, {proxy_saw}",
        )

    for i in range(20):
        assert request_code(i, "203.0.113.1").status_code == 302

    assert request_code(20, "203.0.113.1").context["form"].has_error("email", "too_many_login_attempts")
    assert request_code(21, "203.0.113.2").status_code == 302
