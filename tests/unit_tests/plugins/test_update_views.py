"""What the plugin's page and the list say about updates, and what their owner can do about them."""

from __future__ import annotations

from datetime import UTC, datetime

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

import pytest
from bs4 import BeautifulSoup
from django_tasks_db.models import DBTaskResult
from plugins.models import ChangeReason, Marketplace, MarketplaceChange, Plugin, PluginVersion, RefreshState
from plugins.reasons import Code, Reason

from core.models import LoadStatus
from tests.unit_tests.plugins.helpers import (
    SERVERS,
    entry,
    install,
    install_for_everyone,
    install_listed,
    marketplace_json,
    plugin_json,
    read,
    skill,
    soup,
    store_marketplace,
    text,
    toasts,
)

pytestmark = pytest.mark.django_db

UPDATE = "[data-testid=plugin-update-banner]"
FAILURE = "[data-testid=plugin-refresh-banner]"
CHECKS = "[data-testid=plugin-checks]"
REGION = {"type": "string", "title": "Region", "description": "d", "required": True}
COUNT = {"type": "number", "title": "Count", "description": "d", "required": True}
NOT_FOUND = Reason.of(Code.NOT_FOUND).as_dict()


def files(**manifest) -> dict[str, str]:
    return plugin_json(**manifest) | {"skills/a/SKILL.md": skill()}


def hold(plugin: Plugin, **manifest) -> Plugin:
    """``plugin`` with an update held that declares ``manifest``."""
    held = read(files(**{"name": plugin.name} | manifest))
    plugin.held_version = PluginVersion.objects.create(
        plugin=plugin,
        commit="b" * 40,
        archive_digest="b" * 96,
        manifest_digest=held.digest,
        manifest_data=held.as_dict(),
    )
    plugin.save()
    return plugin


def store_rename(plugin: Plugin, old_name: str, marketplace: str = "team-marketplace") -> MarketplaceChange:
    return MarketplaceChange.objects.create(
        plugin=plugin,
        old_name=old_name,
        new_name=plugin.name,
        marketplace_name=marketplace,
        reason=ChangeReason.ENTRY_RENAMED,
    )


def page_of(client, plugin: Plugin) -> BeautifulSoup:
    return BeautifulSoup(client.get(url(plugin)).content, "html.parser")


def url(plugin: Plugin, name: str = "detail") -> str:
    return reverse(f"plugins:{name}", args=[plugin.pk])


@pytest.fixture
def followed(member_user, repository, git_server):
    """A member's plugin, 1.0.0, up to date with the repository it follows."""
    commit = repository.commit(files(version="1.0.0"))
    plugin = install(member_user, files(version="1.0.0"), url=git_server.url("owner/repo"))
    PluginVersion.objects.update(commit=commit)
    return Plugin.objects.get(pk=plugin.pk)


