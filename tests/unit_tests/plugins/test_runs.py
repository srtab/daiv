from __future__ import annotations

import pytest
from plugins.manifest import Manifest
from plugins.models import Plugin
from plugins.runs import RunPlugin
from plugins.services import PluginService
from plugins.user_config import UnsetOptionError, UserConfig

from core.model_choice import ModelChoice
from core.models import LoadStatus
from tests.unit_tests.plugins.helpers import install, install_for_everyone, plugin_json, skill

TOKEN = {"type": "string", "title": "Token", "description": "d", "required": True, "sensitive": True}
DEMO = plugin_json(name="demo") | {"skills/hello/SKILL.md": skill("Says hello")}


@pytest.mark.django_db
class TestForUser:
    def test_holds_the_persons_plugins_at_their_active_version(self, member_user):
        plugin = install(member_user, DEMO)

        [found] = RunPlugin.for_user(member_user.pk)

        assert (found.name, found.root) == ("demo", "/workspace/plugins/demo")
        assert found.archive_digest == plugin.active_version.archive_digest
        assert found.plugin_id == plugin.pk
        assert [part.name for part in found.manifest.parts] == ["demo:hello"]

    def test_holds_nobody_elses(self, member_user, admin_user):
        install(member_user, DEMO)

        assert RunPlugin.for_user(admin_user.pk) == ()

    def test_is_empty_without_an_acting_user(self, member_user):
        install(member_user, DEMO)

        assert RunPlugin.for_user(None) == ()

    def test_holds_every_global_plugin_whoever_acts(self, member_user, admin_user, service_account):
        install_for_everyone(admin_user, DEMO)
        install_for_everyone(admin_user, plugin_json(name="other"))
        install(member_user, plugin_json(name="own"))

        for user_id in (admin_user.pk, service_account.pk, None):
            assert [plugin.name for plugin in RunPlugin.for_user(user_id)] == ["demo", "other"]
        assert [(plugin.name, plugin.is_personal) for plugin in RunPlugin.for_user(member_user.pk)] == [
            ("demo", False),
            ("other", False),
            ("own", True),
        ]

    def test_a_global_plugin_hides_a_personal_one_until_it_is_removed(self, member_user, admin_user):
        install(member_user, DEMO)
        shared = install_for_everyone(admin_user, DEMO | {"skills/shared/SKILL.md": skill()})

        [found] = RunPlugin.for_user(member_user.pk)
        assert [part.name for part in found.manifest.parts] == ["demo:hello", "demo:shared"]

        shared.delete()
        [found] = RunPlugin.for_user(member_user.pk)
        assert [part.name for part in found.manifest.parts] == ["demo:hello"]

    def test_holds_the_models_of_its_own_plugins_skills(self, member_user, admin_user):
        """Two people each have a ``demo:hello``."""
        hers, theirs = install(member_user, DEMO), install(admin_user, DEMO)
        PluginService(member_user).set_skill_model(hers, "hello", ModelChoice("p:m", "high"))

        [mine], [other] = RunPlugin.for_user(member_user.pk), RunPlugin.for_user(admin_user.pk)

        assert (mine.plugin_id, other.plugin_id) == (hers.pk, theirs.pk)
        assert mine.chosen(mine.manifest.prompt("hello")) == ModelChoice("p:m", "high")
        assert other.chosen(other.manifest.prompt("hello")) == ModelChoice()

    def test_a_new_version_keeps_the_model_of_a_skill_it_still_has(self, member_user):
        plugin = install(member_user, DEMO | {"skills/bye/SKILL.md": skill()})
        for name in ("hello", "bye"):
            PluginService(member_user).set_skill_model(plugin, name, ModelChoice(f"p:{name}"))
        plugin.active_version = install(member_user, DEMO, name="newer").active_version
        plugin.save()

        [updated] = [found for found in RunPlugin.for_user(member_user.pk) if found.plugin_id == plugin.pk]

        assert {part.name: updated.chosen(part) for part in updated.manifest.prompts} == {
            "demo:hello": ModelChoice("p:hello")
        }

    def test_reads_the_models_once_however_many_plugins(self, member_user, django_assert_num_queries):
        for name in ("a", "b", "c"):
            install(member_user, plugin_json(name=name))

        with django_assert_num_queries(2):
            RunPlugin.for_user(member_user.pk)

    def test_drops_a_removed_plugin(self, member_user):
        install(member_user, DEMO).delete()

        assert RunPlugin.for_user(member_user.pk) == ()

    def test_leaves_out_a_plugin_without_a_version(self, member_user):
        Plugin.objects.create(user=member_user, name="empty", url="https://github.com/owner/repo.git")

        assert RunPlugin.for_user(member_user.pk) == ()

    def test_holds_on_demand_plugins_and_no_disabled_one(self, member_user):
        install(member_user, plugin_json(name="always"))
        install(member_user, plugin_json(name="picked"), status=LoadStatus.ON_DEMAND)
        install(member_user, plugin_json(name="off"), status=LoadStatus.DISABLED)

        found = {plugin.name: plugin.is_default for plugin in RunPlugin.for_user(member_user.pk)}

        assert found == {"always": True, "picked": False}

    def test_a_disabled_global_plugin_still_hides_a_personal_one(self, member_user, admin_user):
        install(member_user, DEMO)
        install_for_everyone(admin_user, DEMO, status=LoadStatus.DISABLED)

        assert RunPlugin.for_user(member_user.pk) == ()


