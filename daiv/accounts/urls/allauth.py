from django.urls import include, path
from django.views.generic import RedirectView

from allauth.account import views as account_views
from allauth.socialaccount import views as socialaccount_views
from allauth.urls import build_provider_urlpatterns

from accounts.socialaccount import oauth2_callback, oauth2_login
from accounts.views import (
    AddPasskeyView,
    ConfirmLoginCodeView,
    ConfirmReauthenticationCodeView,
    LoginView,
    RequestLoginCodeView,
    RequestReauthenticationCodeView,
)

urlpatterns = [
    # Custom GitLab OAuth adapter must come before auto-discovered provider
    # URLs so it takes precedence.  This lets us use a Docker-internal URL for
    # server-side token exchange while keeping the browser-facing authorize URL
    # unchanged.
    path("gitlab/login/", oauth2_login, name="gitlab_login"),
    path("gitlab/login/callback/", oauth2_callback, name="gitlab_callback"),
    # Account views (login, logout, login-by-code only — no signup, password,
    # or email management routes).
    # Stub so allauth's login view can reverse("account_signup") without error;
    # actual signup is disabled — visitors land back on the login page.
    path("signup/", RedirectView.as_view(pattern_name="account_login", permanent=False), name="account_signup"),
    path("login/", LoginView.as_view(), name="account_login"),
    path("logout/", account_views.logout, name="account_logout"),
    path("login/code/", RequestLoginCodeView.as_view(), name="account_request_login_code"),
    path("login/code/confirm/", ConfirmLoginCodeView.as_view(), name="account_confirm_login_code"),
    # Required by allauth's reauthentication middleware before managing passkeys: it sends a user
    # with a password to the first, and one with only a verified email to the code routes.
    path("reauthenticate/", account_views.reauthenticate, name="account_reauthenticate"),
    path(
        "reauthenticate/code/", RequestReauthenticationCodeView.as_view(), name="account_request_reauthentication_code"
    ),
    path(
        "reauthenticate/code/confirm/",
        ConfirmReauthenticationCodeView.as_view(),
        name="account_confirm_reauthentication_code",
    ),
    # MFA / passkeys (WebAuthn). The whole of allauth.mfa.urls is mounted: adding
    # allauth.mfa to INSTALLED_APPS inserts AuthenticateStage into the login
    # pipeline, which reverses mfa_authenticate for any passkey owner signing in by
    # another method, and the reauthentication middleware reverses mfa_reauthenticate.
    # The redirect shadows allauth's mfa_index view (both resolve /accounts/mfa/, so
    # reverse() is unaffected) to send allauth's post-add redirect at the passkey list.
    path(
        "mfa/",
        include([
            path("", RedirectView.as_view(pattern_name="mfa_list_webauthn", permanent=False), name="mfa_index"),
            path("webauthn/add/", AddPasskeyView.as_view(), name="mfa_add_webauthn"),
            path("", include("allauth.mfa.urls")),
        ]),
    ),
    # Social account views required by the OAuth flow.
    path("3rdparty/login/cancelled/", socialaccount_views.login_cancelled, name="socialaccount_login_cancelled"),
    path("3rdparty/login/error/", socialaccount_views.login_error, name="socialaccount_login_error"),
    path("3rdparty/signup/", socialaccount_views.signup, name="socialaccount_signup"),
    # Auto-discovered OAuth provider URLs (GitHub, GitLab, etc.).
    *build_provider_urlpatterns(),
]