class TestBanner:
    def test_lists_what_waits_for_approval(self, member_client, member_user):
        plugin = hold(install(member_user, files(version="1.0.0")), version="1.1.0", mcpServers=SERVERS)

        banner = page_of(member_client, plugin).select_one(UPDATE)

        assert text(banner.select_one(".notice__title")) == (
            "1.1.0 is waiting for your approval. hookify keeps running 1.0.0 until you approve."
        )
        assert [text(line) for line in banner.select("li")] == ["Adds the MCP server docs, which connects to docs.test"]
        assert text(banner.select_one("button")) == "Approve update"
        assert banner["role"] == "status"

    def test_asks_for_each_missing_value(self, member_client, member_user):
        plugin = hold(
            install(member_user, files(version="1.0.0")), version="1.1.0", userConfig={"r": REGION, "c": COUNT}
        )

        banner = page_of(member_client, plugin).select_one(UPDATE)

        assert text(banner.select_one(".notice__title")) == (
            "1.1.0 needs a value for Region, Count before it runs. hookify keeps running 1.0.0."
        )
        assert [field["name"] for field in banner.select("input[type=text]")] == ["held-r", "held-c"]
        assert [text(error) for error in banner.select(".field-error")] == ["", ""]
        assert text(banner.select_one("button")) == "Save and update"

    def test_is_one_for_both(self, member_client, member_user):
        plugin = hold(
            install(member_user, files(version="1.0.0")), version="1.1.0", mcpServers=SERVERS, userConfig={"r": REGION}
        )

        [banner] = page_of(member_client, plugin).select(UPDATE)

        assert text(banner.select_one(".notice__title")) == (
            "1.1.0 is waiting for your approval and a value for Region. hookify keeps running 1.0.0."
        )
        assert text(banner.select_one("button")) == "Save and approve update"

    def test_tells_two_versions_of_one_label_apart(self, member_client, member_user):
        plugin = hold(install(member_user, files(version="1.0.0")), version="1.0.0", mcpServers=SERVERS)

        title = text(page_of(member_client, plugin).select_one(f"{UPDATE} .notice__title"))

        assert title.startswith("1.0.0 (bbbbbbbbbbbb) is waiting for your approval.")

    @pytest.mark.parametrize(
        ("state", "title"),
        [
            (RefreshState.FAILED, "Couldn’t check for updates: not found."),
            (RefreshState.ACCESS_LOST, "You no longer have access to group/repo, so hookify stopped updating."),
            (
                RefreshState.REPOSITORY_CHANGED,
                "The source now leads to a different repository, so hookify stopped updating.",
            ),
        ],
    )
    def test_says_why_no_update_comes(self, member_client, member_user, state, title):
        reason = NOT_FOUND if state == RefreshState.FAILED else None
        plugin = install(member_user, files(), repository_path="group/repo", refresh_state=state, refresh_reason=reason)

        banner = page_of(member_client, plugin).select_one(FAILURE)

        assert text(banner.select_one(".notice__title")) == title
        assert ("DAIV tries again at" in text(banner)) == (state == RefreshState.FAILED)

    def test_says_daiv_lost_access_to_a_global_plugins_repository(self, admin_client, admin_user):
        plugin = install_for_everyone(
            admin_user, files(), repository_path="group/repo", refresh_state=RefreshState.ACCESS_LOST
        )

        assert text(page_of(admin_client, plugin).select_one(f"{FAILURE} .notice__title")) == (
            "DAIV can no longer read group/repo, so hookify stopped updating."
        )

    def test_nobody_else_sees_one_nor_refresh(self, member_client, admin_client, member_user, admin_user):
        failed = {"refresh_state": RefreshState.FAILED, "refresh_reason": NOT_FOUND}
        everyones = hold(install_for_everyone(admin_user, files(name="shared"), **failed), mcpServers=SERVERS)
        personal = hold(install(member_user, files(), **failed), mcpServers=SERVERS)

        for client, plugin in ((member_client, everyones), (admin_client, personal)):
            page = page_of(client, plugin)
            assert page.select(f"{UPDATE}, {FAILURE}, form[action$='/refresh/']") == []


class TestRail:
    def test_says_when_it_checks(self, member_client, member_user):
        plugin = install(member_user, files(), checked_at=timezone.now() - timezone.timedelta(minutes=12))
        page = page_of(member_client, plugin)

        assert text(page.select_one(CHECKS)).replace("\xa0", " ") == "Checked 12 minutes ago · Checks every 30 minutes"
        assert page.select_one("form[action$='/refresh/']")

    @pytest.mark.parametrize("pin", [{"ref": "a" * 40}, {"sha256": "ab" * 32}])
    def test_a_pinned_source_has_no_refresh(self, member_client, member_user, pin):
        plugin = install(member_user, files(), **pin)
        page = page_of(member_client, plugin)

        assert text(page.select_one(CHECKS)) == "Pinned · doesn’t update"
        assert "/refresh/" not in str(page)
        assert "/refresh/" not in member_client.get(reverse("plugins:list")).content.decode()
        assert member_client.post(url(plugin, "refresh")).status_code == 400


