from __future__ import annotations

import pytest
from plugins.manifest import Manifest
from plugins.models import Plugin
from plugins.runs import RunPlugin

from tests.unit_tests.plugins.helpers import install, plugin_json, skill

DEMO = plugin_json(name="demo") | {"skills/hello/SKILL.md": skill("Says hello")}


@pytest.mark.django_db
class TestForUser:
    def test_holds_the_persons_plugins_at_their_active_version(self, member_user):
        plugin = install(member_user, DEMO)

        [found] = RunPlugin.for_user(member_user.pk)

        assert (found.name, found.root) == ("demo", "/workspace/plugins/demo")
        assert found.archive_digest == plugin.active_version.archive_digest
        assert [part.name for part in found.manifest.parts] == ["demo:hello"]

    def test_holds_nobody_elses(self, member_user, admin_user):
        install(member_user, DEMO)

        assert RunPlugin.for_user(admin_user.pk) == ()

    def test_is_empty_without_an_acting_user(self, member_user):
        install(member_user, DEMO)

        assert RunPlugin.for_user(None) == ()

    def test_drops_a_removed_plugin(self, member_user):
        install(member_user, DEMO).delete()

        assert RunPlugin.for_user(member_user.pk) == ()

    def test_leaves_out_a_plugin_without_a_version(self, member_user):
        Plugin.objects.create(user=member_user, name="empty", url="https://github.com/owner/repo.git")

        assert RunPlugin.for_user(member_user.pk) == ()


class TestFill:
    @staticmethod
    def _plugin(**options) -> RunPlugin:
        return RunPlugin("demo", "a" * 96, Manifest(name="demo", options=options))

    def test_fills_the_plugin_root(self):
        text = self._plugin().fill("run ${CLAUDE_PLUGIN_ROOT}/scripts/run.py")

        assert text == "run /workspace/plugins/demo/scripts/run.py"

    @pytest.mark.parametrize(
        "written",
        [
            "${CLAUDE_PLUGIN_DATA}",
            "${HOME}",
            "$CLAUDE_PLUGIN_ROOT",
            "{skill-root}",
            "{project-root}",
            "${user_config.undeclared}",
            "!`touch /tmp/marker`",
            "@docs/guide.md",
        ],
    )
    def test_leaves_everything_else_as_written(self, written):
        assert self._plugin().fill(written) == written

    def test_fills_options_and_hides_sensitive_ones(self):
        plugin = self._plugin(region={"default": "eu"}, token={"default": "s3cret", "sensitive": True}, label={})

        text = plugin.fill("[${user_config.region}|${user_config.token}|${user_config.label}]")

        assert text.startswith("[eu|")
        assert text.endswith("|]")
        assert "s3cret" not in text

    def test_does_not_fill_what_a_value_holds(self):
        plugin = self._plugin(path={"default": "${CLAUDE_PLUGIN_ROOT}/x"})

        assert plugin.fill("${user_config.path}") == "${CLAUDE_PLUGIN_ROOT}/x"
