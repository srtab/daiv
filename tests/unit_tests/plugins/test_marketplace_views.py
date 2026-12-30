"""The Marketplaces tab: who sees it, adding a marketplace, browsing its listing, refreshing and removing it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import Mock

from django.core.cache import cache
from django.urls import reverse, reverse_lazy
from django.utils import timezone

import pytest
from plugins.forms import MarketplaceSourceForm
from plugins.marketplaces import MarketplaceService
from plugins.models import ChangeReason, Marketplace, MarketplaceChange, Plugin, RefreshState
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.services import Fetch, FetchStatus, ReviewToken
from plugins.sources import GitSource, MarketplaceFetcher, PluginFetcher

from accounts.models import Role
from core.models import LoadStatus
from tests.unit_tests.plugins.helpers import (
    COMMIT,
    entry,
    install_for_everyone,
    install_listed,
    marketplace_json,
    plugin_json,
    skill,
    soup,
    store_marketplace,
    text,
    toasts,
)

if TYPE_CHECKING:
    from bs4 import BeautifulSoup

pytestmark = pytest.mark.django_db

ADD = "plugins:marketplace_add"
TABS = "nav.segmented-nav a"
NAMES = ".marketplace-entry__name"
SUMMARY = ".list-summary p"
BANNER = "[data-testid=marketplace-refresh-banner]"
SOURCE = GitSource("https://git.example.com/team/marketplace.git")
NOT_FOUND = Reason.of(Code.NOT_FOUND).as_dict()


def url(marketplace: Marketplace, name: str = "marketplace", **query: str) -> str:
    return reverse(f"plugins:{name}", args=[marketplace.pk], query=query)


def texts(page: BeautifulSoup, selector: str) -> list[str]:
    return [text(element) for element in page.select(selector)]


@pytest.fixture
def marketplace():
    return store_marketplace(entry())


@pytest.fixture
def big():
    """120 entries: every third one is about a database, every fourth one has no category."""
    return store_marketplace(
        *(
            entry(
                f"plugin-{number:03}",
                **({"tags": ["Postgres"]} if number % 3 == 0 else {}),
                **({} if number % 4 == 0 else {"category": "Database" if number % 2 else "database"}),
            )
            for number in reversed(range(120))
        )
    )


@pytest.fixture
def followed(git_server):
    """A marketplace up to date with the repository it follows, and that repository."""
    repository = git_server.repository("owner/marketplace")
    commit = repository.commit(marketplace_json(entry()))
    stored = store_marketplace(entry(), url=git_server.url("owner/marketplace"), commit=commit)
    return stored, repository


class TestAccess:
    def test_only_an_admin_sees_the_tabs(self, admin_client, member_client):
        tabs = soup(admin_client.get(reverse("plugins:list"))).select(TABS)
        assert [(text(tab), tab.get("aria-current")) for tab in tabs] == [("Installed", "page"), ("Marketplaces", None)]
        assert soup(member_client.get(reverse("plugins:list"))).select(TABS) == []

    def test_a_member_reaches_none_of_it(self, member_client, member_user, followed, git_server):
        marketplace, _repository = followed
        fetch = Fetch.start(member_user.pk, SOURCE)
        pages = [reverse("plugins:marketplaces"), reverse(ADD), url(marketplace)]
        pages += [url(marketplace, "marketplace_refresh"), url(marketplace, "marketplace_refreshed")]
        pages += [reverse(f"plugins:{name}", args=[fetch.id]) for name in ("marketplace_fetch", "marketplace_added")]
        posts = [reverse(ADD), url(marketplace, "marketplace_refresh"), url(marketplace, "marketplace_remove")]

        data = {"repository": git_server.url("owner/marketplace")}
        answers = [member_client.get(page) for page in pages] + [member_client.post(post, data) for post in posts]

        assert {answer.status_code for answer in answers} == {403}
        assert git_server.requests == []
        assert Marketplace.objects.get().checked_at == marketplace.checked_at


class TestTab:
    def test_offers_to_add_the_first(self, admin_client):
        page = soup(admin_client.get(reverse("plugins:marketplaces")))
        assert texts(page, ".empty-state__title") == ["No marketplaces yet"]
        assert [link["href"] for link in page.select("main a.btn-accent")] == [reverse(ADD)]

    def test_a_row_says_where_it_comes_from_and_how_it_is(self, admin_client):
        store_marketplace(entry("a"), entry("b"), document={"name": "beta"}, ref="next")
        store_marketplace(entry(), document={"name": "alpha"}, ref=COMMIT)
        store_marketplace(document={"name": "gamma"}, refresh_state=RefreshState.FAILED, refresh_reason=NOT_FOUND)
        store_marketplace(document={"name": "omega"}, refresh_state=RefreshState.ACCESS_LOST)

        page = soup(admin_client.get(reverse("plugins:marketplaces")))

        assert texts(page, ".schedule-row__name") == ["alpha", "beta", "gamma", "omega"]
        source = "gitlab.example.com/team/marketplace"
        assert texts(page, ".schedule-row__meta") == [f"{source} · {COMMIT[:12]}", f"{source} · next", source, source]
        assert texts(page, ".schedule-row__status") == [
            "1 plugin Pinned",
            "2 plugins Up to date",
            "0 plugins Refresh failed",
            "0 plugins Not updating",
        ]
        assert texts(page, SUMMARY) == ["4 marketplaces", "2 need attention"]

    def test_removes_one_after_which_it_is_gone(self, admin_client, marketplace):
        response = admin_client.post(url(marketplace, "marketplace_remove"))
        assert response.url == reverse("plugins:marketplaces")
        assert toasts(response) == [("success", "Removed team-marketplace.")]
        assert not Marketplace.objects.exists()
        for name in ("marketplace", "marketplace_refresh", "marketplace_refreshed"):
            assert admin_client.get(url(marketplace, name)).status_code == 404
        assert admin_client.post(url(marketplace, "marketplace_remove")).status_code == 404


class TestAdd:
    def test_says_what_each_host_means(self, admin_client, git_platform):
        page = soup(admin_client.get(reverse(ADD)))
        host = git_platform.url("a/b").split("/")[2]
        assert text(page.select_one("#id_repository_help")) == (
            f"owner/repo means GitHub. Repositories on {host} are fetched with DAIV’s access. "
            "Other hosts must be public."
        )

    @pytest.mark.parametrize(
        ("repository", "answer"),
        [
            ("foo", {"errors": {"repository": str(MarketplaceSourceForm.NOT_A_SOURCE)}}),
            ("https://token@git.example.com/a/b", {"refusal": str(Reason.of(Code.URL_CREDENTIALS))}),
        ],
    )
    def test_a_refused_source_is_not_fetched(self, admin_client, monkeypatch, repository, answer):
        monkeypatch.setattr(MarketplaceFetcher, "fetch", fetcher := Mock())
        response = admin_client.post(reverse(ADD), {"repository": repository})
        assert (response.status_code, response.json()) == (400, answer)
        fetcher.assert_not_called()

    def test_at_the_limit_says_so_on_the_form(self, admin_client, marketplace, limits, git_server):
        limits(MAX_MARKETPLACES=1)
        response = admin_client.post(reverse(ADD), {"repository": git_server.url("owner/marketplace")})
        assert response.status_code == 400
        assert response.json() == {"refusal": "The instance has 1 marketplace, the most allowed. Remove it first."}
        assert git_server.requests == []

    @pytest.mark.parametrize(
        ("names", "toast"),
        [
            (["a"], "Added team-marketplace. It lists 1 plugin."),
            (["a", "b"], "Added team-marketplace. It lists 2 plugins."),
        ],
    )
    def test_the_page_follows_the_fetch_to_the_marketplace(self, admin_client, git_server, names, toast):
        git_server.repository("owner/marketplace").commit(marketplace_json(*map(entry, names)))
        started = admin_client.post(reverse(ADD), {"repository": git_server.url("owner/marketplace")}).json()

        done = admin_client.get(started["status_url"]).json()
        assert (done["status"], done["name"]) == ("done", "team-marketplace")

        landed = admin_client.get(done["url"])
        assert landed.url == url(Marketplace.objects.get())
        assert toasts(landed) == [("success", toast)]
        assert admin_client.get(done["url"]).url == reverse("plugins:marketplaces")

    @pytest.mark.parametrize(("count", "noun"), [(1, "plugin"), (2, "plugins")])
    def test_one_added_again_says_how_many_plugins_resume(self, admin_client, admin_user, git_server, count, noun):
        git_server.repository("owner/marketplace").commit(marketplace_json(entry()))
        address = git_server.url("owner/marketplace")
        removed = store_marketplace(entry(), url=address)
        for number in range(count):
            install_listed(admin_user, removed, f"p{number}")
        removed.delete()

        started = admin_client.post(reverse(ADD), {"repository": address}).json()
        landed = admin_client.get(admin_client.get(started["status_url"]).json()["url"])

        text_shown = f"Added team-marketplace. Updates resume for {count} installed {noun}."
        assert toasts(landed) == [("success", text_shown)]

    @pytest.mark.usefixtures("database_task_backend")
    def test_the_page_can_cancel_a_running_one(self, admin_client, admin_user):
        started = admin_client.post(reverse(ADD), {"repository": "owner/marketplace"}).json()
        assert started["source"] == "github.com/owner/marketplace"
        assert admin_client.get(started["status_url"]).json() == {"status": "running"}

        assert admin_client.post(started["cancel_url"]).status_code == 204

        assert cache.get(f"plugins:fetching:{admin_user.pk}") is None

    def test_says_why_one_was_refused(self, admin_client, admin_user):
        fetch = Fetch.start(admin_user.pk, SOURCE)
        fetch.finish(FetchStatus.REFUSED, reason=NOT_FOUND)
        assert admin_client.get(reverse("plugins:marketplace_fetch", args=[fetch.id])).json() == {
            "status": "refused",
            "refusal": "Not found. Check the URL, or ask for access to the repository.",
        }

    def test_one_the_cache_lost_asks_to_add_again(self, admin_client):
        state = admin_client.get(reverse("plugins:marketplace_fetch", args=["gone"])).json()
        assert state["refusal"] == "DAIV couldn’t finish the fetch. Add the marketplace again."

    @pytest.mark.usefixtures("database_task_backend")
    def test_someone_demoted_while_it_runs_is_told(self, admin_client, admin_user):
        fetch = MarketplaceService(admin_user).start_add(SOURCE)
        type(admin_user).objects.filter(pk=admin_user.pk).update(role=Role.MEMBER)
        state = admin_client.get(reverse("plugins:marketplace_fetch", args=[fetch.id])).json()
        assert state == {"status": "refused", "refusal": "Only admins can add marketplaces."}


class TestBrowse:
    def test_pages_the_listing_in_name_order(self, admin_client, big):
        page = soup(admin_client.get(url(big)))
        assert texts(page, NAMES) == [f"plugin-{number:03}" for number in range(50)]
        assert texts(page, SUMMARY)[0] == "120 plugins"
        last = [f"plugin-{number}" for number in range(100, 120)]
        assert texts(soup(admin_client.get(url(big, page="3"))), NAMES) == last
        assert texts(soup(admin_client.get(url(big, page="9"))), NAMES) == last

    def test_the_search_covers_every_page_and_stays_in_the_url(self, admin_client, big):
        page = soup(admin_client.get(url(big, q="postgres", category="database")))
        assert texts(page, SUMMARY)[0] == "30 of 120 plugins"
        assert page.select_one("input.filter-search")["value"] == "postgres"
        assert "plugin-117" in texts(page, NAMES)

    def test_offers_each_category_once_and_the_ones_without_last(self, admin_client, big):
        options = soup(admin_client.get(url(big))).select("[data-filter-key=category]")
        labels = [option["data-label"] for option in options if option["data-value"]]
        assert [label.casefold() for label in labels] == ["database (90)", "no category (30)"]
        without = next(option["data-value"] for option in options if option["data-label"].startswith("No category"))
        assert texts(soup(admin_client.get(url(big, category=without))), SUMMARY)[0] == "30 of 120 plugins"

    def test_an_unknown_category_filters_nothing(self, admin_client, big):
        assert texts(soup(admin_client.get(url(big, category="nope"))), SUMMARY)[0] == "120 plugins"

    def test_the_pages_keep_the_search(self, admin_client, big):
        links = soup(admin_client.get(url(big, category="database"))).select("a[data-page-swap]")
        assert links
        assert all("category=database" in link["href"] for link in links)

    def test_an_htmx_request_gets_the_results_alone(self, admin_client, big):
        response = admin_client.get(url(big, q="plugin-007"), HTTP_HX_REQUEST="true")
        page = soup(response)
        assert texts(page, NAMES) == ["plugin-007"]
        assert page.select("html, input") == []
        assert "HX-Request" in response["Vary"]

    def test_no_match_offers_to_clear_the_filters(self, admin_client, marketplace):
        page = soup(admin_client.get(url(marketplace, q="zzz")))
        assert texts(page, "#marketplace-results .empty-state__title") == ["No plugins match"]
        assert texts(page, "#marketplace-results a") == ["Clear filters"]

    def test_an_empty_listing_has_no_toolbar(self, admin_client):
        page = soup(admin_client.get(url(store_marketplace())))
        assert texts(page, ".empty-state__body") == ["team-marketplace doesn’t list any plugin yet."]
        assert page.select(".filter-toolbar, #marketplace-results") == []

    def test_html_shows_as_text(self, admin_client):
        markup = "<img src=x onerror=alert(1)>"
        listed = store_marketplace(entry(description=markup, category=markup), document={"description": markup})
        page = soup(admin_client.get(url(listed)))
        assert text(page.select_one(".marketplace-entry__desc")) == markup
        assert page.select("img[src=x]") == []

    def test_unusable_entries_say_why_among_the_others(self, admin_client):
        listed = store_marketplace(
            entry("good"), entry("npm-one", source={"source": "npm", "package": "x"}), {"source": "./x"}
        )
        page = soup(admin_client.get(url(listed)))
        entries = page.select(".marketplace-entry")
        assert texts(page, NAMES) == ["good", "npm-one", "Entry 3"]
        assert [bool(shown.select(".marketplace-entry__why")) for shown in entries] == [False, True, True]
        assert all(why.startswith("Can’t install: ") for why in texts(page, ".marketplace-entry__why"))
        assert texts(page, SUMMARY) == ["3 plugins", "2 can’t be installed"]

    @pytest.mark.parametrize(
        ("ref", "shown"),
        [("", "Default branch"), ("next", "· next"), (COMMIT, "Added at a commit · its listing doesn’t change")],
    )
    def test_says_what_it_follows(self, admin_client, ref, shown):
        listed = store_marketplace(ref=ref, checked_at=timezone.now() - timedelta(hours=2))
        meta = text(soup(admin_client.get(url(listed))).select_one("[data-testid=marketplace-meta]"))
        assert shown in meta
        assert ("Checked 2 hours ago" in meta) == (ref != COMMIT)


class TestBanner:
    def shown(self, client, **fields) -> str:
        listed = store_marketplace(entry(), **fields)
        page = soup(client.get(url(listed)))
        assert texts(page, NAMES) == ["formatter"]
        banner = page.select_one(BANNER)
        return text(banner) if banner else ""

    def test_a_healthy_one_has_none(self, admin_client):
        assert self.shown(admin_client) == ""

    def test_a_failed_refresh_says_why_and_when_it_tries_again(self, admin_client):
        shown = self.shown(admin_client, refresh_state=RefreshState.FAILED, refresh_reason=NOT_FOUND)
        assert shown.startswith("Couldn’t refresh team-marketplace: not found. This is the listing from ")
        assert "DAIV tries again at " in shown

    def test_a_changed_repository_names_the_one_it_followed(self, admin_client):
        shown = self.shown(
            admin_client, refresh_state=RefreshState.REPOSITORY_CHANGED, repository_path="team/marketplace"
        )
        assert shown == (
            "team-marketplace now leads to a different repository, so DAIV stopped following it. "
            "This is the last listing from team/marketplace."
        )

    def test_lost_access_names_the_repository(self, admin_client):
        shown = self.shown(admin_client, refresh_state=RefreshState.ACCESS_LOST, repository_path="team/marketplace")
        assert shown == (
            "DAIV can no longer read team/marketplace, so team-marketplace stopped updating. This is the last listing."
        )

    @pytest.mark.parametrize("state", [RefreshState.FAILED, RefreshState.REPOSITORY_CHANGED, RefreshState.ACCESS_LOST])
    def test_says_that_its_installed_plugins_keep_running(self, admin_client, admin_user, state):
        listed = store_marketplace(entry(), refresh_state=state, refresh_reason=NOT_FOUND)
        kept = "Its plugins keep running without updates."
        assert kept not in text(soup(admin_client.get(url(listed))).select_one(BANNER))
        install_listed(admin_user, listed, "formatter")
        assert text(soup(admin_client.get(url(listed))).select_one(BANNER)).endswith(kept)


class TestRefresh:
    @staticmethod
    def refresh(client, marketplace) -> list[tuple[str, str]]:
        landed = client.post(url(marketplace, "marketplace_refresh"))
        return toasts(client.get(landed.url))

    def test_says_how_it_ended(self, admin_client, followed):
        marketplace, repository = followed
        assert self.refresh(admin_client, marketplace) == [("success", "team-marketplace is up to date.")]

    def test_says_what_an_updated_listing_holds(self, admin_client, followed):
        marketplace, repository = followed
        repository.commit(marketplace_json(entry("a"), entry("b")))
        assert self.refresh(admin_client, marketplace) == [
            ("success", "Updated team-marketplace’s listing: 2 plugins.")
        ]

    def test_counts_the_installed_plugins_it_checks_unless_it_failed(self, admin_client, admin_user, followed):
        marketplace, repository = followed
        for count, plugins in ((1, "its 1 installed plugin"), (2, "its 2 installed plugins")):
            install_listed(admin_user, marketplace, f"p{count}")
            earlier = self.refresh(admin_client, marketplace)
            assert earlier[-1] == ("success", f"Refreshed team-marketplace. DAIV is checking {plugins} now.")
        repository.commit({".claude-plugin/marketplace.json": "{"})
        [*before, (level, message)] = self.refresh(admin_client, marketplace)
        assert before == earlier
        assert (level, message.startswith("Couldn’t refresh team-marketplace: ")) == ("error", True)
        assert "installed" not in message

    def test_says_why_it_failed(self, admin_client, followed):
        marketplace, repository = followed
        repository.commit({".claude-plugin/marketplace.json": "{"})
        [(level, message)] = self.refresh(admin_client, marketplace)
        assert level == "error"
        assert message.startswith("Couldn’t refresh team-marketplace: ")

    def test_one_added_at_a_commit_is_up_to_date(self, admin_client, followed):
        marketplace, repository = followed
        Marketplace.objects.update(ref=marketplace.commit)
        repository.commit(marketplace_json(entry("new")))
        assert self.refresh(admin_client, marketplace) == [("success", "team-marketplace is up to date.")]

    def test_keeps_the_search_and_the_page(self, admin_client, followed):
        marketplace, _repository = followed
        query = {"q": "form", "category": "NONE", "page": "2"}
        landed = admin_client.post(url(marketplace, "marketplace_refresh", **query))
        assert landed.url == url(marketplace, "marketplace_refreshed", **query)
        assert admin_client.get(landed.url).url == url(marketplace, **query)

    @pytest.mark.usefixtures("database_task_backend")
    def test_the_page_follows_one_still_going(self, admin_client, marketplace):
        assert self.refresh(admin_client, marketplace) == []
        button = "form[action*='/refresh/'] button.btn-secondary"
        shown = soup(admin_client.get(url(marketplace))).select_one(button)
        assert (text(shown), shown.has_attr("disabled")) == ("Checking…", True)
        assert admin_client.get(url(marketplace, "marketplace_refresh")).json() == {"status": "running"}

        Marketplace.objects.update(checked_at=timezone.now())

        assert admin_client.get(url(marketplace, "marketplace_refresh")).json() == {
            "status": "done",
            "url": url(marketplace, "marketplace_refreshed"),
            "level": "success",
            "message": "team-marketplace is up to date.",
        }
        shown = soup(admin_client.get(url(marketplace))).select_one(button)
        assert (text(shown), shown.has_attr("disabled")) == ("Refresh", False)


REVIEW = "[data-review]"
INSTALLED = ".marketplace-entry__installed"
REFUSAL = "[data-testid=marketplace-refusal-notice]"
EXPIRED = "This review expired. Select Review again."


@pytest.fixture
def served(git_server):
    """A marketplace of 60 plugins, all in ``owner/marketplace``; searched for "tidy" in "Code" it still has two
    pages."""
    repository = git_server.repository("owner/marketplace")
    commit = repository.commit({"plugins/p-55/skills/a/SKILL.md": skill()})
    entries = [entry(f"p-{number:02}", description="Tidy", category="Code") for number in range(60)]
    return store_marketplace(*entries, url=git_server.url("owner/marketplace"), commit=commit)


PLACE = {"q": "tidy", "category": "code", "page": "2"}


def ask(client, marketplace: Marketplace, name: str = "p-55", **query: str):
    data = {"entry": name, "name": marketplace.name}
    return client.post(url(marketplace, "marketplace_review", **query), data)


def open_review(client, marketplace: Marketplace) -> tuple[str, BeautifulSoup]:
    """The address of the review of ``p-55``, asked for on the second page of a search, and its page."""
    started = ask(client, marketplace, **PLACE).json()
    done = client.get(started["status_url"]).json()
    assert done["status"] == "done"
    return done["url"], soup(client.get(done["url"]))


def confirm(client, page: BeautifulSoup, **data: str):
    form = page.select_one("#plugin-review-form")
    posted = {field["name"]: field["value"] for field in form.select("input")} | {"status": "active"}
    return client.post(form["action"], posted | data)


def outcome(client, answer) -> dict:
    return client.get(answer.json()["status_url"]).json()


def row(page: BeautifulSoup, name: str) -> BeautifulSoup:
    return page.select_one(f'[data-entry="{name}"]')


class TestEntryRow:
    def test_offers_a_review_or_the_installed_plugin_or_nothing(self, admin_client, admin_user):
        npm = {"source": "npm", "package": "x"}
        listed = store_marketplace(entry("a"), entry("b"), entry("c", source=npm), entry("d", source=npm), entry("e"))
        installed = [install_listed(admin_user, listed, name) for name in ("b", "d")]
        install_for_everyone(admin_user, plugin_json(name="e"))

        page = soup(admin_client.get(url(listed)))

        assert [button["aria-label"] for button in page.select(REVIEW)] == ["Review a", "Review e"]
        assert [(link["aria-label"], link["href"]) for link in page.select(INSTALLED)] == [
            (f"{plugin.name}, installed", reverse("plugins:detail", args=[plugin.pk])) for plugin in installed
        ]
        assert [bool(row(page, name).select(".marketplace-entry__why")) for name in "abcde"] == [
            *(False, False, True, True, False)
        ]
        assert texts(page, SUMMARY) == ["5 plugins", "2 installed 2 can’t be installed"]
        tab = soup(admin_client.get(reverse("plugins:marketplaces")))
        assert texts(tab, ".marketplace-row__counts") == ["5 plugins, 2 installed"]

        Plugin.objects.all().delete()
        assert len(soup(admin_client.get(url(listed))).select(REVIEW)) == 3

    def test_a_later_entry_of_a_name_is_not_the_installed_one(self, admin_client, admin_user):
        listed = store_marketplace(entry("a"), entry("a"))
        install_listed(admin_user, listed, "a")
        first, second = soup(admin_client.get(url(listed))).select(".marketplace-entry")
        assert first.select(INSTALLED)
        assert second.select(f"{INSTALLED}, {REVIEW}") == []

    def test_the_queries_do_not_grow_with_the_entries(
        self, admin_client, admin_user, django_assert_max_num_queries, django_assert_num_queries
    ):
        few = store_marketplace(entry("a"), document={"name": "few"})
        many = store_marketplace(*(entry(f"b{n}") for n in range(40)), document={"name": "many"})
        for number in range(6):
            install_listed(admin_user, many, f"b{number}")
        admin_client.get(url(few))
        with django_assert_max_num_queries(100) as asked:
            admin_client.get(url(few))
        with django_assert_num_queries(len(asked)):
            admin_client.get(url(many))

    def test_a_fetch_turns_the_other_controls_off(self, admin_client, served):
        page = soup(admin_client.get(url(served, page="2")))
        buttons = page.select(REVIEW)
        assert len(buttons) == 10
        assert {button[":disabled"] for button in buttons} == {"fetching"}
        assert page.select_one(".filter-toolbar")[":inert"] == "fetching"
        assert page.select_one('#marketplace-results a[href*="page=1"]').find_parent(attrs={":inert": "fetching"})
        assert page.select_one("form[action*='/refresh/'] button")[":disabled"] == "checking || fetching"


class TestReview:
    def test_a_member_is_refused(self, member_client, member_user, served, git_server):
        fetch = Fetch.start(member_user.pk, SOURCE)
        address = reverse("plugins:review", args=[fetch.id], query={"marketplace": served.pk, "entry": "p-55"})
        answers = [ask(member_client, served), member_client.get(address)]
        answers.append(member_client.post(address, {"status": "active", "token": "x"}))
        assert answers[0].json() == {"refusal": "Only admins can install plugins from marketplaces."}
        assert {answer.status_code for answer in answers} == {403}
        assert git_server.requests == []
        assert not Plugin.objects.exists()

    def test_says_which_entry_it_cannot_install(self, admin_client, git_server):
        listed = store_marketplace(entry("p-55", source="../x"))
        answer = ask(admin_client, listed)
        assert (answer.status_code, answer.json()) == (
            400,
            {"refusal": "Its path leads outside the marketplace’s repository."},
        )
        assert ask(admin_client, listed, "gone").json() == {"refusal": "team-marketplace no longer lists gone."}
        listed.delete()
        listed.pk = 999
        assert ask(admin_client, listed).json() == {"refusal": "The marketplace team-marketplace was removed."}
        assert git_server.requests == []

    def test_names_the_marketplace_and_whom_it_installs_for(self, admin_client, served):
        _address, page = open_review(admin_client, served)
        back = url(served, **PLACE)
        source = [text(line) for line in page.select("[aria-labelledby=plugin-source-title] li")]
        assert source[:2] == ["From the marketplace team-marketplace", "Installs for everyone."]
        assert page.select_one("[data-testid=plugin-origin] a")["href"] == url(served)
        crumbs = [text(crumb) for crumb in page.select("nav[aria-label=Breadcrumb] a")]
        assert crumbs == ["Plugins", "Marketplaces", "team-marketplace"]
        assert [link["href"] for link in page.select(".save-bar a")] == [back]
        assert not Plugin.objects.exists()

    def test_the_place_survives_without_its_address(self, admin_client, served):
        started = ask(admin_client, served).json()
        address = admin_client.get(started["status_url"]).json()["url"].partition("?")[0]
        page = soup(admin_client.get(address))
        assert [link["href"] for link in page.select(".save-bar a")] == [url(served)]

    def test_installs_and_opens_the_plugin(self, admin_client, served):
        _address, page = open_review(admin_client, served)
        done = outcome(admin_client, confirm(admin_client, page, status=LoadStatus.ON_DEMAND.value))
        landed = admin_client.get(done["url"])
        plugin = Plugin.objects.get()
        assert (plugin.marketplace, plugin.status) == (served, LoadStatus.ON_DEMAND)
        assert landed.url == reverse("plugins:detail", args=[plugin.pk])
        assert toasts(landed) == [("success", "Installed p-55. Runs that start from now on can use it.")]

    def test_a_refused_fetch_says_why_and_where_that_shows(self, admin_client, served):
        started = ask(admin_client, served, "p-01", page="1").json()
        state = admin_client.get(started["status_url"]).json()
        assert (state["status"], state["refusal"]) == (
            "refused",
            "Its plugin.json isn’t valid: no plugin found at plugins/p-01.",
        )
        landed = admin_client.get(state["url"])
        assert landed.url == url(served, page="1")
        assert text(row(soup(admin_client.get(landed.url)), "p-01").select_one("[data-refusal]")) == state["refusal"]


class TestRefusedInstall:
    @pytest.fixture
    def reviewed(self, admin_client, served) -> tuple[str, BeautifulSoup]:
        return open_review(admin_client, served)

    @staticmethod
    def land(client, answer):
        return client.get(outcome(client, answer)["url"])

    @pytest.mark.parametrize("lost", ["token", "cache", "changed"])
    def test_an_expired_one_opens_its_row_at_the_same_place_once(
        self, admin_client, admin_user, served, reviewed, lost
    ):
        address, page = reviewed
        if lost == "cache":
            Fetch(admin_user.pk, address.partition("?")[0].rstrip("/").rpartition("/")[2]).forget()
            landed = admin_client.get(admin_client.get(address).url)
        else:
            if lost == "changed":
                served.document["plugins"][55]["description"] = "Tidy again"
                served.save()
            landed = self.land(admin_client, confirm(admin_client, page, **({"token": "x"} if lost == "token" else {})))

        assert landed.url == url(served, **PLACE)
        page = soup(admin_client.get(landed.url))
        refusal = row(page, "p-55").select_one("[data-refusal]")
        assert (text(refusal), "x-cloak" in refusal.attrs) == (EXPIRED, False)
        assert page.select(REFUSAL) == []
        assert not Plugin.objects.exists()

        again = soup(admin_client.get(landed.url))
        assert EXPIRED not in text(again)

    def test_a_search_does_not_show_it(self, admin_client, served, reviewed):
        landed = self.land(admin_client, confirm(admin_client, reviewed[1], token="x"))  # noqa: S106
        results = admin_client.get(landed.url, headers={"HX-Request": "true"})
        assert EXPIRED not in results.content.decode()

    def test_one_whose_row_is_on_another_page_shows_above(self, admin_client, served, reviewed):
        landed = self.land(admin_client, confirm(admin_client, reviewed[1], token="x"))  # noqa: S106
        later = [entry(f"z-{number}", description="Tidy", category="Code") for number in range(10)]
        served.document["plugins"] = served.document["plugins"][10:] + later
        served.save()
        page = soup(admin_client.get(landed.url))
        assert row(page, "p-55") is None
        assert text(page.select_one(REFUSAL)) == f"p-55 {EXPIRED}"

    def test_an_entry_that_is_gone_shows_above(self, admin_client, served, reviewed):
        served.document["plugins"] = served.document["plugins"][:55]
        served.save()
        landed = self.land(admin_client, confirm(admin_client, reviewed[1]))
        assert landed.url == url(served, **PLACE)
        page = soup(admin_client.get(landed.url))
        assert text(page.select_one(REFUSAL)) == "team-marketplace no longer lists p-55."

    def test_an_entry_that_became_unusable_says_why_once(self, admin_client, served, reviewed):
        served.document["plugins"][55]["source"] = {"source": "npm", "package": "x"}
        served.save()
        landed = self.land(admin_client, confirm(admin_client, reviewed[1]))
        page = soup(admin_client.get(landed.url))
        reason = "It’s an npm package, which DAIV doesn’t install."
        assert text(row(page, "p-55").select_one("[data-refusal]")) == reason
        assert row(page, "p-55").select(f".marketplace-entry__why, {REVIEW}") == []
        assert page.select(REFUSAL) == []

    @pytest.mark.parametrize("is_expired", [False, True])
    def test_a_marketplace_that_is_gone_says_so_on_its_tab(
        self, admin_client, served, reviewed, monkeypatch, is_expired
    ):
        served.delete()
        if is_expired:
            monkeypatch.setattr(ReviewToken, "read", Mock(side_effect=PluginRefusedError(Code.REVIEW_EXPIRED)))
        landed = self.land(admin_client, confirm(admin_client, reviewed[1]))
        assert landed.url == reverse("plugins:marketplaces")
        assert toasts(landed) == [("error", "The marketplace team-marketplace was removed.")]

    def test_someone_no_longer_an_admin_is_told_on_the_plugins_page(self, admin_client, admin_user, served, reviewed):
        type(admin_user).objects.filter(pk=admin_user.pk).update(role=Role.MEMBER)
        answer = confirm(admin_client, reviewed[1])
        assert answer.status_code == 403
        landed = admin_client.get(answer.json()["url"])
        assert landed.url == reverse("plugins:list")
        assert toasts(landed) == [("error", "Only admins can install plugins from marketplaces.")]
        assert not Plugin.objects.exists()

    def test_someone_demoted_after_the_install_was_accepted_is_told_there_too(
        self, admin_client, admin_user, served, reviewed, monkeypatch
    ):
        fetch = PluginFetcher.fetch

        def demote(self):
            type(admin_user).objects.filter(pk=admin_user.pk).update(role=Role.MEMBER)
            return fetch(self)

        monkeypatch.setattr(PluginFetcher, "fetch", demote)
        accepted = confirm(admin_client, reviewed[1])
        assert accepted.status_code == 200
        landed = self.land(admin_client, accepted)
        assert landed.url == reverse("plugins:list")
        assert toasts(landed) == [("error", "Only admins can install plugins from marketplaces.")]
        assert not Plugin.objects.exists()

    def test_the_place_only_chooses_where_to_go(self, admin_client, served):
        for marketplace in ("x", "٣", "9" * 30):
            query = {"marketplace": marketplace, "entry": "p-55"}
            address = reverse("plugins:marketplace_refused", args=["gone"], query=query)
            assert admin_client.get(address).url == reverse("plugins:marketplaces")


class TestRemoval:
    @pytest.mark.parametrize(
        ("count", "text_after"),
        [
            (0, "You can’t browse it until you add it again. No installed plugin comes from it."),
            (
                1,
                "The plugin installed from it stays installed and stops updating: p0. Add it again to resume its "
                "updates.",
            ),
            (
                5,
                "The 5 plugins installed from it stay installed and stop updating: p0, p1, p2, p3, p4. Add it again to "
                "resume their updates.",
            ),
            (
                7,
                "The 7 plugins installed from it stay installed and stop updating: p0, p1, p2, p3, p4 and 2 more. Add "
                "it again to resume their updates.",
            ),
        ],
    )
    def test_the_question_names_the_plugins_that_stay(self, admin_client, admin_user, count, text_after):
        listed = store_marketplace(*(entry(f"p{number}") for number in range(7)))
        for number in range(count):
            install_listed(admin_user, listed, f"p{number}")
        for page in (url(listed), reverse("plugins:marketplaces")):
            body = text(soup(admin_client.get(page)).select_one("[id^=remove-marketplace-] .confirm-dialog__body"))
            assert body == text_after

        admin_client.post(url(listed, "marketplace_remove"))
        assert Plugin.objects.filter(marketplace=None, marketplace_name=listed.name).count() == count


class TestOrigin:
    @pytest.fixture
    def plugin(self, admin_user, marketplace):
        return install_listed(admin_user, marketplace, "formatter", ref=COMMIT)

    def test_the_plugins_page_names_the_marketplace(self, admin_client, member_client, marketplace, plugin):
        address = reverse("plugins:detail", args=[plugin.pk])
        for client, links in ((admin_client, [url(marketplace)]), (member_client, [])):
            page = soup(client.get(address))
            origin = page.select_one("[data-testid=plugin-origin]")
            assert text(origin) == "From the marketplace team-marketplace"
            assert [link["href"] for link in origin.select("a")] == links
            checks = text(page.select_one("[data-testid=plugin-checks]"))
            assert checks == "Checked 0 minutes ago · Updates with its marketplace, every 30 minutes"
            assert "Installs for everyone." not in text(page)

        marketplace.delete()
        page = soup(admin_client.get(address))
        assert text(page.select_one("[data-testid=plugin-checks]")) == "Checked 0 minutes ago"
        origin = page.select_one("[data-testid=plugin-origin]")
        assert text(origin) == "From the marketplace team-marketplace, since removed"
        assert origin.select("a") == []

    def test_the_list_names_it_in_place_of_the_source(self, admin_client, member_client, plugin):
        for client in (admin_client, member_client):
            page = soup(client.get(reverse("plugins:list")))
            assert texts(page, ".schedule-row__meta") == [f"{COMMIT[:12]} · from team-marketplace"]

    @pytest.mark.parametrize("ref", ["", COMMIT])
    def test_offers_a_refresh_until_its_marketplace_is_removed(
        self, admin_client, marketplace, plugin, git_server, ref
    ):
        Plugin.objects.update(ref=ref)
        refresh = reverse("plugins:refresh", args=[plugin.pk])

        def offers() -> list[int]:
            addresses = (reverse("plugins:detail", args=[plugin.pk]), reverse("plugins:list"))
            return [len(soup(admin_client.get(address)).select(f'form[action="{refresh}"]')) for address in addresses]

        assert offers() == [1, 1]
        marketplace.delete()
        assert offers() == [0, 0]
        assert admin_client.post(refresh).status_code == 400
        assert git_server.requests == []

    def test_a_held_update_leaves_the_running_versions_commit_and_digest(self, admin_client, plugin):
        address = reverse("plugins:detail", args=[plugin.pk])
        for ahead in ({"ref": "b" * 40}, {"ref": "", "sha256": "cd" * 32}):
            Plugin.objects.update(**ahead)
            rail = text(soup(admin_client.get(address)).select_one(".schedule-page__rail"))
            assert COMMIT in rail
            assert ("b" * 40 not in rail, "cd" * 32 not in rail) == (True, True)


CHANGES = "[data-testid=marketplace-changes]"
REMOVALS = "[data-testid=marketplace-removals]"
ASKS = "The marketplace asks DAIV to remove a plugin that it stops listing."


def changed(old: str, new: str = "", *, day: int = 1, **fields) -> MarketplaceChange:
    reason = ChangeReason.ENTRY_RENAMED if new else ChangeReason.UNLISTED
    defaults = {"marketplace_name": "team-marketplace", "reason": reason}
    change = MarketplaceChange.objects.create(old_name=old, new_name=new, **defaults | fields)
    MarketplaceChange.objects.filter(pk=change.pk).update(created=datetime(2026, 12, day, 12, tzinfo=UTC))
    return change


class TestChanges:
    LIST = reverse_lazy("plugins:list")
    DISMISS = reverse_lazy("plugins:marketplace_changes_dismiss")

    def notice(self, client) -> BeautifulSoup | None:
        return soup(client.get(self.LIST)).select_one(CHANGES)

    def dismiss(self, client, page: BeautifulSoup):
        form = page.select_one("form")
        return client.post(form["action"], {"changes": form.select_one("[name=changes]")["value"]})

    def test_says_what_happened_to_each_and_what_is_left_to_do(self, admin_client, member_client, admin_user):
        plugin = install_for_everyone(admin_user, plugin_json(name="tidier"))
        changed("formatter", "tidier", day=3, plugin=plugin)
        changed("polisher", "waxer", day=2, reason=ChangeReason.PLUGIN_RENAMED)
        changed("linter", day=1)

        notice = self.notice(admin_client)

        assert text(notice.select_one(".notice__title")) == "Marketplaces changed 3 plugins"
        rename, own, removal = texts(notice, "li")
        assert rename.startswith("formatter is now tidier , since ")
        assert rename.endswith(
            "team-marketplace renamed it. Schedules and .daiv.yml files that use formatter: need the new name."
        )
        assert "It took the name that team-marketplace lists it under." in own
        assert removal.startswith("linter was removed on ")
        assert removal.endswith("team-marketplace stopped listing it and asks DAIV to remove such plugins.")
        assert [link["href"] for link in notice.select("li a")] == [reverse("plugins:detail", args=[plugin.pk])]
        assert self.notice(member_client) is None

    def test_folds_the_older_ones_and_clears_only_what_the_page_held(
        self, admin_client, member_client, client, second_admin
    ):
        client.force_login(second_admin)
        for number in range(1, 8):
            changed(f"p{number}", day=number)
        notice = self.notice(admin_client)
        assert [line.partition(" ")[0] for line in texts(notice, "li")] == [f"p{n}" for n in range(7, 0, -1)]
        assert [line.has_attr(":hidden") for line in notice.select("li")] == [False] * 5 + [True] * 2
        assert texts(notice, "button") == ["Show all 7", "Dismiss"]
        changed("p8", day=8)
        assert self.dismiss(member_client, notice).status_code == 403
        assert MarketplaceChange.objects.shown().count() == 8

        landed = self.dismiss(admin_client, notice)

        assert landed.url == f"{self.LIST}#installed-tab"
        assert soup(admin_client.get(self.LIST)).select_one("a#installed-tab")["href"] == self.LIST
        for admin in (admin_client, client):
            left = self.notice(admin)
            assert text(left.select_one(".notice__title")) == "A marketplace changed a plugin"
            assert [line.partition(" ")[0] for line in texts(left, "li")] == ["p8"]
            assert texts(left, "button") == ["Dismiss"]

    def test_a_dismissal_keeps_the_lists_filters(self, admin_client, admin_user):
        changed("linter")
        filtered = reverse("plugins:list", query={"owner": admin_user.pk})
        notice = soup(admin_client.get(filtered)).select_one(CHANGES)
        assert self.dismiss(admin_client, notice).url == f"{filtered}#installed-tab"

    @pytest.mark.parametrize("ids", ["", "1,x", "²", "1;2"])
    def test_ids_that_are_none_are_refused(self, admin_client, ids):
        changed("linter")
        assert admin_client.post(self.DISMISS, {"changes": ids}).status_code == 400
        assert MarketplaceChange.objects.shown().exists()

    def test_shows_above_the_empty_list_but_not_for_what_an_admin_did(self, admin_client, admin_user):
        plugin = install_listed(admin_user, store_marketplace(entry()), "formatter")
        admin_client.post(reverse("plugins:remove", args=[plugin.pk]))
        changed("polisher", "waxer", is_dismissed=True)
        assert self.notice(admin_client) is None

        changed("linter")

        page = soup(admin_client.get(self.LIST))
        notice, empty = page.select(f"{CHANGES}, .empty-state")
        assert notice["data-testid"] == "marketplace-changes"
        assert empty


class TestRemovalsAsked:
    @pytest.mark.parametrize("asks", [True, False])
    def test_the_marketplace_and_the_review_say_so(self, admin_client, git_server, asks):
        repository = git_server.repository("team/marketplace")
        commit = repository.commit(marketplace_json(entry("p-55")) | {"plugins/p-55/skills/a/SKILL.md": skill()})
        marketplace = store_marketplace(
            entry("p-55"),
            document={"forceRemoveDeletedPlugins": asks},
            url=git_server.url("team/marketplace"),
            commit=commit,
        )
        _address, review = open_review(admin_client, marketplace)
        for page in (soup(admin_client.get(url(marketplace))), review):
            assert texts(page, REMOVALS) == [ASKS] * asks
