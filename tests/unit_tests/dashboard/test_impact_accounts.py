"""The **Accounts that count** page: its lists, its switch and who may use them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.urls import reverse

import pytest
from bs4 import BeautifulSoup
from dashboard import insights
from dashboard.impact_accounts import ACCOUNTS_PER_PAGE, ImpactAccounts

from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings
from codebase.models import MergeHistorySync, MergeMetric, PlatformAccount
from codebase.removed_people import PersonRemoval
from tests.unit_tests.codebase.history import START, account, author, commits_by, mail, merge_request

pytestmark = pytest.mark.django_db

URL = reverse("insights_impact_accounts")
LISTS = {"left_out": "left-out-heading", "counted": "counted-heading", "authors": "authors-heading"}


@pytest.fixture
def sync():
    return MergeHistorySync.objects.create(provider="gitlab", repo_id="g/a", history_since=START - timedelta(weeks=52))


@pytest.fixture
def bot():
    return account("1", "daiv-bot", name="DAIV", is_bot_user=True)


def _save(client, row: PlatformAccount, counts: str, query: str = ""):
    return client.post(reverse("insights_impact_account", args=[row.pk]) + query, {"counts": counts})


def _names(response) -> dict[str, list[str]]:
    page = BeautifulSoup(response.content, "html.parser")
    shown = {}
    for key, heading in LISTS.items():
        section = page.find(attrs={"aria-labelledby": heading})
        if section:
            shown[key] = [name.text for name in section.select(".account-row__name")]
    return shown


def _text(response) -> str:
    return " ".join(BeautifulSoup(response.content, "html.parser").get_text(" ").split())


def test_the_lists_are_in_alphabetical_order_without_the_bot_user(admin_client, bot):
    for uid, name in (("3", "yusuf"), ("2", "Bram"), ("4", "Ada")):
        account(uid, f"user{uid}", name=name)
    account("5", "zed")
    account("6", "scanner", name="Scanner", is_platform_bot=True)
    account("7", "group_214_bot", name="publisher")

    response = admin_client.get(URL)

    assert _names(response) == {"left_out": ["publisher", "Scanner"], "counted": ["Ada", "Bram", "yusuf", "zed"]}
    text = _text(response)
    assert "The platform marks it as a bot" in text
    assert "It belongs to a project or group access token" in text
    assert "daiv-bot" not in text
    assert "The bot user isn’t listed: its merge requests count for the person who asked for them." in text


def test_the_page_says_what_a_change_applies_to_and_links_back(admin_client):
    page = BeautifulSoup(admin_client.get(URL).content, "html.parser")

    assert page.select_one(".page-lede").text == (
        "Switch off an account that a tool uses. The change applies to every figure on Impact, before and since DAIV."
    )
    assert page.select_one(f"a[href='{reverse('insights_impact')}']").text == "← Impact"


def test_an_account_shows_what_it_merged_since_the_history_starts(sync):
    ada, idle = account("7", "ada"), account("8", "idle")
    merge_request(sync, 1, ada)
    merge_request(sync, 2, ada, target_branch="release")
    merge_request(sync, 3, ada, state="closed", merged_at=None)
    merge_request(sync, 4, ada, state="open", merged_at=None)
    merge_request(sync, 5, ada, merged_at=sync.history_since - timedelta(seconds=1))

    assert [(row.name, row.count) for row in ImpactAccounts().counted] == [("ada", 2), ("idle", 0)]
    assert idle.pk


def test_a_large_id_is_not_grouped(admin_client):
    row = account("7", "ada", pk=1234567)

    page = BeautifulSoup(admin_client.get(URL).content, "html.parser")

    switch = page.find(attrs={"role": "switch"})
    assert (switch["id"], switch["data-url"]) == ("account-1234567", reverse("insights_impact_account", args=[row.pk]))


def test_a_switch_moves_the_account_and_says_who_did_when(admin_client, admin_user):
    row = account("7", "ada", name="Ada")

    response = _save(admin_client, row, "false")

    assert _names(response) == {"left_out": ["Ada"], "counted": []}
    assert "<html" not in response.content.decode()
    assert "Left out by an administrator," in _text(response)
    assert "Every account is left out." in _text(response)
    row.refresh_from_db()
    assert (row.automated_override, row.override_by) == (True, admin_user)

    response = _save(admin_client, row, "true")

    assert _names(response) == {"left_out": [], "counted": ["Ada"]}
    assert "Counted by an administrator," in _text(response)
    assert "No account is left out." in _text(response)


def test_an_administrators_choice_replaces_the_reason(admin_client):
    row = account("7", "scanner", is_platform_bot=True)

    text = _text(_save(admin_client, row, "true"))

    assert "The platform marks it as a bot" not in text


def test_a_commit_author_stays_in_its_list(admin_client, sync, bot):
    build = author("build-agent", mail("build"))
    commits_by(merge_request(sync, 1, bot), [(build, "build-agent", mail("build"), 4, 1)])

    page = admin_client.get(URL)
    assert _names(page)["authors"] == ["build-agent"]
    assert "3 commits" in _text(page)

    response = _save(admin_client, build, "false")

    assert _names(response)["authors"] == ["build-agent"]
    assert "Left out by an administrator," in _text(response)


def test_authors_who_all_have_an_account_have_no_list(admin_client, sync, bot):
    account("7", "ada", name="Ada")
    commits_by(merge_request(sync, 1, bot), [(author("Ada", mail("ada")), "Ada", mail("ada"), 4, 0)])

    assert "authors" not in _names(admin_client.get(URL))


def test_no_email_address_is_shown(admin_client, sync, bot):
    account("7", mail("leaky"), name=mail("ada"), email=mail("private"))
    nameless = author("", mail("nameless"))
    named = author(mail("git"), mail("git"))
    commits_by(
        merge_request(sync, 1, bot), [(nameless, "", mail("nameless"), 1, 0), (named, mail("git"), mail("git"), 1, 0)]
    )

    response = admin_client.get(URL)

    assert _names(response) == {"left_out": [], "counted": ["ada"], "authors": ["git", "nameless"]}
    html = response.content.decode()
    assert not [name for name in ("leaky", "ada", "private", "nameless", "git") if mail(name) in html]


def test_a_search_finds_names_and_usernames_in_every_list_and_page(admin_client, sync, bot):
    for index in range(ACCOUNTS_PER_PAGE + 1):
        account(f"1{index:03}", f"user{index:03}", name=f"User {index:03}")
    account("7", "zz-tool", name="Zed")
    account("8", "tool-bot", name="Scanner", is_platform_bot=True)
    tool = author("My Tool", mail("t"))
    commits_by(merge_request(sync, 1, bot), [(tool, "My Tool", mail("t"), 1, 0)])

    assert len(_names(admin_client.get(URL))["counted"]) == ACCOUNTS_PER_PAGE
    assert _names(admin_client.get(URL, {"page": 2}))["counted"] == ["User 050", "Zed"]
    assert _names(admin_client.get(URL, {"q": " TOOL "})) == {
        "left_out": ["Scanner"],
        "counted": ["Zed"],
        "authors": ["My Tool"],
    }
    assert _names(admin_client.get(URL, {"q": "zed"})) == {"counted": ["Zed"]}


def test_a_page_past_the_end_shows_the_last(admin_client):
    rows = [account(f"1{index:03}", f"user{index:03}") for index in range(ACCOUNTS_PER_PAGE + 1)]

    response = _save(admin_client, rows[-1], "false", "?page=2")

    assert len(_names(response)["counted"]) == ACCOUNTS_PER_PAGE


def test_a_switch_keeps_the_search(admin_client):
    ada, _bo = account("7", "ada"), account("8", "bo")

    assert _names(_save(admin_client, ada, "false", "?q=ada")) == {"left_out": ["ada"]}


def test_a_page_without_accounts_says_why(admin_client, bot):
    assert "No accounts yet Accounts show here once DAIV has fetched the merge history." in _text(admin_client.get(URL))

    account("7", "ada")
    assert "No account matches “<b>x”" in _text(admin_client.get(URL, {"q": "<b>x"}))


def test_htmx_gets_the_lists_alone(admin_client):
    account("7", "ada")

    response = admin_client.get(URL, headers={"HX-Request": "true"})

    assert "<html" not in response.content.decode()
    assert "HX-Request" in response["Vary"]
    assert _names(response)["counted"] == ["ada"]


def test_github_says_pull_requests(admin_client):
    account("7", "ada", provider="github")
    account("8", "bo")

    with patch.object(codebase_settings, "CLIENT", GitPlatform.GITHUB):
        response = admin_client.get(URL)

    assert _names(response)["counted"] == ["ada"]
    page = BeautifulSoup(response.content, "html.parser").find(id="account-lists").get_text()
    assert "Their pull requests and commits don’t count." in page
    assert "merge request" not in page


def test_a_member_can_neither_see_nor_change(member_client, client):
    row = account("7", "ada", name="Ada")

    page, saved = member_client.get(URL), _save(member_client, row, "false")

    assert (page.status_code, saved.status_code) == (403, 403)
    assert "Ada" not in page.content.decode()
    assert _save(client, row, "false").status_code == 302
    row.refresh_from_db()
    assert row.automated_override is None


def test_a_switch_refuses_what_is_not_its_own(admin_client, bot):
    row, foreign = account("7", "ada"), account("9", "bo", provider="github")

    assert _save(admin_client, bot, "false").status_code == 404
    assert _save(admin_client, foreign, "false").status_code == 404
    assert _save(admin_client, row, "maybe").status_code == 400
    assert admin_client.get(reverse("insights_impact_account", args=[row.pk])).status_code == 405
    assert not PlatformAccount.objects.exclude(automated_override=None).exists()


def test_the_history_changes_nothing_in_code_velocity(admin_user, sync):
    now = datetime.now(UTC)
    MergeMetric.objects.create(
        platform="gitlab",
        repo_id="g/a",
        merge_request_iid=1,
        source_branch="x",
        target_branch="main",
        merged_at=now,
        lines_added=5,
    )
    window = insights.window_for("7d")
    before = insights.velocity(admin_user, window)

    merge_request(sync, 2, account("7", "ada"), target_branch="release", merged_at=now)

    assert insights.velocity(admin_user, window) == before


def test_a_removed_person_is_neither_listed_nor_found_nor_corrected(admin_client, bot, sync):
    zoe = account("7", "zoe-k", name="Zoe Kite")
    nia = author("Nia", mail("nia"))
    account("8", "ada", name="Ada")
    commits_by(merge_request(sync, 1, bot), [(nia, "Nia", mail("nia"), 2, 0), (zoe, "Zoe Kite", mail("zoe"), 1, 0)])
    assert _names(admin_client.get(URL)) == {"left_out": [], "counted": ["Ada", "Zoe Kite"], "authors": ["Nia"]}

    for person in (zoe, nia):
        PersonRemoval(person).run()

    assert _names(admin_client.get(URL)) == {"left_out": [], "counted": ["Ada"]}
    assert not any(_names(admin_client.get(URL, {"q": "zoe"})).values())
    for person in (zoe, nia):
        assert _save(admin_client, person, "").status_code == 404
