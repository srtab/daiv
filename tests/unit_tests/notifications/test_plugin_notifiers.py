from __future__ import annotations

from django.urls import reverse

import pytest
from notifications.channels.renderers import rocketchat, telegram
from notifications.models import Notification
from notifications.outcomes import outcome_for
from notifications.plugin_notifiers import emit_plugin_hooks_changed
from plugins.hooks import PluginHook

from tests.unit_tests.plugins.helpers import install, plugin_json

pytestmark = pytest.mark.django_db


@pytest.fixture
def plugin(member_user):
    return install(member_user, plugin_json())


def _notice(plugin, *hooks: PluginHook) -> Notification:
    emit_plugin_hooks_changed(plugin, hooks)
    return Notification.objects.get()


def test_names_the_plugin_and_each_hooks_event_and_command(plugin, member_user):
    notice = _notice(
        plugin, PluginHook("SessionStart", "sh  a.sh\n&& b"), PluginHook("SessionStart", "node", args=("x.js",))
    )
    assert notice.recipient == member_user
    assert notice.subject == "An update changed the hooks of hookify"
    assert notice.body.startswith("DAIV updated hookify, and the update adds or changes 2 hooks.")
    assert notice.body.splitlines()[1:] == ["SessionStart: sh a.sh && b", "SessionStart: node x.js"]
    assert notice.link_url == reverse("plugins:detail", args=[plugin.pk])
    assert outcome_for(notice).key == "hooks-changed"


def test_a_command_can_not_format_the_chat_message(plugin):
    notice = _notice(plugin, PluginHook("SessionStart", "echo ``` @all <b>[x](https://example.com)</b>"))
    _text, [attachment] = rocketchat.render(notice)
    value = attachment["fields"][1]["value"]
    assert value.startswith("```\nSessionStart: echo")
    assert value.count("```") == 2
    text, _keyboard = telegram.render(notice)
    assert "&lt;b&gt;[x]" in text


def test_a_long_command_is_cut(plugin):
    assert len(_notice(plugin, PluginHook("SessionStart", "x" * 5000)).context["hooks"][0]["command"]) == 500
