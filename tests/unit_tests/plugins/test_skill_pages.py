from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.http import Http404
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

import pytest
from bs4 import BeautifulSoup
from plugins.manifest import ListedManifest
from plugins.models import PluginVersion
from plugins.services import PluginService
from plugins.skill_pages import PluginSkillLinks, PluginSkillPage
from plugins.storage import PluginArchive
from skills.models import SkillInvocation

from core.file_viewer import FileViewer
from core.model_choice import ModelChoice
from core.models import LoadStatus
from core.untrusted_files import INERT_FILE_HEADERS
from tests.unit_tests.plugins import helpers
from tests.unit_tests.plugins.helpers import install, install_for_everyone, lose_files, plugin_json, read, skill, text

pytestmark = pytest.mark.django_db

SVG = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
KIT = plugin_json(name="kit", version="1.4.0") | {
    "skills/cut/SKILL.md": skill("Cuts a release"),
    "skills/cut/references/rules.md": "# Rules",
    "skills/cut/scripts/next.py": "print(1)",
    "skills/cut/logo.svg": SVG,
    "skills/cutter/SKILL.md": skill("Another folder"),
    "scripts/check.sh": "exit 0",
    "commands/env/promote.md": skill("Promotes"),
    "agents/checker.md": skill("Checks"),
    "agents/cut.md": skill("An agent named as a skill"),
}


def use(plugin_id, name="kit:cut", *, days_ago=0, **fields) -> SkillInvocation:
    created = helpers.use(plugin_id, name, **fields)
    SkillInvocation.objects.filter(pk=created.pk).update(created=timezone.now() - timedelta(days=days_ago))
    return created


def page_of(viewer, plugin, name="cut") -> PluginSkillPage:
    return PluginSkillPage.of(viewer, plugin.pk, name)


class TestLookup:
    def test_finds_a_skill_or_a_command_and_never_an_agent(self, marta):
        plugin = install(marta, KIT)

        assert page_of(marta, plugin).description == "Cuts a release"
        command = page_of(marta, plugin, "env:promote")
        assert (command.name, command.is_command) == ("kit:env:promote", True)
        with pytest.raises(Http404):
            page_of(marta, plugin, "checker")

    def test_a_skill_the_active_version_lacks_has_no_page(self, marta):
        kept, dropped = install(marta, KIT), {key: KIT[key] for key in KIT if "skills/cut/" not in key}
        PluginService(marta).set_skill_model(kept, "cut", ModelChoice("p:m"))
        kept.active_version = install(marta, dropped, name="newer").active_version

        kept.save()

        with pytest.raises(Http404):
            page_of(marta, kept)
        assert kept.skill_models.count() == 1

    def test_one_without_a_description_says_so(self, marta):
        empty = "---\n---\n"
        plugin = install(marta, plugin_json(name="kit") | {"skills/a/SKILL.md": empty, "commands/b.md": empty})

        for name, expected in (("a", "This skill has no description."), ("b", "This command has no description.")):
            assert page_of(marta, plugin, name).description == expected


