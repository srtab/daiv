import logging
from typing import TYPE_CHECKING

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.core.mail import mailers
from django.db import IntegrityError, transaction
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import translation
from django.utils.translation import gettext, gettext_lazy, ngettext
from django.views import View
from django.views.generic import CreateView, DeleteView, FormView, TemplateView, UpdateView

from allauth.account import views as account_views
from allauth.account.views._authentication_by_code import BaseConfirmAuthenticationCodeView
from allauth.mfa.webauthn.views import AddWebAuthnView
from django_filters.views import FilterView

from accounts.emails import send_welcome_email
from accounts.filters import APIKeyFilter, UserFilter
from accounts.forms import (
    APIKeyCreateForm,
    PreferencesForm,
    ServiceAccountAPIKeyCreateForm,
    ServiceAccountNameForm,
    UserCreateForm,
    UserUpdateForm,
)
from accounts.listing import APIKeyList
from accounts.models import APIKey, User
from accounts.subscribers import RepositorySubscribers
from codebase.base import normalize_repo_id
from codebase.models import ServiceAccountRepository
from core.mixins import AdminRequiredMixin, BreadcrumbMixin
from core.utils import safe_next

if TYPE_CHECKING:
    from accounts.managers import UserQuerySet

logger = logging.getLogger(__name__)


CODE_NOT_SENT = gettext_lazy(
    "DAIV couldn't send the code. Try again later, or ask an admin to check DAIV's email settings."
)

PICKER_USERS_LIMIT = 10
PICKER_USERS_MIN_QUERY = 2


def _excluded_ids(request) -> set[int]:
    """The user ids ``?exclude=`` lists, comma-separated; anything but a number is skipped."""
    return {int(part) for part in request.GET.get("exclude", "").split(",") if part.strip().isdecimal()}


class UserPickerView(LoginRequiredMixin, TemplateView):
    """HTMX fragment: up to ``PICKER_USERS_LIMIT`` active users matching ``?q=``.

    Excludes the requesting user and any ids passed in ``?exclude=`` (CSV), and service accounts with ``?people=1``.
    """

    template_name = "accounts/_user_picker_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        query = self.request.GET.get("q", "").strip()
        if len(query) < PICKER_USERS_MIN_QUERY:
            context["users"] = []
            return context

        exclude_ids = {self.request.user.pk, *_excluded_ids(self.request)}

        users = User.objects.people() if self.request.GET.get("people") == "1" else User.objects.all()
        context["users"] = (
            users
            .active_matching(query)
            .exclude(pk__in=exclude_ids)
            .only("pk", "username", "name", "email", "kind")[:PICKER_USERS_LIMIT]
        )
        return context


class ServiceAccountSubscriberPickerView(AdminRequiredMixin, TemplateView):
    """HTMX fragment: up to ``PICKER_USERS_LIMIT`` active people matching ``?q=`` (one character is enough) whom an
    admin may subscribe to ``?repo_id=`` on a service account's list, less the ids in ``?exclude=`` and its subscribers.
    A person who can't read the repository is listed greyed, with why. 404 for an account or repository not listed."""

    template_name = "accounts/_subscriber_picker_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        account = get_object_or_404(User.objects.service_accounts(), pk=self.kwargs["pk"])
        repo_id = normalize_repo_id(self.request.GET.get("repo_id", ""))
        row = get_object_or_404(ServiceAccountRepository.objects.listed_for(account), repo_id=repo_id)
        query = self.request.GET.get("q", "").strip()
        context["candidates"] = (
            RepositorySubscribers(row).candidates(query, exclude=_excluded_ids(self.request), limit=PICKER_USERS_LIMIT)
            if query
            else []
        )
        return context


