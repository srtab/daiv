import base64
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlparse

from django.test import Client
from django.urls import reverse

import pytest
from asgiref.sync import async_to_sync
from mcp.client.auth.utils import validate_authorization_response_iss, validate_metadata_issuer
from mcp.shared.auth import OAuthMetadata
from mcp_api.auth import DjangoTokenVerifier
from mcp_api.server import mcp
from oauth2_provider.models import AccessToken, Application, RefreshToken

REDIRECT_URI = "http://localhost:8080/callback"


@pytest.fixture
def mcp_app(db):
    return Application.objects.create(
        name="MCP Client",
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=REDIRECT_URI,
    )


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _authorize(client: Client, app: Application, challenge: str, method: str, *, allow: bool = True):
    data = {
        "client_id": app.client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "mcp",
        "state": "st",
        "code_challenge": challenge,
        "code_challenge_method": method,
    }
    if allow:
        data["allow"] = "Authorize"
    return client.post(reverse("oauth2_provider:authorize"), data)


def _metadata() -> OAuthMetadata:
    return OAuthMetadata.model_validate(Client().get(reverse("oauth_metadata")).json())


def _callback_params(response) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(response["Location"]).query).items()}


def _exchange(app: Application, code: str, verifier: str) -> dict:
    response = Client().post(
        reverse("oauth2_provider:token"),
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_id": app.client_id,
            "redirect_uri": REDIRECT_URI,
        },
    )
    assert response.status_code == 200, response.content
    return json.loads(response.content)


def test_consent_page_refuses_to_be_framed(member_client, mcp_app):
    response = member_client.get(
        reverse("oauth2_provider:authorize"),
        {
            "client_id": mcp_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "mcp",
            "code_challenge": _s256("v" * 43),
            "code_challenge_method": "S256",
        },
    )

    assert response.status_code == 200
    assert response["X-Frame-Options"] == "DENY"


def test_plain_pkce_is_rejected(member_client, mcp_app):
    response = _authorize(member_client, mcp_app, "v" * 43, "plain")

    assert _callback_params(response)["error"] == "invalid_request"


def test_mcp_sdk_accepts_the_issuer_of_the_authorization_response(member_client, mcp_app):
    response = _authorize(member_client, mcp_app, _s256("v" * 43), "S256")

    validate_authorization_response_iss(_callback_params(response).get("iss"), _metadata())


def test_metadata_issuer_is_the_authorization_server_the_mcp_endpoint_names():
    validate_metadata_issuer(_metadata(), str(mcp.settings.auth.issuer_url))


def test_denied_consent_redirect_carries_the_issuer(member_client, mcp_app):
    params = _callback_params(_authorize(member_client, mcp_app, _s256("v" * 43), "S256", allow=False))

    assert params["error"] == "access_denied"
    validate_authorization_response_iss(params.get("iss"), _metadata())


def test_login_required_redirect_carries_the_issuer(mcp_app):
    response = Client().get(
        reverse("oauth2_provider:authorize"),
        {
            "client_id": mcp_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "mcp",
            "prompt": "none",
            "code_challenge": _s256("v" * 43),
            "code_challenge_method": "S256",
        },
    )

    params = _callback_params(response)
    assert params["error"] == "login_required"
    validate_authorization_response_iss(params.get("iss"), _metadata())


def test_issued_tokens_are_not_stored_in_plaintext_and_still_authenticate(member_client, mcp_app):
    verifier = secrets.token_urlsafe(48)
    code = _callback_params(_authorize(member_client, mcp_app, _s256(verifier), "S256"))["code"]

    tokens = _exchange(mcp_app, code, verifier)

    assert AccessToken.objects.get(application=mcp_app).token == ""
    assert RefreshToken.objects.get(application=mcp_app).token == ""
    assert async_to_sync(DjangoTokenVerifier().verify_token)(tokens["access_token"]) is not None


def test_issued_refresh_token_can_be_redeemed(member_client, mcp_app):
    verifier = secrets.token_urlsafe(48)
    code = _callback_params(_authorize(member_client, mcp_app, _s256(verifier), "S256"))["code"]
    tokens = _exchange(mcp_app, code, verifier)

    response = Client().post(
        reverse("oauth2_provider:token"),
        {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": mcp_app.client_id},
    )

    assert response.status_code == 200, response.content


def test_password_grant_is_rejected(member_user):
    app = Application.objects.create(
        name="Password client",
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_PASSWORD,
        user=member_user,
    )

    response = Client().post(
        reverse("oauth2_provider:token"),
        {
            "grant_type": "password",
            "username": member_user.username,
            "password": "testpass123",
            "client_id": app.client_id,
            "scope": "mcp",
        },
    )

    assert response.status_code == 400
    assert not AccessToken.objects.filter(application=app).exists()
