from __future__ import annotations

from typing import TYPE_CHECKING

from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from accounts.models import User
from notifications.channels.registry import enabled_channel_types
from notifications.models import Notification
from notifications.policy import (
    notification_source_for_default_model_refused,
    notification_source_for_key_expiry,
    unnotified_admins,
)
from notifications.run_notifiers import deliver_to_recipients

if TYPE_CHECKING:
    from datetime import datetime

    from accounts.models import APIKey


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

    def render() -> tuple[str, str, dict]:
        subject = _("%(account)s can't run: its default model is unavailable") % params
        body = _(
            "DAIV refused a new job from %(account)s: its default model, %(model)s, is no longer available, and the "
            "job named none. %(account)s's new jobs that name no model fail until you pick another model or go back "
            "to the default."
        )
        context = {"status_tone": "failure", "status_label": _("Can't run"), **params}
        return subject, body % params, context

    deliver_to_recipients(
        recipients,
        source_type=source_type,
        source_id=source_id,
        event_type=event_type,
        render=render,
        link_url=reverse("service_account_detail", args=[account.pk]),
        channels=enabled_channel_types(),
    )


def emit_key_expiry(key: APIKey, now: datetime) -> None:
    """Tell every active admin that the service account's API key ``key`` is in its last days at ``now``, or past its
    expiry; once per key and stage.

    Called at every check that finds the key: the stage-keyed dedupe makes repeats no-ops, so a notice lost to an
    error goes out at the next check, and a key first found expired gets only the expired notice.
    """
    assert key.expires_at is not None  # alerting() keeps only keys that expire
    expired = key.expires_at <= now
    source_type, source_id, event_type = notification_source_for_key_expiry(key, expired=expired)
    recipients = unnotified_admins(source_type, source_id, event_type)
    if not recipients:
        return

    account = key.user

    def render() -> tuple[str, str, dict]:
        params = {
            "account": account.name,
            "key": key.name,
            "date": date_format(timezone.localtime(key.expires_at), "DATE_FORMAT"),
        }
        if expired:
            template = _('%(account)s\'s API key "%(key)s" expired on %(date)s')
            body = _(
                "%(account)s's API key \"%(key)s\" expired on %(date)s. DAIV now rejects %(account)s's calls that use "
                "it, and %(account)s may not show an error. If the integration still uses it, create a new key on "
                "%(account)s's page and put it in the integration. Then revoke this key."
            )
            tone, label = "failure", _("Key expired")
        else:
            template = _('%(account)s\'s API key "%(key)s" expires on %(date)s')
            body = _(
                "%(account)s's API key \"%(key)s\" expires on %(date)s. After that, DAIV rejects %(account)s's calls "
                "that use it, and %(account)s may not show an error. Create a new key on %(account)s's page, put it in "
                "the integration, then revoke this one."
            )
            tone, label = "warning", _("Key expiring")
        subject = Notification.fit_subject(template.__mod__, **params)
        return subject, body % params, {"status_tone": tone, "status_label": label, **params}

    deliver_to_recipients(
        recipients,
        source_type=source_type,
        source_id=source_id,
        event_type=event_type,
        render=render,
        link_url=reverse("service_account_detail", args=[account.pk]) + "#api-keys",
        channels=enabled_channel_types(),
    )