class APIKeyListView(LoginRequiredMixin, FilterView):
    model = APIKey
    filterset_class = APIKeyFilter
    template_name = "accounts/api_keys.html"
    context_object_name = "api_keys"
    paginate_by = 25
    strict = False

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        is_admin = self.request.user.is_admin
        key_list = APIKeyList(self.filterset.qs)
        context.update(
            new_key=self.request.session.pop("new_api_key", None),
            is_admin=is_admin,
            scope=self.filterset.selected_scope,
            scope_counts=self.filterset.scope_counts() if is_admin else None,
            summary=key_list.summary(),
            key_rows=key_list.rows(context["api_keys"]),
        )
        return context


class APIKeyActions:
    """Creating and revoking a key, with the messages the page shows; the raw key waits in the session to be shown once.

    The API keys page and a service account's page share it, so both show the same messages.
    """

    def __init__(self, request):
        self.request = request

    def create(self, user: User, name: str, *, expires_at=None) -> None:
        try:
            key, prefix, hashed_key = APIKey.objects.key_generator.generate()
            APIKey.objects.create(user=user, name=name, prefix=prefix, hashed_key=hashed_key, expires_at=expires_at)
        except IntegrityError:
            messages.error(self.request, gettext("Failed to create API key due to a conflict. Please try again."))
            return
        except Exception:
            logger.exception("Unexpected error creating API key for user %s", user.pk)
            messages.error(self.request, gettext("An unexpected error occurred. Please try again."))
            return
        self.request.session["new_api_key"] = key
        messages.success(self.request, gettext("API key '%(name)s' created.") % {"name": name})

    def report_invalid(self, form) -> None:
        for error in form.errors.values():
            messages.error(self.request, error[0])

    def revoke(self, api_key: APIKey) -> None:
        if api_key.revoked:
            messages.info(self.request, gettext("API key '%(name)s' was already revoked.") % {"name": api_key.name})
            return
        api_key.revoke()
        messages.success(self.request, gettext("API key '%(name)s' revoked.") % {"name": api_key.name})


class APIKeyCreateView(LoginRequiredMixin, View):
    def post(self, request):
        form = APIKeyCreateForm(request.POST)
        actions = APIKeyActions(request)
        if form.is_valid():
            actions.create(request.user, form.cleaned_data["name"])
        else:
            actions.report_invalid(form)
        return redirect("api_keys")


class APIKeyRevokeView(LoginRequiredMixin, View):
    def post(self, request, pk):
        qs = APIKey.objects.all() if request.user.is_admin else APIKey.objects.filter(user=request.user)
        api_key = qs.filter(pk=pk).first()
        if api_key is None:
            messages.error(request, gettext("API key not found."))
        else:
            APIKeyActions(request).revoke(api_key)
        return redirect(safe_next(request, reverse("api_keys")))


class PreferencesView(LoginRequiredMixin, UpdateView):
    """A person's own settings. The success message is built in the language just saved, as the reloaded page is."""

    form_class = PreferencesForm
    template_name = "accounts/preferences.html"
    success_url = reverse_lazy("preferences")

    def get_object(self, queryset=None):
        return self.request.user

    def form_valid(self, form):
        response = super().form_valid(form)
        with translation.override(self.object.reader_language):
            messages.success(self.request, gettext("Preferences saved."))
        return response


# ---------------------------------------------------------------------------
# User management views (admin only)
# ---------------------------------------------------------------------------


class UserListView(AdminRequiredMixin, FilterView):
    model = User
    filterset_class = UserFilter
    template_name = "accounts/users.html"
    context_object_name = "users"
    ordering = ["-date_joined"]
    paginate_by = 25
    # Invalid URL params (e.g. ?role=bogus) drop silently instead of blanking the list.
    strict = False

    @staticmethod
    def _with_access_counts(users: UserQuerySet) -> UserQuerySet:
        usable = Q(api_keys__in=APIKey.objects.get_usable_keys())
        # A subquery, not a second Count: joining another relation would multiply the key count.
        listed = (
            ServiceAccountRepository.objects
            .on_platform()
            .filter(service_account=OuterRef("pk"))
            .order_by()
            .values("service_account")
            .annotate(count=Count("pk"))
            .values("count")
        )
        return users.annotate(
            usable_key_count=Count("api_keys", filter=usable), repository_count=Coalesce(Subquery(listed), 0)
        )

    def get_context_data(self, **kwargs):
        matches = self.filterset.qs
        context = super().get_context_data(**{**kwargs, "object_list": self._with_access_counts(matches)})
        context.update(
            search_query=self.filterset.cleaned("q"),
            current_role=self.filterset.cleaned("role"),
            role_counts=self.filterset.qs_without_role.role_counts(),
            summary=matches.status_counts(),
        )
        return context


