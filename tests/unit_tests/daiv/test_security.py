from django.test import Client
from django.urls import reverse

import pytest
from allauth.core.internal.httpkit import get_client_ip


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


def test_login_rate_limits_key_on_the_client_the_proxy_saw(rf):
    request = rf.get("/", HTTP_X_FORWARDED_FOR="198.51.100.1, 203.0.113.9")

    assert get_client_ip(request) == "203.0.113.9"
