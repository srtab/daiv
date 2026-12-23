from datetime import timedelta
from uuid import uuid4

from django import forms
from django.db import transaction
from django.db.models import Value
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from allauth.account.forms import LoginForm, RequestLoginCodeForm

from accounts.models import APIKey, Role, User
from core.languages import LanguageSelect, is_shipped, language_choices, own_name
from core.site_settings import site_settings

ENTER_A_NAME = _("Enter a name.")


class AccountEmailLoginForm(LoginForm):
    """The login page's form, which sends a code only to the address on a user's account."""

    def clean(self):
        cleaned_data = super().clean()
        if not self.errors:
            self.user = User.objects.filter(is_active=True).by_email(cleaned_data["login"])
        return cleaned_data


class AccountEmailRequestLoginCodeForm(RequestLoginCodeForm):
    """``AccountEmailLoginForm`` for the page that asks only for a code."""

    def clean_email(self):
        email = super().clean_email()
        self._user = User.objects.filter(is_active=True).by_email(email)
        return email


class APIKeyCreateForm(forms.ModelForm):
    class Meta:
        model = APIKey
        fields = ["name"]


class ServiceAccountAPIKeyCreateForm(APIKeyCreateForm):
    EXPIRY_CHOICES = [
        ("", _("Never expires")),
        ("30", _("In 30 days")),
        ("90", _("In 90 days")),
        ("365", _("In 1 year")),
    ]

    expires_in = forms.ChoiceField(label=_("Expires"), choices=EXPIRY_CHOICES, required=False)

    def __init__(self, *args, account: User, account_name: str | None = None, **kwargs):
        """``account_name`` names the account in the help text, as markup a page can update; its plain name else."""
        super().__init__(*args, **kwargs)
        self.fields["expires_in"].help_text = format_html(
            gettext("{account}'s calls fail once the key expires. Create the next key before then."),
            account=account_name or account.name,
        )

    def expires_at(self):
        days = self.cleaned_data.get("expires_in")
        return timezone.now() + timedelta(days=int(days)) if days else None


class ServiceAccountNameForm(forms.Form):
    """A service account's name, on create and on rename (``account``): required, and unique ignoring case."""

    name = forms.CharField(max_length=128, error_messages={"required": ENTER_A_NAME})

    def __init__(self, *args, account: User | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account

    def clean_name(self):
        name = self.cleaned_data["name"]
        if message := self.taken_message(name):
            raise forms.ValidationError(message)
        return name

    def taken_message(self, name: str) -> str | None:
        """The error for another service account already named ``name``, compared through ``LOWER`` as the unique
        index compares names."""
        clashes = User.objects.service_accounts().alias(lower_name=Lower("name")).filter(lower_name=Lower(Value(name)))
        if self.account is not None:
            clashes = clashes.exclude(pk=self.account.pk)
        if existing := clashes.first():
            return _("Another service account is named %(name)s.") % {"name": existing.name}
        return None


class UserEmailForm(forms.ModelForm):
    def clean_email(self):
        """Lowercased: the unique constraint tells ``New@`` and ``new@`` apart, though either signs the user in."""
        return self.cleaned_data["email"].lower()


class UserCreateForm(UserEmailForm):
    class Meta:
        model = User
        fields = ["name", "email", "role"]

    def save(self, commit=True):
        user = super().save(commit=False)
        user.username = f"user_{uuid4().hex[:12]}"
        user.set_unusable_password()
        if commit:
            user.save()
        return user


class UserUpdateForm(UserEmailForm):
    class Meta:
        model = User
        fields = ["name", "email", "role", "is_active"]

    def __init__(self, *args, requesting_user: User, **kwargs):
        super().__init__(*args, **kwargs)
        self.requesting_user = requesting_user

    def clean(self):
        cleaned_data = super().clean()

        is_editing_self = self.instance.pk == self.requesting_user.pk
        new_role = cleaned_data.get("role")
        new_is_active = cleaned_data.get("is_active")

        if is_editing_self and new_is_active is False:
            self.add_error("is_active", _("You cannot deactivate your own account."))

        if is_editing_self and new_role != Role.ADMIN and self.instance.is_last_active_admin():
            self.add_error("role", _("You are the last admin. Promote another user before changing your role."))

        if (
            not is_editing_self
            and self.instance.role == Role.ADMIN
            and new_role != Role.ADMIN
            and self.instance.is_last_active_admin()
        ):
            self.add_error("role", _("This is the last admin. Promote another user before demoting this one."))

        return cleaned_data

    @transaction.atomic
    def save(self, commit=True):
        """Forget the replaced address too: a verified ``EmailAddress`` would keep getting codes that confirm access."""
        from allauth.account.models import EmailAddress

        user = super().save(commit)
        if commit and "email" in self.changed_data:
            EmailAddress.objects.filter(user=user, email__iexact=self.initial["email"]).exclude(
                email__iexact=user.email
            ).delete()
        return user


class PreferencesForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["language"]
        widgets = {"language": LanguageSelect}
        help_texts = {
            "language": _(
                "Used for DAIV's pages, dates and numbers, and the emails and notifications it sends you. It doesn't "
                "change the language the agent replies in."
            )
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        instance_default = gettext("Instance default — %(language)s") % {
            "language": own_name(site_settings.reader_language())
        }
        self.fields["language"].choices = [("", instance_default), *language_choices()]
        if not is_shipped(self.initial.get("language")):
            self.initial["language"] = ""

    def save(self, commit=True):
        user = super().save(commit=False)
        if commit:
            user.save(update_fields=["language"])
        return user
