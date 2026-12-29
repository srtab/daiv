from __future__ import annotations

from datetime import UTC, datetime, time

import pytest
from plugins.models import Plugin
from plugins.signals import plugin_renamed

from schedules.models import Frequency, ScheduledJob
from tests.unit_tests.plugins.helpers import install_for_everyone, plugin_json


@pytest.mark.django_db
def test_a_schedule_keeps_the_switches_of_a_renamed_plugin(member_user, admin_user):
    def schedule(**fields) -> ScheduledJob:
        return ScheduledJob.objects.create(
            user=member_user,
            name="daily",
            prompt="Run /a:report",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.DAILY,
            time=time(9),
            next_run_at=datetime(2026, 12, 11, 9, tzinfo=UTC),
            **fields,
        )

    plugin = install_for_everyone(admin_user, plugin_json(name="b"))
    changed = schedule(plugin_overrides={"a": "off", "b": "on"}, mcp_overrides={"plugin:a:docs": "off"})
    only_plugin, only_server = schedule(plugin_overrides={"a": "off"}), schedule(mcp_overrides={"plugin:a:docs": "off"})
    other = schedule(plugin_overrides={"c": "off"})

    plugin_renamed.send(sender=Plugin, plugin=plugin, old_name="a")

    before = changed.modified
    for row in (changed, only_plugin, only_server, other):
        row.refresh_from_db()
    assert (changed.plugin_overrides, changed.mcp_overrides) == ({"b": "off"}, {"plugin:b:docs": "off"})
    assert (changed.prompt, changed.modified) == ("Run /a:report", before)
    assert (only_plugin.plugin_overrides, only_plugin.mcp_overrides) == ({"b": "off"}, {})
    assert (only_server.plugin_overrides, only_server.mcp_overrides) == ({}, {"plugin:b:docs": "off"})
    assert other.plugin_overrides == {"c": "off"}