class UserCreateView(BreadcrumbMixin, AdminRequiredMixin, CreateView):
    model = User
    form_class = UserCreateForm
    template_name = "accounts/user_form.html"
    success_url = reverse_lazy("user_list")

    def form_valid(self, form):
        response = super().form_valid(form)
        assert isinstance(self.object, User)
        login_url = self.request.build_absolute_uri(reverse("account_login"))
        email_sent = send_welcome_email(self.object, login_url)
        if email_sent:
            messages.success(
                self.request,
                gettext("User '%(email)s' created. A welcome email has been sent.") % {"email": self.object.email},
            )
        else:
            messages.warning(
                self.request,
                gettext(
                    "User '%(email)s' created, but the welcome email could not be sent."
                    " Please notify the user manually."
                )
                % {"email": self.object.email},
            )
        return response

    def get_breadcrumbs(self):
        return [{"label": gettext("Users"), "url": reverse("user_list")}, {"label": gettext("New user"), "url": None}]


class ServiceAccountCreateView(BreadcrumbMixin, AdminRequiredMixin, FormView):
    """A name, and nothing else: no email, no role, no password and no welcome email."""

    form_class = ServiceAccountNameForm
    template_name = "accounts/service_account_form.html"
    created_session_key = "service_account_created"

    def form_valid(self, form):
        name = form.cleaned_data["name"]
        try:
            with transaction.atomic():
                account = User.objects.create_service_account(name)
        except IntegrityError:
            message = form.taken_message(name)
            if message is None:
                raise
            form.add_error("name", message)
            return self.form_invalid(form)
        self.request.session[self.created_session_key] = account.pk
        return redirect("service_account_detail", pk=account.pk)

    def get_breadcrumbs(self):
        return [
            {"label": gettext("Users"), "url": reverse("user_list")},
            {"label": gettext("Create service account"), "url": None},
        ]


class UserUpdateView(BreadcrumbMixin, SuccessMessageMixin, AdminRequiredMixin, UpdateView):
    """A person's edit page. A service account has no role or email to edit, so its requests go to its own page."""

    model = User
    form_class = UserUpdateForm
    template_name = "accounts/user_form.html"
    success_url = reverse_lazy("user_list")
    success_message = gettext_lazy("User '%(email)s' updated.")

    def get(self, request, *args, **kwargs):
        return self._service_account_redirect() or super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        return self._service_account_redirect() or super().post(request, *args, **kwargs)

    def _service_account_redirect(self):
        account = self.get_object()
        if account.is_service_account:
            return redirect("service_account_detail", pk=account.pk)
        return None

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["requesting_user"] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        from allauth.mfa.models import Authenticator

        context = super().get_context_data(**kwargs)
        context["passkeys"] = Authenticator.objects.filter(
            user_id=self.object.pk, type=Authenticator.Type.WEBAUTHN
        ).order_by("created_at")
        return context

    def get_breadcrumbs(self):
        return [{"label": gettext("Users"), "url": reverse("user_list")}, {"label": self.object.email, "url": None}]


