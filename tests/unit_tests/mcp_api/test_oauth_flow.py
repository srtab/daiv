from urllib.parse import parse_qs, urlparse

from django.test import Client
from django.urls import reverse

from asgiref.sync import async_to_sync
from mcp.client.auth.oauth2 import PKCEParameters
from mcp.client.auth.utils import validate_authorization_response_iss, validate_metadata_issuer
from mcp.shared.auth import OAuthMetadata
from mcp_api.auth import DjangoTokenVerifier
from mcp_api.server import mcp
from oauth2_provider.models import AccessToken, Application, RefreshToken


def _authorize_params(app: Application, pkce: PKCEParameters, **extra) -> dict[str, str]:
    return {
        "client_id": app.client_id,
        "redirect_uri": app.redirect_uris,
        "response_type": "code",
        "scope": "mcp",
        "state": "st",
        "code_challenge": pkce.code_challenge,
        "code_challenge_method": "S256",
        **extra,
    }


def _authorize(client: Client, app: Application, pkce: PKCEParameters, **extra):
    return client.post(reverse("oauth2_provider:authorize"), _authorize_params(app, pkce, allow="Authorize", **extra))


def _metadata() -> OAuthMetadata:
    return OAuthMetadata.model_validate(Client().get(reverse("oauth_metadata")).json())


def _callback_params(response) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(response["Location"]).query).items()}


def _issue_tokens(client: Client, app: Application) -> dict:
    pkce = PKCEParameters.generate()
    code = _callback_params(_authorize(client, app, pkce))["code"]
    response = Client().post(
        reverse("oauth2_provider:token"),
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": pkce.code_verifier,
            "client_id": app.client_id,
            "redirect_uri": app.redirect_uris,
        },
    )
    assert response.status_code == 200, response.content
    return response.json()


def test_consent_page_refuses_to_be_framed(member_client, oauth_app):
    response = member_client.get(
        reverse("oauth2_provider:authorize"), _authorize_params(oauth_app, PKCEParameters.generate())
    )

    assert response.status_code == 200
    assert response["X-Frame-Options"] == "DENY"


def test_plain_pkce_is_rejected(member_client, oauth_app):
    pkce = PKCEParameters.generate()
    response = _authorize(member_client, oauth_app, pkce, code_challenge_method="plain")

    assert _callback_params(response)["error"] == "invalid_request"


def test_mcp_sdk_accepts_the_issuer_of_the_authorization_response(member_client, oauth_app):
    response = _authorize(member_client, oauth_app, PKCEParameters.generate())

    validate_authorization_response_iss(_callback_params(response).get("iss"), _metadata())


def test_metadata_issuer_is_the_authorization_server_the_mcp_endpoint_names():
    validate_metadata_issuer(_metadata(), str(mcp.settings.auth.issuer_url))


def test_denied_consent_redirect_carries_the_issuer(member_client, oauth_app):
    data = _authorize_params(oauth_app, PKCEParameters.generate())
    params = _callback_params(member_client.post(reverse("oauth2_provider:authorize"), data))

    assert params["error"] == "access_denied"
    validate_authorization_response_iss(params.get("iss"), _metadata())


def test_login_required_redirect_carries_the_issuer(oauth_app):
    data = _authorize_params(oauth_app, PKCEParameters.generate(), prompt="none")
    params = _callback_params(Client().get(reverse("oauth2_provider:authorize"), data))

    assert params["error"] == "login_required"
    validate_authorization_response_iss(params.get("iss"), _metadata())


def test_issued_tokens_are_not_stored_in_plaintext_and_still_authenticate(member_client, oauth_app):
    tokens = _issue_tokens(member_client, oauth_app)

    assert AccessToken.objects.get(application=oauth_app).token == ""
    assert RefreshToken.objects.get(application=oauth_app).token == ""
    assert async_to_sync(DjangoTokenVerifier().verify_token)(tokens["access_token"]) is not None


def test_issued_refresh_token_can_be_redeemed(member_client, oauth_app):
    tokens = _issue_tokens(member_client, oauth_app)

    response = Client().post(
        reverse("oauth2_provider:token"),
        {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": oauth_app.client_id},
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
