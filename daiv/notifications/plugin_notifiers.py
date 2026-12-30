from __future__ import annotations

from typing import TYPE_CHECKING

from django.urls import reverse
from django.utils.text import Truncator
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from accounts.models import User
from notifications.channels.registry import enabled_channel_types
from notifications.choices import EventType
from notifications.models import Notification
from notifications.policy import SOURCE_PLUGIN
from notifications.run_notifiers import deliver_to_recipients

if TYPE_CHECKING:
    from collections.abc import Sequence

    from plugins.hooks import PluginHook
    from plugins.models import Plugin

MAX_COMMAND_LENGTH = 500


def emit_plugin_hooks_changed(plugin: Plugin, hooks: Sequence[PluginHook]) -> None:
    """Tell ``plugin``'s member, or every active admin for a global one, that an update nobody acted on added or
    changed ``hooks``, with each one's event and command."""
    recipients = User.objects.active_admins() if plugin.user is None else [plugin.user]
    listed = [
        {"event": hook.event, "command": Truncator(" ".join(hook.shown_command.split())).chars(MAX_COMMAND_LENGTH)}
        for hook in hooks
    ]

    def render() -> tuple[str, str, dict]:
        params = {"plugin": plugin.name, "count": len(listed)}
        subject = Notification.fit_subject(_("An update changed the hooks of %(plugin)s").__mod__, **params)
        body = ngettext(
            "DAIV updated %(plugin)s, and the update adds or changes %(count)d hook. A hook is a command that DAIV "
            "runs in the sandbox of each run that has the plugin on:",
            "DAIV updated %(plugin)s, and the update adds or changes %(count)d hooks. A hook is a command that DAIV "
            "runs in the sandbox of each run that has the plugin on:",
            len(listed),
        )
        lines = [body % params, *(f"{hook['event']}: {hook['command']}" for hook in listed)]
        context = {"status_tone": "warning", "status_label": _("Hooks changed"), "plugin": plugin.name, "hooks": listed}
        return subject, "\n".join(lines), context

    deliver_to_recipients(
        recipients,
        source_type=SOURCE_PLUGIN,
        source_id=f"{plugin.pk}:{plugin.active_version_id}",
        event_type=EventType.PLUGIN_HOOKS_CHANGED,
        render=render,
        link_url=reverse("plugins:detail", args=[plugin.pk]),
        channels=enabled_channel_types(),
    )