class UserDeleteView(BreadcrumbMixin, SuccessMessageMixin, AdminRequiredMixin, DeleteView):
    model = User
    template_name = "accounts/user_confirm_delete.html"
    success_url = reverse_lazy("user_list")

    def post(self, request, *args, **kwargs):
        user = self.get_object()
        if user.pk == request.user.pk:
            messages.error(request, gettext("You cannot delete your own account."))
            return redirect("user_list")
        if user.is_last_active_admin():
            messages.error(request, gettext("Cannot delete the last admin. Promote another user first."))
            return redirect("user_list")
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        alerting = self.object.is_service_account and self.object.is_active and self.object.lists_admin_alerts()
        response = super().form_valid(form)
        if alerting:
            User.poke_active_admins()
        return response

    def get_success_message(self, cleaned_data: dict) -> str:
        if self.object.is_service_account:
            return gettext('Service account "%(name)s" deleted.') % {"name": self.object.name}
        return gettext("User '%(email)s' deleted.") % {"email": self.object.email}

    def get_breadcrumbs(self):
        if self.object.is_service_account:
            account = {"label": self.object.name, "url": reverse("service_account_detail", args=[self.object.pk])}
        else:
            account = {"label": self.object.email, "url": reverse("user_update", args=[self.object.pk])}
        return [
            {"label": gettext("Users"), "url": reverse("user_list")},
            account,
            {"label": gettext("Delete"), "url": None},
        ]


class ServiceAccountAPIKeyCreateView(AdminRequiredMixin, View):
    def post(self, request, pk):
        account = get_object_or_404(User.objects.service_accounts(), pk=pk)
        form = ServiceAccountAPIKeyCreateForm(request.POST, account=account)
        actions = APIKeyActions(request)
        if form.is_valid():
            actions.create(account, form.cleaned_data["name"], expires_at=form.expires_at())
        else:
            actions.report_invalid(form)
        return redirect("service_account_detail", pk=account.pk)


class ServiceAccountAPIKeyRevokeView(AdminRequiredMixin, View):
    def post(self, request, pk, key_pk):
        account = get_object_or_404(User.objects.service_accounts(), pk=pk)
        api_key = APIKey.objects.filter(pk=key_pk, user=account).first()
        if api_key is None:
            messages.error(request, gettext("API key not found."))
        else:
            APIKeyActions(request).revoke(api_key)
        return redirect("service_account_detail", pk=account.pk)


def _remove_user_passkey(request, user, authenticator, email=None):
    """
    Delete a user's WebAuthn authenticator on their behalf (admin action) and notify
    the owner — one email per removed key, naming the key.

    allauth's ``delete_and_cleanup`` is not used: both the notification and the
    ``authenticator_removed`` signal it emits carry ``request.user``, which is the
    admin rather than the passkey owner. Recovery codes need no cleanup here because
    ``MFA_SUPPORTED_TYPES`` is webauthn-only.
    """
    from allauth.account.adapter import get_adapter as get_account_adapter
    from allauth.mfa import signals
    from allauth.mfa.models import Authenticator

    name = str(authenticator)
    authenticator.delete()
    signals.authenticator_removed.send(sender=Authenticator, request=request, user=user, authenticator=authenticator)
    get_account_adapter(request).send_notification_mail(
        "mfa/email/webauthn_removed", user, context={"passkey_name": name}, email=email
    )
    return name


class UserPasskeyRemoveView(AdminRequiredMixin, View):
    """Remove a single passkey belonging to another user."""

    def post(self, request, pk, authenticator_pk):
        from allauth.mfa.models import Authenticator

        user = get_object_or_404(User.objects.people(), pk=pk)
        authenticator = get_object_or_404(
            Authenticator, pk=authenticator_pk, user_id=user.pk, type=Authenticator.Type.WEBAUTHN
        )
        name = _remove_user_passkey(request, user, authenticator)
        messages.success(
            request,
            gettext("Passkey '%(name)s' removed from '%(email)s'. The user has been notified.")
            % {"name": name, "email": user.email},
        )
        return redirect("user_update", pk=user.pk)