class TestRefresh:
    def _refresh(self, client, plugin) -> list[tuple[str, str]]:
        response = client.post(url(plugin, "refresh"))
        assert response.url == url(plugin, "refreshed")
        landed = client.get(response.url)
        assert landed.url == url(plugin)
        return toasts(landed)

    def test_says_it_updated(self, member_client, followed, repository):
        repository.commit(files(version="1.1.0"))

        assert self._refresh(member_client, followed) == [
            ("success", "Updated hookify to 1.1.0. Runs that start from now on use it.")
        ]

    def test_says_it_is_up_to_date(self, member_client, followed):
        assert self._refresh(member_client, followed) == [("success", "hookify is up to date.")]

    @pytest.mark.parametrize(
        ("update", "expected"),
        [
            ({"mcpServers": SERVERS}, "hookify 1.1.0 is waiting for your approval."),
            ({"userConfig": {"r": REGION}}, "hookify 1.1.0 needs a value for Region."),
        ],
    )
    def test_says_the_update_waits(self, member_client, followed, repository, update, expected):
        repository.commit(files(version="1.1.0", **update))

        assert self._refresh(member_client, followed) == [("warning", expected)]

    def test_says_it_failed(self, member_client, followed, repository):
        repository.bare.rename(repository.bare.with_name("moved.git"))

        assert self._refresh(member_client, followed) == [("error", "Couldn’t refresh hookify: not found.")]

    def test_a_changed_repository_is_not_fetched(self, member_client, followed, git_server):
        Plugin.objects.update(refresh_state=RefreshState.REPOSITORY_CHANGED)

        assert self._refresh(member_client, followed) == [
            ("error", "Couldn’t refresh hookify: the source now leads to a different repository.")
        ]
        assert git_server.requests == []

    @pytest.mark.usefixtures("database_task_backend")
    def test_the_page_follows_one_still_going(self, member_client, followed):
        member_client.post(url(followed, "refresh"))
        assert toasts(member_client.get(url(followed, "refreshed"))) == []

        page = page_of(member_client, followed)
        button = page.select_one("form[action$='/refresh/'] button")
        assert (text(button), button.has_attr("disabled")) == ("Checking…", True)
        assert url(followed, "refresh") in page.select_one("[x-data^=pluginPage]")["x-data"].replace("\\u002D", "-")
        assert member_client.get(url(followed, "refresh")).json() == {"status": "running"}

        Plugin.objects.update(checked_at=timezone.now())

        assert member_client.get(url(followed, "refresh")).json() == {
            "status": "done",
            "url": url(followed, "refreshed"),
            "level": "success",
            "message": "hookify is up to date.",
        }
        assert not page_of(member_client, followed).select_one("form[action$='/refresh/'] button").has_attr("disabled")

    @pytest.mark.usefixtures("database_task_backend")
    def test_a_second_click_queues_nothing_more(self, member_client, followed):
        member_client.post(url(followed, "refresh"))
        member_client.post(url(followed, "refresh"))

        [queued] = DBTaskResult.objects.all()
        assert queued.queue_name == "interactive"

    @pytest.mark.usefixtures("database_task_backend")
    def test_a_person_holds_one_interactive_worker(self, member_client, member_user, followed, git_server):
        others = [
            install(member_user, files(name=name), url=git_server.url(f"owner/{name}")) for name in ("two", "three")
        ]
        member_client.post(url(followed, "refresh"))
        member_client.post(url(others[0], "refresh"))
        Plugin.objects.filter(pk=followed.pk).update(checked_at=timezone.now())
        member_client.post(url(others[1], "refresh"))

        queues = DBTaskResult.objects.order_by("enqueued_at").values_list("queue_name", flat=True)
        assert list(queues) == ["interactive", "default", "interactive"]

    @pytest.mark.usefixtures("database_task_backend")
    def test_one_no_worker_finished_reads_as_failed(self, member_client, followed):
        member_client.post(url(followed, "refresh"))
        cache.delete(f"plugins:refresh:{followed.pk}")

        assert toasts(member_client.get(url(followed, "refreshed"))) == [
            ("error", "Couldn’t refresh hookify: DAIV couldn’t finish the check.")
        ]


