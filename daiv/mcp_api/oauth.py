from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.http import HttpRequest, JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_GET

from oauth2_provider.settings import oauth2_settings
from oauth2_provider.views import AuthorizationView as BaseAuthorizationView


class AuthorizationView(BaseAuthorizationView):
    """
    Adds the RFC 9207 ``iss`` parameter to every redirect back to the client.

    django-oauth-toolkit adds it to successful responses only; error responses need it too, because the metadata
    advertises it and clients then reject any authorization response without it.
    """

    def redirect(self, redirect_to, application):
        if not oauth2_settings.COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS:
            return super().redirect(redirect_to, application)
        issuer = oauth2_settings.oauth2_authorization_server_issuer(self.request)
        parts = urlsplit(redirect_to)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "iss"]
        query.append(("iss", issuer))
        return super().redirect(urlunsplit(parts._replace(query=urlencode(query))), application)


@require_GET
def oauth_metadata(request: HttpRequest) -> JsonResponse:
    """
    OAuth 2.0 Authorization Server Metadata (RFC 8414).

    Returns the metadata document so MCP clients (e.g. Claude Code) can discover
    the authorization, token, registration, and revocation endpoints.
    """
    return JsonResponse({
        "issuer": oauth2_settings.oauth2_authorization_server_issuer(request),
        "authorization_endpoint": request.build_absolute_uri(reverse("oauth2_provider:authorize")),
        "token_endpoint": request.build_absolute_uri(reverse("oauth2_provider:token")),
        "registration_endpoint": request.build_absolute_uri(reverse("api:oauth_register")),
        "revocation_endpoint": request.build_absolute_uri(reverse("oauth2_provider:revoke-token")),
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "authorization_response_iss_parameter_supported": oauth2_settings.COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS,
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "scopes_supported": ["mcp"],
    })