class UserPasskeysResetView(AdminRequiredMixin, View):
    """Remove all passkeys belonging to another user."""

    def post(self, request, pk):
        from allauth.account.models import EmailAddress
        from allauth.mfa.models import Authenticator

        user = get_object_or_404(User.objects.people(), pk=pk)
        authenticators = list(
            Authenticator.objects.filter(user_id=user.pk, type=Authenticator.Type.WEBAUTHN).order_by("created_at")
        )
        if not authenticators:
            messages.info(request, gettext("'%(email)s' has no passkeys to remove.") % {"email": user.email})
            return redirect("user_update", pk=user.pk)
        # One notification per removed key; the recipient is resolved once, not once per key.
        email = EmailAddress.objects.get_primary_email(user) or user.email
        for authenticator in authenticators:
            _remove_user_passkey(request, user, authenticator, email=email)
        removed = ngettext(
            "Removed %(count)d passkey from '%(email)s'. The user has been notified.",
            "Removed %(count)d passkeys from '%(email)s'. The user has been notified.",
            len(authenticators),
        )
        messages.success(request, removed % {"count": len(authenticators), "email": user.email})
        return redirect("user_update", pk=user.pk)


class AddPasskeyView(AddWebAuthnView):
    """allauth's page, which refuses a user while any ``EmailAddress`` of theirs is unverified: only the one on their
    account counts here."""

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            request.user.forget_other_addresses()
        return super().dispatch(request, *args, **kwargs)


class SignInCodeMixin:
    """Returns to the sign-in page, saying so, when the mail server can't be reached. A code it refuses is only logged:
    the answer is the one an address without an account gets, or it would tell which addresses have one."""

    def form_valid(self, form):
        try:
            with mailers.default:
                pass
        except OSError:
            logger.exception("Failed to reach the mail server to send a sign-in code")
            messages.error(self.request, CODE_NOT_SENT)
            return redirect(self.passthrough_next_url(reverse("account_login")))
        try:
            return super().form_valid(form)
        except OSError:
            logger.exception("Failed to email a sign-in code to user pk=%s", form.user and form.user.pk)
            form.user = form._user = None
            return super().form_valid(form)


class LoginView(SignInCodeMixin, account_views.LoginView):
    pass


class RequestLoginCodeView(SignInCodeMixin, account_views.RequestLoginCodeView):
    pass


class RequestReauthenticationCodeView(account_views.RequestReauthenticationCodeView):
    """allauth's page, which says so when the code can't be emailed."""

    def form_valid(self, form):
        try:
            return super().form_valid(form)
        except OSError:
            logger.exception("Failed to email user pk=%s a code to confirm access", self.request.user.pk)
            form.add_error(None, CODE_NOT_SENT)
            return self.form_invalid(form)


class CurrentAddressCodeView(BaseConfirmAuthenticationCodeView):
    """Drops a pending code once its address is no longer the account's; allauth would accept it until it expires.

    A base listed after allauth's view, whose ``dispatch`` loads the code before calling this one.
    """

    request_url_name: str

    def dispatch(self, request, *args, **kwargs):
        user, sent_to = self._process.user, self._process.state.get("email", "")
        if user and sent_to.lower() != (user.email or "").lower():
            self._process.abort()
            # Signed out, the message would tell whoever typed the address that an account had it.
            if request.user.is_authenticated:
                messages.error(
                    request,
                    gettext("Your account's email address changed, so that code no longer works. Get a new one."),
                )
            return redirect(self.passthrough_next_url(reverse(self.request_url_name)))
        return super().dispatch(request, *args, **kwargs)


class ConfirmLoginCodeView(account_views.ConfirmLoginCodeView, CurrentAddressCodeView):
    request_url_name = "account_request_login_code"


class ConfirmReauthenticationCodeView(account_views.ConfirmReauthenticationCodeView, CurrentAddressCodeView):
    request_url_name = "account_request_reauthentication_code"