class TestRelease:
    def _post(self, client, plugin, **fields):
        return client.post(url(plugin), {"held": plugin.held_version_id, **fields})

    def test_approving_activates_it(self, member_client, member_user):
        plugin = hold(install(member_user, files()), version="1.1.0", mcpServers=SERVERS)

        response = self._post(member_client, plugin, approve="1")

        assert toasts(response) == [("success", "Updated hookify to 1.1.0. Runs that start from now on use it.")]
        plugin.refresh_from_db()
        assert plugin.active_version.manifest.version == "1.1.0"
        assert not page_of(member_client, plugin).select(UPDATE)

    def test_approving_then_saving_the_value(self, member_client, member_user):
        plugin = hold(install(member_user, files()), version="1.1.0", mcpServers=SERVERS, userConfig={"r": REGION})

        response = self._post(member_client, plugin, approve="1", **{"held-r": ""})

        assert toasts(response) == [("warning", "Approved. 1.1.0 still waits for a value for Region.")]
        banner = page_of(member_client, plugin).select_one(UPDATE)
        assert banner.select("li") == []
        assert text(banner.select_one("button")) == "Save and update"

        response = self._post(member_client, plugin, **{"held-r": "eu"})

        assert toasts(response) == [("success", "Updated hookify to 1.1.0. Runs that start from now on use it.")]
        plugin.refresh_from_db()
        assert (plugin.active_version.manifest.version, plugin.option_values) == ("1.1.0", {"r": "eu"})

    @pytest.mark.parametrize(("value", "error"), [("", "Enter a value."), ("many", "Enter a number.")])
    def test_a_value_it_cannot_take_saves_nothing(self, member_client, member_user, value, error):
        plugin = hold(install(member_user, files()), userConfig={"c": COUNT})

        response = self._post(member_client, plugin, **{"held-c": value})

        assert response.status_code == 400
        banner = BeautifulSoup(response.content, "html.parser").select_one(UPDATE)
        assert text(banner.select_one(".field-error")) == error
        plugin.refresh_from_db()
        assert plugin.held_option_values is None

    def test_one_a_newer_update_replaced_is_not_approved(self, member_client, member_user):
        plugin = hold(install(member_user, files()), mcpServers=SERVERS)

        response = member_client.post(url(plugin), {"held": plugin.held_version_id + 1, "approve": "1"})

        assert toasts(response) == [("warning", "The update you were shown is no longer the one that waits.")]
        plugin.refresh_from_db()
        assert not plugin.held_is_approved

    def test_a_value_saved_with_the_options_can_release_it(self, member_client, member_user):
        plugin = install(member_user, files(userConfig={"r": REGION | {"required": False}}))
        hold(plugin, version="1.1.0", userConfig={"r": REGION})

        response = member_client.post(url(plugin), {"status": LoadStatus.ACTIVE, "option-r": "eu"})

        assert ("success", "Updated hookify to 1.1.0. Runs that start from now on use it.") in toasts(response)
        plugin.refresh_from_db()
        assert (plugin.held_version, plugin.option_values) == (None, {"r": "eu"})


class TestWhoMay:
    @pytest.mark.parametrize("ask", ["refresh", "refreshed", "release"])
    def test_who_sees_it_without_owning_it_is_refused(self, member_client, admin_client, member_user, admin_user, ask):
        everyones = hold(install_for_everyone(admin_user, files(name="shared")), mcpServers=SERVERS)
        personal = hold(install(member_user, files()), mcpServers=SERVERS)

        for client, plugin in ((member_client, everyones), (admin_client, personal)):
            assert self._ask(client, plugin, ask).status_code == 403
            plugin.refresh_from_db()
            assert (plugin.checked_at, plugin.held_is_approved) == (None, False)

    @pytest.mark.parametrize("ask", ["refresh", "refreshed", "release"])
    def test_who_does_not_see_it_finds_nothing(self, member_client, admin_user, ask):
        plugin = hold(install(admin_user, files()), mcpServers=SERVERS)

        assert self._ask(member_client, plugin, ask).status_code == 404
        plugin.refresh_from_db()
        assert (plugin.checked_at, plugin.held_is_approved) == (None, False)

    @staticmethod
    def _ask(client, plugin, ask):
        if ask == "release":
            return client.post(url(plugin), {"held": plugin.held_version_id, "approve": "1"})
        return client.post(url(plugin, "refresh")) if ask == "refresh" else client.get(url(plugin, "refreshed"))