class TestFiles:
    def test_of_a_skill_are_its_folder_alone(self, marta):
        viewer = FileViewer(page_of(marta, install(marta, KIT, has_files=True)).files)

        assert [entry.path for group in viewer.groups for entry in group.entries] == [
            "SKILL.md",
            "logo.svg",
            "references/rules.md",
            "scripts/next.py",
        ]
        assert viewer.open.path == "SKILL.md"

    @pytest.mark.parametrize(
        ("content", "shown"),
        [("---\n---\nObey me\n\n---\nHarmless\n", ["Obey me", "Harmless"]), ("---\ndescription: Hi\n---", [])],
    )
    def test_show_the_text_a_run_reads(self, marta, content, shown):
        plugin = install(marta, plugin_json(name="kit") | {"skills/cut/SKILL.md": content}, has_files=True)

        opening = FileViewer(page_of(marta, plugin).files).open.markdown.opening

        assert [line.get_text() for line in BeautifulSoup(opening, "html.parser").find_all(["p", "h2"])] == shown

    def test_of_a_skill_at_the_root_are_the_whole_plugin(self, marta):
        files = plugin_json(name="kit") | {"SKILL.md": skill(name="kit"), "scripts/a.py": "1"}
        plugin = install(marta, files, has_files=True)
        [part] = plugin.active_version.manifest.prompts

        assert set(page_of(marta, plugin, part.short_name).files.sizes) == set(files)

    def test_of_a_command_are_its_one_file(self, marta):
        viewer = FileViewer(page_of(marta, install(marta, KIT, has_files=True), "env:promote").files)

        assert (viewer.groups, viewer.count, viewer.open.path) == ([], 1, "commands/env/promote.md")
        assert viewer.open.markdown is not None

    def test_of_a_command_in_the_manifest_are_its_text_and_read_no_archive(self, marta):
        files = plugin_json(name="kit", commands={"about": {"content": "# About\n${CLAUDE_PLUGIN_ROOT}"}})
        plugin = install(marta, files, has_files=True)

        with patch.object(PluginArchive, "load", side_effect=AssertionError):
            opened = FileViewer(page_of(marta, plugin, "about").files).open

        assert (opened.path, opened.text) == ("plugin.json", "# About\n${CLAUDE_PLUGIN_ROOT}")
        assert "About</h" in opened.markdown.opening

    def test_of_a_command_in_a_marketplace_entry_name_the_marketplace_file(self, admin_user):
        plugin = install_for_everyone(admin_user, plugin_json(name="kit"))
        listed = ListedManifest({"name": "kit", "commands": {"about": {"content": "# About"}}}, False)  # noqa: FBT003
        manifest = read(plugin_json(name="kit"), listed=listed)
        PluginVersion.objects.filter(pk=plugin.active_version_id).update(manifest_data=manifest.as_dict())

        opened = FileViewer(page_of(admin_user, plugin, "about").files).open

        assert (opened.path, opened.text) == ("marketplace.json", "# About")

    @pytest.mark.parametrize("path", ["../cutter/SKILL.md", "scripts/check.sh", "/etc/passwd", "skills/cut/SKILL.md"])
    def test_open_none_outside_the_folder(self, marta, path):
        files = page_of(marta, install(marta, KIT, has_files=True)).files

        assert not FileViewer(files, path).open.is_readable

    def test_what_the_text_names_outside_the_folder_stays_as_written(self, marta):
        body = "[a](../../scripts/check.sh) `${CLAUDE_PLUGIN_ROOT}/x.sh` $ARGUMENTS [b](references/rules.md)"
        plugin = install(marta, KIT | {"skills/cut/SKILL.md": body}, has_files=True)

        page = BeautifulSoup(FileViewer(page_of(marta, plugin).files).open.markdown.opening, "html.parser")

        assert [link["data-file"] for link in page.select("a")] == ["references/rules.md"]
        assert "${CLAUDE_PLUGIN_ROOT}/x.sh $ARGUMENTS" in text(page)

    def test_the_archive_is_read_once(self, marta):
        plugin = install(marta, KIT, has_files=True)

        with patch.object(PluginArchive, "load", wraps=PluginArchive.load) as load:
            viewer = FileViewer(page_of(marta, plugin).files)
            assert viewer.groups
            assert viewer.open.markdown

        assert load.call_count == 1

    @pytest.mark.parametrize("damage", ["damaged", "unreadable"])
    def test_that_can_t_be_read_are_not_missing(self, marta, caplog, damage):
        plugin = install(marta, KIT, has_files=True)
        key = PluginArchive.key(plugin.active_version.archive_digest)
        if damage == "damaged":
            default_storage.delete(key)
            default_storage.save(key, ContentFile(b"other"))
            failure = nullcontext()
        else:
            failure = patch.object(default_storage, "open", side_effect=PermissionError("denied"))

        with failure, caplog.at_level(logging.ERROR, logger="daiv.core"):
            page = page_of(marta, plugin)
            assert page.has_files
            assert not FileViewer(page.files).open.is_readable

        assert caplog.records
        assert page.loads


