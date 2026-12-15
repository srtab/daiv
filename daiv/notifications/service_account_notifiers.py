from __future__ import annotations

from django.urls import reverse
from django.utils.translation import gettext as _

from accounts.models import User
from notifications.channels.registry import enabled_channel_types
from notifications.policy import notification_source_for_default_model_refused, unnotified_admins
from notifications.run_notifiers import deliver_to_recipients


def emit_default_model_refused(account_pk: int, model: str) -> None:
    """Tell every active admin that DAIV refused a new job of the service account ``account_pk`` because its default
    model, ``model``, can't be used; once per failure streak.

    Called on every refusal: the streak-keyed dedupe makes repeats no-ops, so a notice lost to an error goes out on
    the next refusal. An account that is gone, inactive or no longer failing tells no one.
    """
    account = User.objects.service_accounts().filter(pk=account_pk).first()
    if account is None or not account.cant_run:
        return

    source_type, source_id, event_type = notification_source_for_default_model_refused(account)
    recipients = unnotified_admins(source_type, source_id, event_type)
    if not recipients:
        return

    params = {"account": account.name, "model": model}
    deliver_to_recipients(
        recipients,
        source_type=source_type,
        source_id=source_id,
        event_type=event_type,
        subject=_("%(account)s can't run: its default model is unavailable") % params,
        body=_(
            "DAIV refused a new job from %(account)s: its default model, %(model)s, is no longer available, and the "
            "job named none. %(account)s's new jobs that name no model fail until you pick another model or go back "
            "to the default."
        )
        % params,
        link_url=reverse("service_account_detail", args=[account.pk]),
        channels=enabled_channel_types(),
        context={"status_tone": "failure", "status_label": _("Can't run"), "account": account.name, "model": model},
    )
