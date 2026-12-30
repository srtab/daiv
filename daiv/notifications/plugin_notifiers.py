from __future__ import annotations

from typing import TYPE_CHECKING

from django.urls import reverse
from django.utils import timezone
from django.utils.text import Truncator
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from plugins.conf import settings
from plugins.hooks import HookChange

from accounts.models import User
from notifications.channels.registry import enabled_channel_types
from notifications.choices import EventType
from notifications.models import Notification
from notifications.policy import SOURCE_PLUGIN
from notifications.run_notifiers import deliver_to_recipients

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from plugins.hooks import PluginHook
    from plugins.models import Plugin
    from sessions.models import Run

MAX_COMMAND_LENGTH = 500


def emit_plugin_hooks_changed(plugin: Plugin, hooks: Sequence[PluginHook], change: HookChange) -> None:
    """Tell ``plugin``'s member, or every active admin for a global one, that ``change`` reached ``hooks`` without
    anyone's approval, with each one's event and command."""
    listed = [
        {"event": hook.event, "command": Truncator(" ".join(hook.shown_command.split())).chars(MAX_COMMAND_LENGTH)}
        for hook in hooks
    ]

    def render() -> tuple[str, str, dict]:
        params = {"plugin": plugin.name, "count": len(listed)}
        subject, body = _hooks_changed_texts(change, len(listed))
        subject = Notification.fit_subject(subject.__mod__, **params)
        lines = [body % params, *(f"{hook['event']}: {hook['command']}" for hook in listed)]
        if not settings.HOOKS_ENABLED:
            lines.append(_("Hooks are turned off on this site, so DAIV runs none of them now."))
        context = {"status_tone": "warning", "status_label": _("Hooks changed"), "plugin": plugin.name, "hooks": listed}
        return subject, "\n".join(lines), context

    deliver_to_recipients(
        _owners(plugin),
        source_type=SOURCE_PLUGIN,
        source_id=f"{plugin.pk}:{plugin.active_version_id}",
        event_type=EventType.PLUGIN_HOOKS_CHANGED,
        render=render,
        link_url=reverse("plugins:detail", args=[plugin.pk]),
        channels=enabled_channel_types(),
    )


def _hooks_changed_texts(change: HookChange, count: int) -> tuple[str, str]:
    """The subject and the first line of the body, with their placeholders."""
    match change:
        case HookChange.DECLARED:
            return _("An update changed the hooks of %(plugin)s"), ngettext(
                "DAIV updated %(plugin)s, and the update adds or changes %(count)d hook. It may also change a script "
                "that another hook starts. A hook is a command that DAIV runs in the sandbox of each run that has the "
                "plugin on:",
                "DAIV updated %(plugin)s, and the update adds or changes %(count)d hooks. It may also change a script "
                "that another hook starts. A hook is a command that DAIV runs in the sandbox of each run that has the "
                "plugin on:",
                count,
            )
        case HookChange.FILES:
            return _("An update changed the files of %(plugin)s, which has hooks"), ngettext(
                "DAIV updated %(plugin)s. The update adds and changes no hook, but it changes the plugin's files, so a "
                "script that a hook starts may do something else. DAIV runs %(count)d hook in the sandbox of each run "
                "that has the plugin on:",
                "DAIV updated %(plugin)s. The update adds and changes no hook, but it changes the plugin's files, so a "
                "script that a hook starts may do something else. DAIV runs %(count)d hooks in the sandbox of each run "
                "that has the plugin on:",
                count,
            )
        case HookChange.RELEASE:
            return _("DAIV now supports hooks of %(plugin)s"), ngettext(
                "This release of DAIV supports %(count)d hook of %(plugin)s that earlier releases skipped. If you "
                "don't want it to run, turn the plugin off or remove it. A hook is a command that DAIV runs in the "
                "sandbox of each run that has the plugin on:",
                "This release of DAIV supports %(count)d hooks of %(plugin)s that earlier releases skipped. If you "
                "don't want them to run, turn the plugin off or remove it. A hook is a command that DAIV runs in the "
                "sandbox of each run that has the plugin on:",
                count,
            )


def emit_message_blocked(plugin: Plugin, run: Run) -> None:
    """Tell ``plugin``'s member, or every active admin for a global one, that its hook blocked the message of ``run``:
    once a day, and with neither the message nor the hook's reason."""
    source_id = f"{plugin.pk}:{timezone.localdate()}"
    told = set(
        Notification.objects.filter(
            source_type=SOURCE_PLUGIN, source_id=source_id, event_type=EventType.PLUGIN_MESSAGE_BLOCKED
        ).values_list("recipient_id", flat=True)
    )

    def render() -> tuple[str, str, dict]:
        trigger = str(run.get_trigger_type_display())
        subject = Notification.fit_subject(_("%(plugin)s blocked a message").__mod__, plugin=plugin.name)
        body = _(
            "A hook of %(plugin)s blocked a message to DAIV on %(repo)s (%(trigger)s), so the agent never read it. The "
            "session shows the reason. DAIV tells you about this plugin at most once a day."
        ) % {"plugin": plugin.name, "repo": run.repo_id, "trigger": trigger}
        context = {
            "status_tone": "warning",
            "status_label": _("Message blocked"),
            "plugin": plugin.name,
            "repo_id": run.repo_id,
            "trigger": trigger,
        }
        return subject, body, context

    deliver_to_recipients(
        [owner for owner in _owners(plugin) if owner.pk not in told],
        source_type=SOURCE_PLUGIN,
        source_id=source_id,
        event_type=EventType.PLUGIN_MESSAGE_BLOCKED,
        render=render,
        link_url=reverse("session_detail", kwargs={"thread_id": run.session_id}),
        channels=enabled_channel_types(),
    )


def _owners(plugin: Plugin) -> Iterable[User]:
    return User.objects.active_admins() if plugin.user is None else [plugin.user]
