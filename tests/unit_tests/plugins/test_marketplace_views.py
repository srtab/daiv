"""The Marketplaces tab: who sees it, adding a marketplace, browsing its listing, refreshing and removing it."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import Mock

from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

import pytest
from plugins.forms import MarketplaceSourceForm
from plugins.marketplaces import MarketplaceService
from plugins.models import Marketplace, RefreshState
from plugins.reasons import Code, Reason
from plugins.services import Fetch, FetchStatus
from plugins.sources import GitSource, MarketplaceFetcher

from accounts.models import Role
from tests.unit_tests.plugins.helpers import COMMIT, entry, marketplace_json, soup, store_marketplace, text, toasts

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