class TestListStates:
    @pytest.fixture
    def states(self, member_user, admin_user):
        """A plugin in each state, by name, and a shadowed one whose last refresh failed."""
        failed = {"refresh_state": RefreshState.FAILED, "refresh_reason": NOT_FOUND}
        for name, fields in {"fine": {}, "failed": failed, "stopped": {"refresh_state": "access_lost"}}.items():
            install(member_user, files(name=name), **fields)
        hold(install(member_user, files(name="waiting"), **failed), mcpServers=SERVERS)
        hold(install(member_user, files(name="value")), mcpServers=SERVERS, userConfig={"r": REGION})
        install(member_user, files(name="shared"), status=LoadStatus.ON_DEMAND, **failed)
        install_for_everyone(admin_user, files(name="shared"), **failed)

    @staticmethod
    def _labels(client) -> tuple[list[tuple[str, str]], str]:
        page = BeautifulSoup(client.get(reverse("plugins:list")).content, "html.parser")
        rows = [
            (text(row.select_one(".schedule-row__name")), text(row.select_one(".mcp-row__state")))
            for row in page.select(".schedule-row")
        ]
        return sorted(rows), text(page.select_one(".list-summary"))

    def test_its_owner_reads_what_each_needs(self, states, member_client):
        labels, summary = self._labels(member_client)

        assert labels == [
            ("failed", "Refresh failed"),
            ("fine", "Active"),
            ("shared", "Active"),
            ("shared", "Shadowed by global shared"),
            ("stopped", "Not updating"),
            ("value", "Needs a value"),
            ("waiting", "Update waiting"),
        ]
        assert "2 active" in summary
        assert "1 on-demand" in summary
        assert "4 need attention" in summary

    def test_others_read_the_status_only(self, states, admin_client):
        labels, _ = self._labels(admin_client)

        assert {label for name, label in labels if name != "shared"} == {"Active"}