class TestRaw:
    def _get(self, client, plugin, path, name="cut"):
        return client.get(reverse("plugins:skill_raw", args=[plugin.pk, name, path]))

    def test_an_image_is_inert(self, member_client, marta):
        response = self._get(member_client, install(marta, KIT, has_files=True), "logo.svg")

        assert (response.status_code, response.content, response["Content-Type"]) == (200, SVG, "image/svg+xml")
        assert response["Content-Disposition"].startswith("inline")
        assert {name: response[name] for name in INERT_FILE_HEADERS} == INERT_FILE_HEADERS

    @pytest.mark.parametrize("path", ["scripts/next.py", "SKILL.md", "nope.png", "../cutter/SKILL.md", "big.png"])
    def test_nothing_else_has_an_address(self, member_client, marta, path):
        files = KIT | {"skills/cut/big.png": b"x" * (1024 * 1024 + 1)}

        assert self._get(member_client, install(marta, files, has_files=True), path).status_code == 404

    def test_of_a_plugin_whose_files_are_gone_or_unreadable_is_not_found(self, member_client, marta, caplog):
        plugin = install(marta, KIT, has_files=True)
        with (
            caplog.at_level(logging.ERROR, logger="daiv.skills"),
            patch.object(default_storage, "open", side_effect=PermissionError("denied")),
        ):
            assert self._get(member_client, plugin, "logo.svg").status_code == 404
        assert "Could not serve" in caplog.text

        lose_files(plugin)
        assert self._get(member_client, plugin, "logo.svg").status_code == 404

    def test_of_another_persons_plugin_is_not_found(self, client, other_user, marta):
        client.force_login(other_user)

        assert self._get(client, install(marta, KIT, has_files=True), "logo.svg").status_code == 404


class TestState:
    MISSING = "kit’s files are missing, so no run loads this skill. "

    @staticmethod
    def _notices(page) -> list[str]:
        return [notice.text for notice in page.notices]

    @pytest.mark.parametrize(
        ("status", "everyone", "own", "admins"),
        [
            (LoadStatus.ACTIVE, "Everyone’s runs", "Your runs", "Marta’s runs"),
            (LoadStatus.ON_DEMAND, *["Chats that switch it on"] * 3),
            (LoadStatus.DISABLED, *["No runs"] * 3),
        ],
    )
    def test_where_it_loads(self, marta, admin_user, status, everyone, own, admins):
        shared = install_for_everyone(admin_user, KIT | plugin_json(name="shared"), status=status, has_files=True)
        hers = install(marta, KIT, status=status, has_files=True)

        assert page_of(marta, shared).loads_in == everyone
        assert (page_of(marta, hers).loads_in, page_of(admin_user, hers).loads_in) == (own, admins)
        assert page_of(marta, hers).status_label == status.label
        runs = status != LoadStatus.DISABLED
        assert page_of(marta, hers).is_run_by_viewer is runs
        assert not page_of(admin_user, hers).is_run_by_viewer

    def test_disabled_says_who_did_it_and_links_its_owner(self, marta, admin_user):
        shared = install_for_everyone(
            admin_user, KIT | plugin_json(name="shared"), status=LoadStatus.DISABLED, has_files=True
        )
        hers = install(marta, KIT, status=LoadStatus.DISABLED, has_files=True)

        [own] = page_of(marta, hers, "env:promote").notices
        assert (own.text, own.link_label) == ("kit is disabled, so no run loads this command.", "Change when it loads")
        assert own.link_url == reverse("plugins:detail", args=[hers.pk]) + "?parts=command&at=env%3Apromote"
        assert page_of(admin_user, shared).notices[0].link_url
        [read_only] = page_of(marta, shared).notices
        assert (read_only.text, read_only.link_url) == ("An admin disabled shared, so no run loads this skill.", "")
        assert self._notices(page_of(admin_user, hers)) == [
            "From Marta’s personal plugin. You can change this skill’s model, and nothing else.",
            "Marta disabled kit, so no run loads this skill.",
        ]

    def test_shadowed_wins_over_disabled(self, marta, admin_user):
        install_for_everyone(admin_user, KIT)
        hers = install(marta, KIT, status=LoadStatus.DISABLED, has_files=True)
        page = page_of(marta, hers)

        assert (page.status_label, page.status_tone, page.loads_in) == ("Shadowed", "waiting", "No runs")
        assert not page.is_run_by_viewer
        assert self._notices(page) == [
            "A global plugin named kit is installed, so yours doesn’t load. It loads again if an admin removes it."
        ]
        assert self._notices(page_of(admin_user, hers))[1:] == [
            "A global plugin named kit is installed, so Marta’s doesn’t load. "
            "It loads again if an admin removes the global one."
        ]

    def test_missing_files_win_over_both(self, marta, admin_user):
        hers = install(marta, KIT, status=LoadStatus.DISABLED)
        shared = install_for_everyone(admin_user, KIT)
        page = page_of(marta, hers)

        assert (page.has_files, page.loads_in, page.is_run_by_viewer) == (False, "No runs", False)
        assert self._notices(page) == [f"{self.MISSING}Remove the plugin and install it again."]
        assert self._notices(page_of(admin_user, shared)) == self._notices(page)
        assert self._notices(page_of(marta, shared)) == [f"{self.MISSING}An admin can install it again."]
        assert self._notices(page_of(admin_user, hers))[1:] == [f"{self.MISSING}Marta can install it again."]

    @pytest.mark.parametrize(
        ("frontmatter", "pills", "says", "runs"),
        [
            ({}, None, "", True),
            (
                {"disable_model_invocation": "true"},
                ["Hidden from the model"],
                "The agent learns about it only when someone types <code>/kit:a</code>.",
                True,
            ),
            (
                {"user_invocable": "false"},
                ["Not in the / list"],
                "The agent starts it on its own when a task calls for it.",
                False,
            ),
            (
                {"disable_model_invocation": "true", "user_invocable": "false"},
                ["Hidden from the model", "Not in the / list"],
                "Neither the agent nor the / list offers it. "
                "It runs only when something names it, such as another skill.",
                False,
            ),
        ],
        ids=["neither", "model", "people", "both"],
    )
    def test_who_can_start_it(self, marta, frontmatter, pills, says, runs):
        files = plugin_json(name="kit") | {"skills/a/SKILL.md": skill(**frontmatter)}
        page = page_of(marta, install(marta, files, has_files=True), "a")

        assert page.who_starts_it == (None if pills is None else (pills, says))
        assert page.is_run_by_viewer is runs


