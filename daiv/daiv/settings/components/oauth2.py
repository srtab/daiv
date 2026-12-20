from django.utils.translation import gettext_lazy

from core.conf import settings as core_settings

# ---------------------------------------------------------------------------
# django-oauth-toolkit
# ---------------------------------------------------------------------------

OAUTH2_PROVIDER = {
    "PKCE_REQUIRED": True,
    "ALLOWED_REDIRECT_URI_SCHEMES": ["http", "https"],
    "SCOPES": {"mcp": gettext_lazy("Access MCP tools")},
    "DEFAULT_SCOPES": ["mcp"],
    "ACCESS_TOKEN_EXPIRE_SECONDS": 3600,
    "REFRESH_TOKEN_EXPIRE_SECONDS": 86400,
    "ROTATE_REFRESH_TOKEN": True,
    "OAUTH2_BACKEND_CLASS": "oauth2_provider.oauth2_backends.OAuthLibCore",
    "OIDC_ENABLED": False,
    # The issuer the MCP endpoint names, so metadata and the authorization response's `iss` match it whatever the Host.
    "OIDC_ISS_ENDPOINT": str(core_settings.EXTERNAL_URL).rstrip("/"),
    "COMPLIANT_BCP_RFC9700_IMPLICIT_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PASSWORD_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PKCE_METHOD": True,
    "COMPLIANT_BCP_RFC9700_ACCESS_TOKEN_TRANSPORT": True,
    "COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS": True,
    "COMPLIANT_BCP_RFC9700_TOKEN_STORAGE": True,
    "COMPLIANT_BCP_RFC9700_REDIRECT_URI_MATCHING": True,
    "COMPLIANT_BCP_RFC9700_PKCE_REQUIRED": True,
    # True fails `check --deploy` while http redirects are allowed, and native MCP clients use http loopback (RFC 8252).
    "COMPLIANT_BCP_RFC9700_REDIRECT_URI_SCHEME": False,
    # True fails `check --deploy` without REFRESH_TOKEN_REUSE_PROTECTION, which logs a client out when two of its
    # requests refresh the same token at once.
    "COMPLIANT_BCP_RFC9700_REFRESH_TOKEN": False,
}