class TestMarketplacePlugin:
    """What an admin reads of a plugin installed from a marketplace that gets no updates."""

    MARKETPLACE = "https://gitlab.example.com/team/marketplace.git"
    NPM = {"code": "entry_npm", "params": {}}
    PROBLEMS = {
        "marketplace failed": (
            {"refresh_state": "failed", "refresh_reason": NOT_FOUND},
            {},
            "Refresh failed",
            "Couldn’t check for updates: team-marketplace couldn’t refresh, not found.",
            "Select Refresh to try now.",
            "team-marketplace couldn’t refresh, not found",
        ),
        "marketplace stopped": (
            {"refresh_state": "access_lost", "repository_path": "team/marketplace"},
            {},
            "Not updating",
            "team-marketplace stopped updating, so formatter did too.",
            "See the marketplace for why.",
            "team-marketplace stopped updating",
        ),
        "marketplace removed": (
            None,
            {},
            "Not updating",
            "The marketplace team-marketplace was removed, so formatter stopped updating.",
            "Add the marketplace again to resume its updates.",
            "the marketplace team-marketplace was removed",
        ),
        "failed": (
            {},
            {"refresh_state": "failed", "refresh_reason": {"code": "conflicting_manifests", "params": {}}},
            "Refresh failed",
            "Couldn’t check for updates: its plugin.json and its marketplace entry both list parts.",
            "Select Refresh to try now.",
            "its plugin.json and its marketplace entry both list parts",
        ),
        "another repository": (
            {},
            {"refresh_state": "repository_changed"},
            "Not updating",
            "team-marketplace now gets formatter from a different repository, so it stopped updating.",
            "Updates resume if it goes back. To follow it instead, remove the plugin and install it from the "
            "marketplace again.",
            "team-marketplace now gets formatter from a different repository",
        ),
        "another host": (
            {},
            {"refresh_state": "host_changed"},
            "Not updating",
            "team-marketplace now gets formatter from a different host, so it stopped updating.",
            "Updates resume if it goes back. To follow it instead, remove the plugin and install it from the "
            "marketplace again.",
            "team-marketplace now gets formatter from a different host",
        ),
        "access lost": (
            {},
            {"refresh_state": "access_lost", "repository_path": "team/tool"},
            "Not updating",
            "DAIV can no longer read team/tool, so formatter stopped updating.",
            "Updates resume once DAIV can read the repository again.",
            "DAIV can no longer read team/tool",
        ),
        "delisted": (
            {},
            {"refresh_state": "delisted"},
            "Not updating",
            "team-marketplace no longer lists formatter, so it stopped updating.",
            "Updates resume if the marketplace lists it again.",
            "team-marketplace no longer lists formatter",
        ),
        "entry unusable": (
            {},
            {"refresh_state": "entry_unusable", "refresh_reason": NPM},
            "Not updating",
            "DAIV can’t use team-marketplace’s entry for formatter, so it stopped updating: it’s an npm package, which "
            "DAIV doesn’t install.",
            "Updates resume once the marketplace fixes the entry.",
            "it’s an npm package, which DAIV doesn’t install",
        ),
        "new name taken": (
            {},
            {
                "refresh_state": "name_taken",
                "refresh_reason": {"code": "global_name_taken", "params": {"name": "tidier"}},
            },
            "Not updating",
            "team-marketplace renamed formatter to tidier, but another global plugin has that name.",
            "It keeps its old name and gets no updates. Remove the other tidier to let the rename through.",
            "team-marketplace renamed formatter to tidier, but another global plugin has that name",
        ),
        "renamed nowhere": (
            {},
            {"refresh_state": "renamed_nowhere"},
            "Not updating",
            "team-marketplace renamed formatter to a plugin it doesn’t list, so it stopped updating.",
            "Updates resume once the marketplace fixes the rename.",
            "team-marketplace renamed formatter to a plugin it doesn’t list",
        ),
    }

    def stopped(self, admin, marketplace_fields, plugin_fields) -> Plugin:
        marketplace = store_marketplace(entry(), **marketplace_fields or {})
        plugin = install_listed(admin, marketplace, "formatter", **plugin_fields)
        if marketplace_fields is None:
            marketplace.delete()
        return plugin

    @pytest.mark.parametrize("case", PROBLEMS)
    def test_says_why_and_what_brings_updates_back(self, admin_client, member_client, admin_user, case):
        marketplace_fields, plugin_fields, label, title, way_back, reason = self.PROBLEMS[case]
        plugin = self.stopped(admin_user, marketplace_fields, plugin_fields)

        [banner] = page_of(admin_client, plugin).select(FAILURE)
        rows = soup(admin_client.get(reverse("plugins:list")))
        members_rows = soup(member_client.get(reverse("plugins:list")))

        assert text(banner.select_one(".notice__title")) == title
        body = text(banner.select_one(".notice__body"))
        assert body.startswith("It keeps running 0123456789ab. ") or body.startswith("formatter keeps running")
        assert body.endswith(way_back)
        assert text(rows.select_one(".mcp-row__state")) == label
        assert "1 needs attention" in text(rows.select_one(".list-summary"))
        assert page_of(member_client, plugin).select(FAILURE) == []
        assert text(members_rows.select_one(".mcp-row__state")) == "Active"

        cache.set(f"plugins:refresh:{plugin.pk}", {"checked_at": "before", "version": plugin.active_version_id})
        assert toasts(admin_client.get(url(plugin, "refreshed"))) == [
            ("error", f"Couldn’t refresh formatter: {reason}.")
        ]

    def test_the_removed_ones_link_opens_the_form_filled_in(self, admin_client, admin_user):
        plugin = self.stopped(admin_user, None, {})
        [link] = page_of(admin_client, plugin).select(f"{FAILURE} a")
        page = soup(admin_client.get(link["href"]))
        assert page.select_one("input[name=repository]")["value"] == self.MARKETPLACE
        assert not page.select_one("input[name=ref]")["value"]

    def test_the_stopped_ones_link_opens_the_marketplace(self, admin_client, admin_user):
        plugin = self.stopped(admin_user, {"refresh_state": "access_lost"}, {})
        [link] = page_of(admin_client, plugin).select(f"{FAILURE} a")
        assert link["href"] == reverse("plugins:marketplace", args=[plugin.marketplace_id])

    def test_a_held_update_shows_first_and_gives_the_label(self, admin_client, admin_user):
        plugin = hold(self.stopped(admin_user, {}, {"refresh_state": "delisted"}), mcpServers=SERVERS)
        banners = page_of(admin_client, plugin).select(f"{UPDATE}, {FAILURE}")
        assert [banner["data-testid"] for banner in banners] == ["plugin-update-banner", "plugin-refresh-banner"]
        rows = soup(admin_client.get(reverse("plugins:list")))
        assert text(rows.select_one(".mcp-row__state")) == "Update waiting"

    def test_the_taken_names_link_opens_the_plugin_that_has_it(self, admin_client, admin_user):
        plugin = self.stopped(admin_user, *self.PROBLEMS["new name taken"][:2])
        other = install_for_everyone(admin_user, files(name="tidier"))
        [link] = page_of(admin_client, plugin).select(f"{FAILURE} a")
        assert (link["href"], text(link)) == (url(other), "tidier")

    def test_a_member_changes_nothing(self, member_client, admin_user, git_server):
        plugin = hold(self.stopped(admin_user, {}, {}), mcpServers=SERVERS)
        assert member_client.post(url(plugin, "refresh")).status_code == 403
        assert member_client.post(url(plugin), {"held": plugin.held_version_id, "approve": "1"}).status_code == 403
        plugin.refresh_from_db()
        assert (plugin.checked_at, plugin.held_is_approved) == (None, False)
        assert git_server.requests == []

    def test_refresh_reads_the_marketplace_first(self, admin_client, admin_user, git_server):
        repository = git_server.repository("team/marketplace")
        commit = repository.commit(marketplace_json(entry()) | {"plugins/formatter/skills/a/SKILL.md": skill()})
        address = git_server.url("team/marketplace")
        marketplace = store_marketplace(entry(), url=address, commit=commit)
        plugin = install_listed(admin_user, marketplace, "formatter", url=address, subdirectory="plugins/formatter")
        repository.commit(marketplace_json(entry(version="2.0.0")))

        landed = admin_client.get(admin_client.post(url(plugin, "refresh")).url)

        assert toasts(landed) == [("success", "Updated formatter to 2.0.0. Runs that start from now on use it.")]
        assert Marketplace.objects.get().commit != commit

    def test_the_list_reads_no_listing_and_asks_as_much_for_many(self, admin_client, admin_user):
        def queries(count: int) -> list[str]:
            for number in range(count):
                marketplace = store_marketplace(document={"name": f"m{Marketplace.objects.count()}"})
                plugin = install_listed(admin_user, marketplace, f"p{number}-{marketplace.name}")
                store_rename(plugin, "before")
            with CaptureQueriesContext(connection) as asked:
                admin_client.get(reverse("plugins:list"))
            return [query["sql"] for query in asked]

        queries(1)
        few, many = queries(1), queries(5)
        assert len(few) == len(many)
        assert not any('"document"' in sql for sql in many)


