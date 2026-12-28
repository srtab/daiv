from __future__ import annotations

from typing import NamedTuple
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.decorators.http import require_POST
from django.views.generic import ListView, TemplateView

from core.site_settings import site_settings
from notifications.channels.registry import registered_channels
from notifications.channels.rocketchat import RocketChatChannel
from notifications.channels.telegram import TelegramChannel
from notifications.choices import ChannelType
from notifications.forms import RocketChatBindingForm
from notifications.models import Notification, UserChannelBinding
from notifications.needs_you import NeedsYou
from notifications.outcomes import attach_outcomes
from notifications.telegram.tokens import mint_token
from notifications.telegram_bindings import binding_state_for_pk


class ChannelConnect(NamedTuple):
    """One channel's connect-UI descriptor — named so the positional read can't drift.

    ``style`` is what the template branches on: ``"input"`` renders the username text field
    every other connectable channel uses, ``"link"`` renders a single button that redirects to
    an external handshake.
    """

    connect_url_name: str
    disconnect_url_name: str
    placeholder: str = ""
    style: str = "input"


_CHANNEL_CONNECT = {
    ChannelType.ROCKETCHAT: ChannelConnect(
        "notifications:rocketchat_connect", "notifications:rocketchat_disconnect", "@username"
    ),
    ChannelType.TELEGRAM: ChannelConnect(
        "notifications:telegram_connect", "notifications:telegram_disconnect", style="link"
    ),
}


class UserChannelsView(LoginRequiredMixin, TemplateView):
    """The caller's channels. An admin also sees the channels that are off, and a link to the settings of each one
    that is off or not ready to connect."""

    template_name = "notifications/channels_page.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        is_admin = self.request.user.is_admin  # ty: ignore[missing-attribute]
        bindings_by_type = {b.channel_type: b for b in UserChannelBinding.objects.filter(user=self.request.user)}
        rows = []
        for cls in registered_channels():
            enabled = cls.is_enabled()
            if not (enabled or is_admin):
                continue
            connect = _CHANNEL_CONNECT.get(cls.channel_type)
            connect_ready = cls.connect_ready()
            needs_setup = not (enabled and connect_ready)
            rows.append({
                "channel_type": cls.channel_type,
                "display_name": cls.display_name,
                "enabled": enabled,
                "settings_url": (
                    reverse("site_configuration", args=[cls.channel_type]) if is_admin and needs_setup else ""
                ),
                "binding": bindings_by_type.get(cls.channel_type),
                "connect_url": reverse(connect.connect_url_name) if connect else "",
                "disconnect_url": reverse(connect.disconnect_url_name) if connect else "",
                "connect_placeholder": connect.placeholder if connect else "",
                "connect_style": connect.style if connect else "",
                "connect_ready": connect_ready,
                "connect_blocked_reason": cls.connect_blocked_reason(),
            })
        ctx["channel_rows"] = rows
        return ctx


TAB_NEEDS_YOU = "needs-you"
TAB_UPDATES = "updates"
_LEGACY_STATUSES = ("unread", "read", "all")


class NotificationListView(LoginRequiredMixin, ListView):
    """Two tabs: Needs you (what waits on the user now) and Updates (their notification history).

    ``?status=`` links from before the tabs land on Updates, ``unread`` with only the unread rows.
    """

    template_name = "notifications/notification_list.html"
    context_object_name = "notifications"
    paginate_by = 20

    def get(self, request, *args, **kwargs):
        params = request.GET
        if (status := params.get("status")) in _LEGACY_STATUSES:
            self.tab, self.unread_only = TAB_UPDATES, status == "unread"
        else:
            self.tab = TAB_UPDATES if params.get("tab") == TAB_UPDATES else TAB_NEEDS_YOU
            self.unread_only = self.tab == TAB_UPDATES and params.get("unread") == "1"
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        if self.tab == TAB_NEEDS_YOU:
            return Notification.objects.none()
        qs = Notification.objects.filter(recipient=self.request.user).prefetch_related("deliveries")
        if self.unread_only:
            qs = qs.filter(read_at__isnull=True)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["tab"] = self.tab
        ctx["unread_only"] = self.unread_only
        if self.tab == TAB_NEEDS_YOU:
            ctx["needs_you"] = NeedsYou.of_request(self.request)
        attach_outcomes(ctx["notifications"])
        return ctx


@method_decorator(require_POST, name="dispatch")
class MarkNotificationReadView(LoginRequiredMixin, View):
    def post(self, request, notification_id):
        notification = get_object_or_404(Notification, id=notification_id, recipient=request.user)
        notification.mark_as_read()
        return HttpResponse(status=204)


@method_decorator(require_POST, name="dispatch")
class MarkNotificationUnreadView(LoginRequiredMixin, View):
    def post(self, request, notification_id):
        notification = get_object_or_404(
            Notification.objects.prefetch_related("deliveries"), id=notification_id, recipient=request.user
        )
        notification.mark_as_unread()
        attach_outcomes([notification])
        return render(request, "notifications/_notification_row.html", {"notification": notification})


@method_decorator(require_POST, name="dispatch")
class MarkAllReadView(LoginRequiredMixin, View):
    def post(self, request):
        Notification.mark_all_read_for(request.user)
        return HttpResponseRedirect(f"{reverse('notifications:list')}?tab={TAB_UPDATES}")


@method_decorator(require_POST, name="dispatch")
class UpdateRocketChatBindingView(LoginRequiredMixin, View):
    def post(self, request):
        if not RocketChatChannel.is_enabled():
            raise Http404
        redirect_url = reverse("user_channels")
        form = RocketChatBindingForm(request.POST)
        if not form.is_valid():
            for errors in form.errors.values():
                for msg in errors:
                    messages.error(request, msg)  # ty: ignore[invalid-argument-type]
            return HttpResponseRedirect(redirect_url)

        UserChannelBinding.objects.update_or_create(
            user=request.user,
            channel_type=ChannelType.ROCKETCHAT,
            defaults={"address": form.cleaned_data["username"], "is_verified": True, "verified_at": timezone.now()},
        )
        return HttpResponseRedirect(redirect_url)


@method_decorator(require_POST, name="dispatch")
class ChannelDisconnectView(LoginRequiredMixin, View):
    """Drop the caller's binding for one channel.

    ``channel_type`` is supplied per URL via ``as_view``, which only accepts keywords that are
    already class attributes — hence the assignment rather than a bare annotation.
    """

    channel_type: ChannelType | None = None

    def post(self, request):
        UserChannelBinding.objects.filter(user=request.user, channel_type=self.channel_type).delete()
        return HttpResponseRedirect(reverse("user_channels"))


@method_decorator(require_POST, name="dispatch")
class ConnectTelegramView(LoginRequiredMixin, View):
    """Mint a link token and hand the user off to the bot.

    Verification is inherent to the handshake — the user demonstrably messages the bot — so
    there is no ``verify_username`` equivalent and nothing is written here.
    """

    def post(self, request):
        if not TelegramChannel.is_enabled():
            raise Http404
        bot_username = site_settings.telegram_bot_username
        if not bot_username:
            messages.error(
                request, _("Telegram is not fully set up yet. Ask an administrator to finish the configuration.")
            )
            return HttpResponseRedirect(reverse("user_channels"))
        address, verified_at = binding_state_for_pk(request.user.pk)
        token = mint_token(request.user.pk, address=address, verified_at=verified_at)
        return HttpResponseRedirect(f"https://t.me/{quote(bot_username, safe='')}?start={token}")
