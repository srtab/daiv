import logging

from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect
from django.utils import translation
from django.utils.translation import gettext as _

from allauth.account.adapter import DefaultAccountAdapter, get_adapter
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse, SignupClosedException
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.models import SocialApp

from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings
from core.site_settings import site_settings

logger = logging.getLogger(__name__)


class AccountAdapter(DefaultAccountAdapter):
    MFA_AUTHENTICATE_STAGE = "allauth.mfa.stages.AuthenticateStage"

    def is_open_for_signup(self, request):
        """Disable standard email/password signup. Users are created by admins."""
        return False

    def get_login_stages(self):
        """
        Drop allauth's MFA authenticate stage.

        Passkeys here are an alternative way to sign in, not a second factor
        (``MFA_SUPPORTED_TYPES`` is webauthn-only). Keeping the stage would send every
        passkey owner who signed in by email code or OAuth to the passkey prompt, so
        losing the device would lock the account out of every other login method.
        """
        return [stage for stage in super().get_login_stages() if stage != self.MFA_AUTHENTICATE_STAGE]

    def pre_login(self, request, user, **kwargs):
        """Refuse a service account in every sign-in flow: it authenticates only with its API keys."""
        if getattr(user, "is_service_account", False):
            from allauth.account.internal.stagekit import clear_login

            clear_login(request)
            logger.warning("Refused sign-in for service account pk=%s", user.pk)
            messages.error(request, _("This account can't sign in."))
            return redirect("account_login")
        return super().pre_login(request, user, **kwargs)

    def respond_user_inactive(self, request, user):
        """Return to the sign-in page: DAIV has none of allauth's page for a deactivated user."""
        logger.warning("Refused sign-in for deactivated user pk=%s", user.pk)
        messages.error(request, _("Your account is deactivated. Ask an admin to activate it."))
        return redirect("account_login")

    def get_reauthentication_methods(self, user):
        """Offer everyone signed in a code emailed to their account's address, and to no other: allauth sends one to
        each verified ``EmailAddress``, and an account an admin created has none."""
        if user.is_authenticated:
            self._ensure_verified_email(user)
        return super().get_reauthentication_methods(user)

    def is_reauthentication_required(self, *, app, **kwargs):
        """Forget the request an earlier confirmation suspended: allauth would replay it, though the user cancelled."""
        from allauth.account.internal.flows.reauthentication import STATE_SESSION_KEY

        self.request.session.pop(STATE_SESSION_KEY, None)
        return super().is_reauthentication_required(app=app, **kwargs)

    def _ensure_verified_email(self, user):
        """Trust ``user.email`` as sign-in by code already does, unless the git platform reported it unconfirmed. An
        account that had the address before loses it."""
        user.forget_other_addresses()
        email = user.email.lower()
        if EmailAddress.objects.filter(user=user, email=email).exists():
            return
        with transaction.atomic():
            EmailAddress.objects.filter(email=email, verified=True).delete()
            EmailAddress.objects.get_or_create(user=user, email=email, defaults={"verified": True, "primary": True})

    def send_mail(self, template_prefix, email, context):
        """Write the email in its reader's language: ``context["user"]``'s, else that of the user confirming access
        or signing in, else the instance default. A sign-in code the mail server refuses is only logged: an error
        would tell which addresses have an account."""
        from accounts.models import User

        reader = context.get("user") or (
            context["request"].user if context.get("reauthentication") else User.objects.by_email(email)
        )
        language = reader.reader_language if reader is not None else site_settings.reader_language()
        try:
            with translation.override(language):
                super().send_mail(template_prefix, email, context)
        except OSError:
            if template_prefix != "account/email/login_code" or context["reauthentication"]:
                raise
            logger.exception("Failed to email a sign-in code to user pk=%s", reader and reader.pk)

    def send_notification_mail(self, template_prefix, user, context=None, email=None):
        """
        Add ``user`` to the template context and never let a failed send break the
        operation that triggered the notification.

        DAIV styling comes from the template overrides under ``templates/mfa/email/``
        and ``templates/socialaccount/email/``, which allauth's ``render_mail`` picks up
        on its own; the base implementation still honours ``ACCOUNT_EMAIL_NOTIFICATIONS``.
        """
        try:
            super().send_notification_mail(template_prefix, user, {"user": user, **(context or {})}, email)
        except Exception:
            logger.exception("Failed to send '%s' notification to user pk=%s", template_prefix, user.pk)


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    def pre_social_login(self, request, sociallogin):
        """Refuse a deactivated user before allauth links the platform account to them."""
        if not sociallogin.user.is_active:
            raise ImmediateHttpResponse(get_adapter().respond_user_inactive(request, sociallogin.user))

    def authenticate_by_email(self, sociallogin):
        """Match only the address on a user's account. allauth prefers any verified ``EmailAddress``, which may be one
        an admin has since given to someone else."""
        from accounts.models import User

        for address in sociallogin.email_addresses:
            if (
                address.verified
                and self.can_authenticate_by_email(sociallogin, address.email)
                and (user := User.objects.by_email(address.email))
            ):
                return user, address.email
        return None

    def save_user(self, request, sociallogin, form=None):
        """
        Assign admin role to the first user created via social login (bootstrapping).

        Uses the absence of any admin user as the trigger rather than the absence of any user,
        so that concurrent first logins result in multiple admins (safe) rather than zero admins.
        """
        from accounts.models import Role, User

        # Recheck at the persistence boundary too: a pending signup form must
        # never turn an existing email into permission to create another user.
        if not self.is_open_for_signup(request, sociallogin):
            raise SignupClosedException()
        user = super().save_user(request, sociallogin, form)
        user.forget_other_addresses()
        if not User.objects.filter(role=Role.ADMIN).exists():
            user.role = Role.ADMIN
            try:
                user.save(update_fields=["role"])
            except Exception:
                logger.exception(
                    "Failed to assign admin role to first user (pk=%s). "
                    "Manually set this user's role to 'admin' in the database.",
                    user.pk,
                )
                raise
            logger.info("Bootstrapping: assigned admin role to first user %s (pk=%s)", user.email, user.pk)
        return user

    def list_apps(self, request, provider=None, client_id=None):
        if not site_settings.auth_login_enabled:
            logger.debug("OAuth login disabled (auth_login_enabled is off)")
            return []

        platform = codebase_settings.CLIENT
        if provider and provider != platform.value:
            return []

        client_id_value = site_settings.auth_client_id
        secret = site_settings.auth_client_secret

        if not client_id_value and not secret:
            return []

        secret_value = secret.get_secret_value() if hasattr(secret, "get_secret_value") else secret
        if not client_id_value or not secret_value:
            logger.warning(
                "Partial OAuth config for %s: client_id %s, secret %s. Set both or neither.",
                platform.value,
                "set" if client_id_value else "missing",
                "set" if secret_value else "missing",
            )
            return []

        if client_id and client_id != client_id_value:
            return []

        app_settings: dict[str, str] = {}
        if platform == GitPlatform.GITLAB:
            app_settings = {
                "gitlab_url": site_settings.auth_gitlab_url,
                "gitlab_server_url": site_settings.auth_gitlab_server_url or "",
            }

        return [
            SocialApp(
                provider=platform.value,
                name=f"{platform.value.capitalize()} (SiteConfiguration)",
                client_id=client_id_value,
                secret=secret_value,
                settings=app_settings,
            )
        ]

    def is_open_for_signup(self, request, sociallogin):
        """
        Permit new account creation only for first-user bootstrap or open signup.

        Existing accounts authenticate earlier via provider UID or verified email.
        An existing email is never permission to create a different local account.
        """
        from accounts.models import User

        email = sociallogin.user.email
        provider = getattr(sociallogin.account, "provider", "unknown") if sociallogin.account else "unknown"
        if not email:
            logger.warning("Social signup denied: no email provided by %s provider", provider)
            return False
        if not User.objects.exists():
            logger.info("Bootstrapping: allowing first social signup for %s via %s", email, provider)
            return True
        if site_settings.auth_signup_open:
            logger.info("Social signup allowed (open signup) for %s via %s", email, provider)
            return True
        logger.info("Social signup denied (registration closed) via %s", provider)
        return False
