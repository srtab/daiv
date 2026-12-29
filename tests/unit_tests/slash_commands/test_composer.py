from __future__ import annotations

import pytest
from skills.models import DisabledBuiltinSkill, Skill, SkillScope

from accounts.models import User
from slash_commands.composer import composer_command_rows
from tests.unit_tests.conftest import write_skill
from tests.unit_tests.plugins.helpers import install, install_for_everyone, plugin_json, skill

pytestmark = pytest.mark.django_db
NOBODY = User()


@pytest.fixture
def custom_skills_root(skill_roots):
    """Two built-ins so ordering is observable, and the empty custom root the test writes mounted skills into."""
    builtin, custom = skill_roots
    write_skill(builtin, "zeta-skill", "last alphabetically")
    write_skill(builtin, "alpha-skill", "first alphabetically")
    return custom


def test_a_disabled_skill_is_left_out(custom_skills_root):
    DisabledBuiltinSkill.objects.create(name="alpha-skill")

    names = {row["name"] for row in composer_command_rows(NOBODY)}

    assert "zeta-skill" in names
    assert "alpha-skill" not in names


def test_global_commands_included_with_kind():
    commands = {row["name"]: row for row in composer_command_rows(NOBODY) if row["kind"] == "command"}

    assert "help" in commands
    assert "agents" in commands
    assert commands["help"]["description"]


def test_issue_only_commands_excluded():
    """The chat runs at GLOBAL scope; commands registered only for issues/MRs must not
    be offered in the composer."""
    names = {row["name"] for row in composer_command_rows(NOBODY) if row["kind"] == "command"}

    assert "clear" not in names


def test_builtin_skills_included(custom_skills_root):
    skills = {row["name"]: row for row in composer_command_rows(NOBODY) if row["kind"] == "skill"}

    assert skills["alpha-skill"]["description"] == "first alphabetically"
    assert skills["zeta-skill"]["description"] == "last alphabetically"


def test_custom_skill_shadows_builtin(custom_skills_root):
    write_skill(custom_skills_root, "alpha-skill", "custom override")

    rows = [row for row in composer_command_rows(NOBODY) if row["name"] == "alpha-skill"]

    assert len(rows) == 1
    assert rows[0]["description"] == "custom override"


def test_custom_skill_without_builtin_counterpart_included(custom_skills_root):
    write_skill(custom_skills_root, "brand-new", "uploaded")

    skills = {row["name"] for row in composer_command_rows(NOBODY) if row["kind"] == "skill"}

    assert "brand-new" in skills


def test_ordering_commands_first_then_skills_alphabetical(custom_skills_root):
    rows = composer_command_rows(NOBODY)

    kinds = [row["kind"] for row in rows]
    assert kinds.index("skill") == kinds.count("command")
    command_names = [row["name"] for row in rows if row["kind"] == "command"]
    skill_names = [row["name"] for row in rows if row["kind"] == "skill"]
    assert command_names == sorted(command_names)
    assert skill_names == sorted(skill_names)


def test_a_persons_own_skills_that_load_are_offered_to_them_alone(
    custom_skills_root, member_user, admin_user, monkeypatch
):
    monkeypatch.setattr("skills.catalog.SkillArchive.is_missing", lambda digest: False)
    for owner, name in ((member_user, "mine"), (member_user, "alpha-skill"), (admin_user, "theirs")):
        Skill.objects.create(
            name=name, scope=SkillScope.USER, user=owner, description="Own", size_bytes=1, file_count=1
        )

    rows = {row["name"]: row["description"] for row in composer_command_rows(member_user) if row["kind"] == "skill"}

    assert rows == {"alpha-skill": "first alphabetically", "mine": "Own", "zeta-skill": "last alphabetically"}


class TestPlugins:
    FILES = plugin_json(name="demo") | {
        "skills/hello/SKILL.md": skill("Says hello"),
        "skills/hidden/SKILL.md": skill("Only the model", user_invocable="false"),
        "skills/typed/SKILL.md": skill("Only people", disable_model_invocation="true"),
        "commands/greet.md": skill("Greets"),
    }

    def test_the_persons_plugin_rows_follow_the_others(self, custom_skills_root, member_user):
        install(member_user, self.FILES)

        rows = composer_command_rows(member_user)

        assert rows[: len(rows) - 3] == composer_command_rows(NOBODY)
        assert rows[-3:] == [
            {"name": "demo:hello", "description": "Says hello", "kind": "skill", "plugin": "demo"},
            {"name": "demo:typed", "description": "Only people", "kind": "skill", "plugin": "demo"},
            {"name": "demo:greet", "description": "Greets", "kind": "command", "plugin": "demo"},
        ]

    def test_an_on_demand_plugin_has_rows_and_a_disabled_one_none(self, member_user):
        install(member_user, self.FILES, name="picked", status="on-demand")
        install(member_user, self.FILES, name="off", status="disabled")

        assert {row.get("plugin") for row in composer_command_rows(member_user)} == {None, "picked"}

    def test_another_persons_rows_and_a_removed_plugins_are_absent(self, member_user, admin_user):
        plugin = install(member_user, self.FILES)
        assert composer_command_rows(admin_user) == composer_command_rows(NOBODY)

        plugin.delete()
        assert composer_command_rows(member_user) == composer_command_rows(NOBODY)

    def test_offers_only_the_global_plugin_of_two_that_share_a_name(self, member_user, admin_user):
        install(member_user, self.FILES)
        install_for_everyone(admin_user, plugin_json(name="demo") | {"skills/shared/SKILL.md": skill("Shared")})

        rows = [row["name"] for row in composer_command_rows(member_user) if row["name"].startswith("demo:")]
        assert rows == ["demo:shared"]
