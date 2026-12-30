from __future__ import annotations

from datetime import date

from django.urls import reverse

import pytest
from notifications.channels.renderers import rocketchat, telegram
from notifications.models import Notification
from notifications.outcomes import outcome_for
from notifications.plugin_notifiers import emit_message_blocked, emit_plugin_hooks_changed
from plugins.conf import settings
from plugins.hooks import HookChange, PluginHook
from sessions.models import Run, Session, SessionOrigin

from automation.signals import message_blocked
from tests.unit_tests.plugins.helpers import install, install_for_everyone, plugin_json

pytestmark = pytest.mark.django_db


@pytest.fixture
def plugin(member_user):
    return install(member_user, plugin_json())


def _notice(plugin, *hooks: PluginHook, change: HookChange = HookChange.DECLARED) -> Notification:
    emit_plugin_hooks_changed(plugin, hooks, change)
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


@pytest.mark.parametrize(
    ("change", "subject", "body"),
    [
        (HookChange.FILES, "An update changed the files of hookify, which has hooks", "changes the plugin's files"),
        (
            HookChange.RELEASE,
            "DAIV now supports hooks of hookify",
            "supports 1 hook of hookify that earlier releases skipped",
        ),
    ],
)
def test_says_why_the_hooks_may_do_something_new(plugin, change, subject, body):
    notice = _notice(plugin, PluginHook("SessionStart", "a.sh"), change=change)
    assert notice.subject == subject
    assert body in notice.body
    assert notice.body.splitlines()[1:] == ["SessionStart: a.sh"]


def test_says_when_hooks_are_turned_off(plugin, monkeypatch):
    monkeypatch.setattr(settings, "HOOKS_ENABLED", False)
    notice = _notice(plugin, PluginHook("SessionStart", "a.sh"))
    assert notice.body.endswith("SessionStart: a.sh\nHooks are turned off on this site, so DAIV runs none of them now.")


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


class TestMessageBlocked:
    @staticmethod
    def _run(user, origin: str = SessionOrigin.ISSUE_WEBHOOK) -> Run:
        session = Session.objects.create(
            thread_id=f"thread-{Session.objects.count()}", origin=origin, repo_id="group/repo", title="Rotate AKIA123"
        )
        return Run.objects.create(
            session=session, trigger_type=origin, repo_id="group/repo", user=user, prompt="Use AKIA123"
        )

    @staticmethod
    def _send(run: Run, *plugins) -> None:
        message_blocked.send_robust(sender=None, plugin_ids=[plugin.pk for plugin in plugins], run_id=str(run.pk))

    def test_tells_the_plugins_member_and_quotes_nothing(self, plugin, member_user, admin_user):
        run = self._run(admin_user)

        self._send(run, plugin)

        notice = Notification.objects.get()
        assert (notice.recipient, notice.event_type) == (member_user, "plugin_message.blocked")
        assert notice.subject == "hookify blocked a message"
        assert notice.link_url == reverse("session_detail", kwargs={"thread_id": run.session_id})
        assert "group/repo (Issue Webhook)" in notice.body
        assert "AKIA" not in f"{notice.subject}{notice.body}{notice.context}"
        assert outcome_for(notice).key == "message-blocked"

    def test_a_global_plugins_notice_goes_to_every_active_admin(self, admin_user, admins, member_user):
        self._send(self._run(member_user), install_for_everyone(admin_user, plugin_json()))

        assert {notice.recipient for notice in Notification.objects.all()} == {*admins}

    def test_comes_once_a_day_for_each_plugin(self, plugin, member_user, monkeypatch):
        other = install(member_user, plugin_json(name="other"))
        today = date(2026, 12, 30)
        monkeypatch.setattr("django.utils.timezone.localdate", lambda: today)

        self._send(self._run(member_user), plugin, other)
        self._send(self._run(member_user), plugin)
        assert Notification.objects.count() == 2
        today = date(2026, 12, 31)
        self._send(self._run(member_user), plugin)

        assert Notification.objects.count() == 3

    def test_a_chat_needs_none(self, plugin, member_user):
        self._send(self._run(member_user, SessionOrigin.CHAT), plugin)

        assert not Notification.objects.exists()

    def test_a_failure_is_logged_and_costs_no_other_plugin_its_notice(self, plugin, member_user, monkeypatch, caplog):
        other = install(member_user, plugin_json(name="other"))

        def emit(blocking, run):
            if blocking == plugin:
                raise RuntimeError("no")
            emit_message_blocked(blocking, run)

        monkeypatch.setattr("notifications.signals.emit_message_blocked", emit)
        self._send(self._run(member_user), plugin, other)

        assert Notification.objects.get().subject == "other blocked a message"
        assert "on_message_blocked: unexpected error" in caplog.text