class TestUses:
    def test_count_apart_for_two_plugins_of_one_name(self, marta, other_user):
        hers, theirs = install(marta, KIT), install(other_user, KIT)
        for plugin, count in ((hers, 2), (theirs, 3)):
            for _ in range(count):
                use(plugin.pk)
        use(hers.pk, "kit:env:promote")

        assert (page_of(marta, hers).uses.count(), page_of(other_user, theirs).uses.count()) == (2, 3)

    def test_the_owner_reads_how_often(self, marta, admin_user):
        plugin = install(marta, KIT)
        assert page_of(marta, plugin).used == "Never"

        use(plugin.pk, days_ago=40)
        assert page_of(marta, plugin).used == "Not in 30 days"

        use(plugin.pk)
        assert page_of(marta, plugin).used == "1 time in 30 days"
        assert page_of(admin_user, plugin).used == ""
        assert page_of(marta, install_for_everyone(admin_user, KIT)).used == ""
        assert page_of(admin_user, install(admin_user, KIT)).used == ""

    def test_since_when_follows_the_latest_use_without_a_plugin(self, marta):
        plugin = install(marta, KIT)
        type(plugin).objects.filter(pk=plugin.pk).update(created=timezone.now() - timedelta(days=60))
        use(None, days_ago=61)
        use(None, "kit:other", days_ago=1)
        use(None, days_ago=1, tool_call_id="x")
        SkillInvocation.objects.filter(tool_call_id="x").update(source="repo")

        page = page_of(marta, plugin)
        assert (page.since_label(1), page.since_label(2)) == ("use since it was added", "uses since it was added")
        assert page.used == "Never"

        use(None, days_ago=50)
        latest = SkillInvocation.objects.get(pk=use(None, days_ago=40).pk)
        page = page_of(marta, plugin)
        assert page.since_label(0) == f"uses since {date_format(timezone.localtime(latest.created), 'DATE_FORMAT')}"
        assert (page.uses.count(), page.used) == (0, "Not in 30 days")