class TestFill:
    @staticmethod
    def _plugin(values=None, **options) -> RunPlugin:
        config = UserConfig(options, values)
        return RunPlugin("demo", "a" * 96, Manifest(name="demo", options=options), config=config)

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

    def test_text_takes_the_owners_value_and_never_a_sensitive_one(self):
        plugin = self._plugin({"region": "us", "token": "s3cret"}, region={"default": "eu"}, token={"sensitive": True})

        text = plugin.fill("[${user_config.region}|${user_config.token}]")

        assert text.startswith("[us|")
        assert "s3cret" not in text + repr(plugin)

    def test_a_connection_takes_every_value_in_one_pass(self):
        plugin = self._plugin(
            {"region": "${user_config.token}", "token": "s3cret"}, region={}, token={"sensitive": True}
        )

        filled = plugin.fill_connection("${CLAUDE_PLUGIN_ROOT}|${user_config.region}|${user_config.token}")

        assert filled == "/workspace/plugins/demo|${user_config.token}|s3cret"

    def test_a_connection_needs_a_value_for_each_option_it_uses(self):
        with pytest.raises(UnsetOptionError):
            self._plugin(token={"sensitive": True}).fill_connection("Bearer ${user_config.token}")


@pytest.mark.django_db
class TestOptionValues:
    FILES = plugin_json(name="demo", userConfig={"token": TOKEN})

    def test_a_run_gets_the_values_stored_with_the_plugin(self, member_user):
        install(member_user, self.FILES, option_values={"token": "s3cret"})

        [found] = RunPlugin.for_user(member_user.pk)

        assert found.fill_connection("${user_config.token}") == "s3cret"

    def test_the_database_holds_only_ciphertext(self, member_user):
        plugin = install(member_user, self.FILES, option_values={"token": "s3cret"})

        [row] = Plugin.objects.filter(pk=plugin.pk).values()

        assert row["_option_values_encrypted"].startswith("daiv2.aes256gcm.")
        assert "s3cret" not in str(row)

    def test_values_that_can_not_be_read_ask_the_owner_again(self, member_user):
        files = plugin_json(name="demo", userConfig={"host": TOKEN | {"default": "mcp.example.com"}})
        plugin = install(member_user, files, option_values={"host": "mine.example.com"})
        assert not plugin.needs_value

        Plugin.objects.filter(pk=plugin.pk).update(_option_values_encrypted="daiv2.aes256gcm.AAAA")
        plugin.refresh_from_db()

        assert plugin.needs_value
        with pytest.raises(UnsetOptionError):
            RunPlugin.of(plugin).fill_connection("https://${user_config.host}")
