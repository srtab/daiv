from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.utils.translation import gettext_lazy as _

from core.site_settings import site_settings
from notifications.channels.base import NotificationChannel
from notifications.channels.registry import register_channel
from notifications.channels.renderers.base import compose_plain_text
from notifications.channels.renderers.telegram import TG_MAX_CHARS, render
from notifications.choices import ChannelType
from notifications.exceptions import UnrecoverableDeliveryError
from notifications.telegram.client import TelegramPermanentError, TGClient, is_unreachable_chat_error
from notifications.telegram_bindings import unverify_binding

if TYPE_CHECKING:
    from notifications.models import Notification, NotificationDelivery

logger = logging.getLogger("daiv.notifications")


def _build_payload(notification: Notification, delivery: NotificationDelivery) -> dict:
    """Build the ``sendMessage`` body.

    Falls back to plain text when the event type has no ``EVENT_ROWS`` definition, so a
    newly-introduced event delivers before its rows ship.
    """
    rendered = render(notification)
    if rendered is None:
        logger.warning("Telegram: no renderer for event_type=%r; sending plain text", notification.event_type)
        # Capped here too: ``body`` is an unbounded TextField, and Telegram answers an over-length
        # message with a 400 the channel files as permanent — losing the very notification this
        # fallback exists to deliver. Safe to cut bluntly; the fallback sends no parse_mode.
        text = compose_plain_text(notification)
        if len(text) > TG_MAX_CHARS:
            logger.warning(
                "Telegram: plain-text fallback for %r truncated from %d characters", notification.event_type, len(text)
            )
            text = text[: TG_MAX_CHARS - 1] + "…"
        return {"chat_id": delivery.address, "text": text, "link_preview_options": {"is_disabled": True}}
    text, reply_markup = rendered
    payload: dict = {
        "chat_id": delivery.address,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return payload


@register_channel
class TelegramChannel(NotificationChannel):
    channel_type = ChannelType.TELEGRAM
    display_name = _("Telegram")

    @classmethod
    def is_enabled(cls) -> bool:
        return bool(site_settings.telegram_enabled)

    @classmethod
    def connect_ready(cls) -> bool:
        """The deep link is built from the derived bot username; without one it points nowhere."""
        return bool(site_settings.telegram_bot_username)

    @classmethod
    def connect_blocked_reason(cls) -> str:
        return str(_("Not ready — ask an administrator to finish the Telegram setup."))

    def send(self, notification: Notification, delivery: NotificationDelivery) -> None:
        if not self.is_enabled():
            raise UnrecoverableDeliveryError("Telegram is disabled")

        client = TGClient.from_site_settings()
        if client is None:
            raise UnrecoverableDeliveryError("Telegram not configured")

        try:
            client.send_message(_build_payload(notification, delivery))
        except TelegramPermanentError as exc:
            if is_unreachable_chat_error(str(exc)):
                # Never recovers on its own; flip the binding so resolve_address returns None
                # and later notifications record as skipped instead of burning three retries.
                flipped = unverify_binding(notification.recipient_id, delivery.address)
                logger.warning(
                    "Telegram delivery %s: chat %s is unreachable (%s); unverified %d binding(s)",
                    delivery.id,
                    delivery.address,
                    exc,
                    flipped,
                )
            logger.error("Telegram delivery %s permanently failed: %s", delivery.id, exc)
            raise UnrecoverableDeliveryError(str(exc)) from exc