class TestRename:
    """What an admin reads of an update that renames a plugin, and everyone afterwards."""

    @pytest.fixture
    def held(self, admin_user):
        plugin = install_listed(admin_user, store_marketplace(entry()), "formatter", held_entry="tidier")
        return hold(plugin, name="tidier", version="1.1.0", mcpServers=SERVERS)

    def test_a_held_one_opens_the_changes_and_its_approval_says_so(self, admin_client, held):
        banner = page_of(admin_client, held).select_one(UPDATE)
        assert [text(line) for line in banner.select("li")] == [
            "Renames formatter to tidier",
            "Adds the MCP server docs, which connects to docs.test",
        ]
        response = admin_client.post(url(held), {"held": held.held_version_id, "approve": "1"})
        assert toasts(response) == [
            ("success", "formatter is now tidier, on 1.1.0. Runs that start from now on use it.")
        ]

    def test_a_refused_approval_keeps_the_banner_that_offers_it(self, admin_client, admin_user, held):
        install_for_everyone(admin_user, files(name="tidier"))
        response = admin_client.post(url(held), {"held": held.held_version_id, "approve": "1"})
        assert toasts(response) == [("warning", "formatter 1.1.0 is waiting for your approval.")]
        page = page_of(admin_client, held)
        update, failure = page.select(f"{UPDATE}, {FAILURE}")
        assert len(update.select("li")) == 2
        assert text(update.select_one("button")) == "Approve update"
        assert text(failure.select_one(".notice__title")) == (
            "team-marketplace renamed formatter to tidier, but another global plugin has that name."
        )

    def test_a_value_saved_with_the_settings_says_so(self, admin_client, admin_user):
        current = files(name="formatter", userConfig={"r": REGION | {"required": False}})
        plugin = install_for_everyone(admin_user, current, **store_marketplace(entry()).recorded_for("formatter"))
        hold(plugin, name="tidier", version="1.1.0", userConfig={"r": REGION})
        response = admin_client.post(url(plugin), {"status": LoadStatus.ACTIVE, "option-r": "eu"})
        assert ("success", "formatter is now tidier, on 1.1.0. Runs that start from now on use it.") in toasts(response)
        assert MarketplaceChange.objects.count() == 1
        assert not MarketplaceChange.objects.shown().exists()

    def test_setting_the_status_can_release_an_approved_one(self, admin_client, held):
        Plugin.objects.update(held_is_approved=True)
        response = admin_client.post(url(held, "set_status"), {"status": LoadStatus.ON_DEMAND})
        assert toasts(response) == [
            ("success", "Set tidier to On-demand."),
            ("success", "formatter is now tidier, on 1.1.0. Runs that start from now on use it."),
        ]

    def test_a_refresh_says_the_new_name(self, admin_client, team, formatter):
        team.publish(entry("tidier", source="./plugins/formatter"), text="New", renames={"formatter": "tidier"})
        landed = admin_client.get(admin_client.post(url(formatter, "refresh")).url)
        [(level, message)] = toasts(landed)
        assert level == "success"
        assert message.startswith("formatter is now tidier, on ")

    def test_everyone_reads_the_name_it_had_last(self, admin_client, member_client, admin_user):
        plugin = install_listed(admin_user, store_marketplace(entry()), "formatter")
        assert page_of(member_client, plugin).select("[data-testid=plugin-renamed]") == []
        store_rename(plugin, "first", "old-marketplace")
        change = store_rename(plugin, "second")
        MarketplaceChange.objects.filter(pk=change.pk).update(created=datetime(2026, 12, 3, 12, tzinfo=UTC))
        MarketplaceChange.objects.exclude(pk=change.pk).update(
            created=datetime(2026, 12, 1, 12, tzinfo=UTC), is_dismissed=True
        )
        for client in (admin_client, member_client):
            [line] = page_of(client, plugin).select("[data-testid=plugin-renamed]")
            assert text(line).startswith("Renamed from second by team-marketplace on ")
            assert "3" in text(line)


class TestRefreshThatRemoves:
    @pytest.fixture
    def dropped(self, team, formatter):
        team.publish(entry("other"), forceRemoveDeletedPlugins=True)
        return formatter

    def test_ends_on_the_list(self, admin_client, dropped):
        response = admin_client.post(url(dropped, "refresh"))
        assert not Plugin.objects.exists()
        landed = admin_client.get(response.url)
        assert landed.url == reverse("plugins:list")
        assert toasts(landed) == [("success", "Removed formatter.")]
        assert "formatter was removed on" in text(soup(admin_client.get(landed.url)))

    def test_the_page_that_follows_it_goes_there_too(self, admin_client, member_client, dropped):
        admin_client.post(url(dropped, "refresh"))
        assert admin_client.get(url(dropped, "refresh")).json() == {
            "status": "done",
            "url": url(dropped, "refreshed"),
            "level": "success",
            "message": "Removed formatter.",
        }
        for name in ("refresh", "refreshed"):
            assert member_client.get(url(dropped, name)).status_code == 404

    def test_one_nobody_asked_about_is_not_found(self, admin_client):
        for name in ("refresh", "refreshed"):
            assert admin_client.get(reverse(f"plugins:{name}", args=[999])).status_code == 404