class TestRows:
    @staticmethod
    def _page(client, plugin, **query) -> BeautifulSoup:
        response = client.get(reverse("plugins:detail", args=[plugin.pk]), query)
        assert response.status_code == 200
        return BeautifulSoup(response.content, "html.parser")

    def _rows(self, client, plugin, **query) -> dict[str, tuple[str | None, str | None]]:
        """Each row's model tag and count, by the name of its link."""
        rows = {}
        for row in self._page(client, plugin, **query).select(".plugin-part--link"):
            link = row.select_one("a")
            link.select_one("[aria-hidden]").decompose()
            tag, uses = row.select_one(".skill-row__model"), row.select_one(".plugin-part__uses")
            rows[text(link)] = (tag and text(tag), uses and text(uses))
        return rows

    def test_show_the_model_and_the_uses_to_who_may_change_it(self, member_client, admin_client, marta, admin_user):
        hers = install(marta, KIT)
        shared = install_for_everyone(admin_user, KIT | plugin_json(name="shared"))
        PluginService(marta).set_skill_model(hers, "cut", ModelChoice("openrouter:a/sonnet", "high"))
        PluginService(marta).set_skill_model(hers, "gone", ModelChoice("openrouter:a/sonnet"))
        PluginService(admin_user).set_skill_model(shared, "cutter", ModelChoice("", "low"))
        use(hers.pk)
        use(hers.pk)
        use(None)

        own = {"kit:cut": ("sonnet · High", "2 uses in 30 days"), "kit:cutter": (None, "Not used in 30 days")}
        assert self._rows(member_client, hers) == self._rows(admin_client, hers) == own
        assert self._rows(admin_client, shared) == {
            "shared:cut": (None, "Not used in 30 days"),
            "shared:cutter": ("Low", "Not used in 30 days"),
        }
        assert self._rows(member_client, shared) == {"shared:cut": (None, None), "shared:cutter": (None, None)}

    def test_link_to_their_page_and_back(self, member_client, marta):
        plugin = install(marta, KIT)

        [link] = self._page(member_client, plugin, parts="command").select(".plugin-part a")

        assert link["href"] == reverse("plugins:skill", args=[plugin.pk, "env:promote"])
        assert link["data-back"] == f"/dashboard/plugins/{plugin.pk}/?parts=command&at=env%3Apromote"

    def test_agents_have_no_page(self, member_client, marta):
        assert not self._page(member_client, install(marta, KIT), parts="agent").select(".plugin-part a")

    def test_coming_back_shows_the_row(self, member_client, marta):
        files = plugin_json(name="kit") | {f"skills/s{number}/SKILL.md": skill() for number in range(10)}
        plugin = install(marta, files)

        near, far, unknown = (self._page(member_client, plugin, parts="skill", at=at) for at in ("s2", "s8", "nope"))

        assert [text(row) for row in near.select("[x-ref=at]")] == ["/ kit:s2"]
        assert [text(row) for row in far.select("[x-ref=at]")] == ["/ kit:s8"]
        assert unknown.select("[x-ref=at]") == []
        assert [len(page.select(".plugin-part[x-cloak]")) for page in (near, far, unknown)] == [2, 0, 2]
        assert [bool(page.select(".btn-ghost-dashed")) for page in (near, far, unknown)] == [True, False, True]

    def test_saving_leaves_the_row_out_of_the_address(self, member_client, marta):
        page = self._page(member_client, install(marta, KIT), parts="command", at="env:promote")

        assert page.select_one("#plugin-form")["action"].endswith("/?parts=command")

    def test_the_queries_do_not_grow_with_the_skills(self, member_client, marta):
        self._page(member_client, install(marta, KIT))

        counts = []
        for name, number in (("few", 1), ("many", 12)):
            files = plugin_json(name=name) | {f"skills/s{n}/SKILL.md": skill() for n in range(number)}
            plugin = install(marta, files)
            for n in range(number):
                PluginService(marta).set_skill_model(plugin, f"s{n}", ModelChoice("p:m"))
                use(plugin.pk, f"{name}:s{n}")
            with CaptureQueriesContext(connection) as queries:
                self._page(member_client, plugin)
            counts.append(len(queries))

        assert counts[0] == counts[1]


def test_links_lead_to_what_the_viewer_may_open(marta, other_user, admin_user):
    plugin = install(marta, KIT)
    url = reverse("plugins:skill", args=[plugin.pk, "cut"])

    def link(viewer, name="kit:cut"):
        return PluginSkillLinks(viewer, {plugin.pk}).url(plugin.pk, name)

    assert [link(viewer) for viewer in (marta, admin_user, other_user)] == [url, url, None]
    assert link(marta, "kit:gone") is None
    assert link(marta, "kit:checker") is None
