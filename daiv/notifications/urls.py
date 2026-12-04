from django.urls import path

from notifications.choices import ChannelType
from notifications.views import (
    ChannelDisconnectView,
    ConnectTelegramView,
    MarkAllReadView,
    MarkNotificationReadView,
    MarkNotificationUnreadView,
    NotificationListView,
    UpdateRocketChatBindingView,
)

app_name = "notifications"

urlpatterns = [
    path("", NotificationListView.as_view(), name="list"),
    path("<uuid:notification_id>/read/", MarkNotificationReadView.as_view(), name="mark_read"),
    path("<uuid:notification_id>/unread/", MarkNotificationUnreadView.as_view(), name="mark_unread"),
    path("read-all/", MarkAllReadView.as_view(), name="mark_all_read"),
    path("channels/rocketchat/", UpdateRocketChatBindingView.as_view(), name="rocketchat_connect"),
    path(
        "channels/rocketchat/delete/",
        ChannelDisconnectView.as_view(channel_type=ChannelType.ROCKETCHAT),
        name="rocketchat_disconnect",
    ),
    path("channels/telegram/", ConnectTelegramView.as_view(), name="telegram_connect"),
    path(
        "channels/telegram/delete/",
        ChannelDisconnectView.as_view(channel_type=ChannelType.TELEGRAM),
        name="telegram_disconnect",
    ),
]
