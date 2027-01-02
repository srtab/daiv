import csv
import html
import io
import json
import re
import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import ANY, patch

from django.core.cache import cache
from django.db import OperationalError, connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.html import escapejs

import pytest
from asgiref.sync import async_to_sync
from bs4 import BeautifulSoup
from dashboard import landing
from dashboard import views as dashboard_views
from dashboard.comparisons import CHECKED, COMPARISONS
from dashboard.conf import DashboardSettings
from dashboard.conf import settings as dashboard_settings
from dashboard.home import NEEDS_YOU_LIMIT
from dashboard.sidebar import Sidebar, SidebarLists
from dashboard.tasks import BOT_USERNAME_CACHE_KEY, BOT_USERNAME_PENDING_KEY
from notifications.choices import EnvelopeStatus
from notifications.models import RunAudience, RunEnvelope
from notifications.needs_you import NeedsYou
from pydantic import HttpUrl
from sessions.inbox.merge_request_jobs import NOT_STARTED_CLOSED
from sessions.models import (
    EventKind,
    MergeRequestOwnership,
    MergeRequestState,
    QuietReason,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
    SpendTask,
)
from sessions.spend_ledger import COLUMNS
from skills.models import DisabledBuiltinSkill

from accounts.models import APIKey, User
from codebase.base import GitPlatform
from codebase.clients import RepoClient
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryCatalog, ServiceAccountRepository
from core.conf import settings as core_settings
from daiv import DOCS_URL, __version__
from schedules.models import DispatchError, Frequency, ScheduledJob, ScheduleTemplate
from tests.unit_tests.conftest import choose_language, json_ld
from tests.unit_tests.dashboard.factories import make_firing, make_schedule, spend_record, spend_run, spend_session
from tests.unit_tests.htmltree import TextByTestId
from tests.unit_tests.sessions.conftest import grant_read_access
from tests.unit_tests.sessions.inbox.conftest import make_event
from tests.unit_tests.translation_stub import catalog


@pytest.fixture(autouse=True)
def _forget_bot_username():
    cache.delete_many([BOT_USERNAME_CACHE_KEY, BOT_USERNAME_PENDING_KEY])


def _local_noon(days_ago: int) -> datetime:
    return timezone.make_aware(datetime.combine(timezone.localdate() - timedelta(days=days_ago), time(12)))


def _make_run(user, trigger_type):
    session = Session.objects.create(thread_id=str(uuid.uuid4()), origin=trigger_type, repo_id="daiv/test", user=user)
    return Run.objects.create(
        session=session, status=RunStatus.SUCCESSFUL, trigger_type=trigger_type, repo_id="daiv/test", user=user
    )


@pytest.mark.django_db
class TestHomepage:
    def test_anonymous_sees_the_homepage(self):
        response = Client().get(reverse("homepage"))
        assert response.status_code == 200
        assert "dashboard/homepage.html" in [t.name for t in response.templates]

    def test_stays_in_english_when_the_instance_default_is_portuguese(self, portuguese_default):

        response = Client().get(reverse("homepage"))

        assert response["Content-Language"] == "en"
        assert '<html lang="en"' in response.content.decode()

    def test_signed_in_user_is_sent_to_the_dashboard(self, member_client):
        response = member_client.get(reverse("homepage"))
        assert response.status_code == 302
        assert response.url == reverse("dashboard")

    def test_faq_json_ld_repeats_the_visible_faq(self):
        content = Client().get(reverse("homepage")).content.decode()

        faq_page = json_ld(content)["FAQPage"]
        assert [(q["name"], q["acceptedAnswer"]["text"]) for q in faq_page["mainEntity"]] == [
            (faq.question, faq.answer) for faq in landing.FAQS
        ]
        for faq in landing.FAQS:
            assert faq.answer in content

    def test_footer_links_the_social_accounts_the_json_ld_names(self):
        content = Client().get(reverse("homepage")).content.decode()

        footer = BeautifulSoup(content, "html.parser").select_one("footer.landing-footer")
        for link in landing.SOCIAL_LINKS:
            assert "me" in footer.find("a", href=link.url)["rel"]
        assert json_ld(content)["Organization"]["sameAs"] == [link.url for link in landing.SOCIAL_LINKS]

    def test_json_ld_entities_reference_each_other_by_id(self):
        content = Client(HTTP_HOST="daiv.internal.example").get(reverse("homepage")).content.decode()

        blocks = json_ld(content)
        organization = blocks["Organization"]
        assert (organization["@id"], organization["logo"]["url"]) == (
            "https://daivagent.com/#organization",
            "https://daivagent.com/web-app-manifest-512x512.png",
        )
        publishers = [blocks[kind]["publisher"] for kind in ("WebSite", "SoftwareApplication")]
        assert publishers == [{"@id": organization["@id"]}] * 2

    def test_title_and_description_fit_a_search_result(self):
        soup = BeautifulSoup(Client().get(reverse("homepage")).content, "html.parser")

        assert len(soup.title.string) <= 60
        assert len(soup.find("meta", attrs={"name": "description"})["content"]) <= 150

    def test_skip_link_lands_on_main(self):
        soup = BeautifulSoup(Client().get(reverse("homepage")).content, "html.parser")

        skip_link = soup.find("a", class_="skip-link")
        assert soup.find(id=skip_link["href"].removeprefix("#")).name == "main"

    def test_demo_video_is_described_on_the_page(self):
        soup = BeautifulSoup(Client().get(reverse("homepage")).content, "html.parser")

        assert soup.find(id=soup.video["aria-describedby"]).get_text(strip=True)

    def test_json_ld_and_hero_state_the_definition_on_daivagent_com(self):
        content = Client(HTTP_HOST="daiv.internal.example").get(reverse("homepage")).content.decode()

        app = json_ld(content)["SoftwareApplication"]
        assert (app["url"], app["description"], app["softwareVersion"]) == (
            "https://daivagent.com/",
            landing.DEFINITION,
            __version__,
        )
        hero = BeautifulSoup(content, "html.parser").select_one("section.landing-hero")
        assert landing.DEFINITION in hero.get_text(" ", strip=True)

    def test_hero_deploy_link_is_the_quickstart(self):
        content = Client().get(reverse("homepage")).content.decode()

        assert f'href="{landing.QUICKSTART_URL}"' in content

    def test_demo_plays_muted_and_never_on_its_own(self):
        content = Client().get(reverse("homepage")).content.decode()

        assert re.search(r"<video[^>]*\bmuted\b[^>]*\bplaysinline\b[^>]*\bpreload=\"none\"", content)
        assert "autoplay" not in content
        assert '<source src="/static/dashboard/video/demo.mp4" type="video/mp4">' in content

    def test_links_every_comparison(self):
        content = Client().get(reverse("homepage")).content.decode()

        for comparison in COMPARISONS:
            assert f'href="{reverse("comparison", args=[comparison.slug])}"' in content


@pytest.mark.django_db
class TestPrivacy:
    def test_daivagent_com_shows_the_contact_without_writing_it_out(self, monkeypatch):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl("https://daivagent.com"))

        response = Client().get(reverse("privacy"))

        assert response.status_code == 200
        content = response.content.decode()
        assert landing.PRIVACY_CONTACT not in content
        soup = BeautifulSoup(content, "html.parser")
        for decoy in soup.select("a span.hidden"):
            decoy.decompose()
        links = soup.find_all("a", href=reverse("privacy_contact"))
        assert links
        assert {link.get_text() for link in links} == {landing.PRIVACY_CONTACT}

    def test_it_tells_contributors_what_is_kept_about_them(self, monkeypatch):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl("https://daivagent.com"))

        soup = BeautifulSoup(Client().get(reverse("privacy")).content, "html.parser")

        assert soup.find("time")["datetime"] == "2027-01-02"
        text = " ".join(soup.find("article").get_text(" ").split())
        assert (
            "collect when you visit them, sign in or contribute to a repository DAIV works in, who receives it, and "
            "how to reach us."
        ) in text
        assert "and the people who contribute to the repositories it works in." in text
        headings = [heading["id"] for heading in soup.select("article h2")]
        assert headings[headings.index("accounts") + 1] == "contributing"
        assert "whoever opened it, was assigned to it or wrote one of its commits;" in text
        assert (
            "We then keep only your GitHub user ID and a code made from each address, to recognize them. The names of "
            "repositories and branches stay as they are, even if they contain your username."
        ) in text

    def test_the_contact_link_opens_a_mail_to_the_address(self, monkeypatch):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl("https://daivagent.com"))

        response = Client().get(reverse("privacy_contact"))

        assert response.status_code == 302
        assert response["Location"] == f"mailto:{landing.PRIVACY_CONTACT}"

    @pytest.mark.parametrize("name", ["privacy", "privacy_contact"])
    def test_another_install_has_no_notice(self, monkeypatch, name):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl("https://daiv.internal.example"))

        assert Client().get(reverse(name)).status_code == 404

    @pytest.mark.parametrize(
        ("external_url", "linked"), [("https://daivagent.com", True), ("https://daiv.internal.example", False)]
    )
    @pytest.mark.parametrize("path", ["/", "/this-does-not-exist"], ids=["homepage", "not-found"])
    def test_footer_links_the_notice_on_daivagent_com_only(self, monkeypatch, external_url, linked, path):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl(external_url))

        content = Client().get(path).content.decode()

        footer = BeautifulSoup(content, "html.parser").select_one("footer.landing-footer")
        assert (footer.find("a", href=reverse("privacy")) is not None) is linked

    def test_signing_out_sets_no_cookie_but_the_session(self, settings, member_client):
        response = member_client.post(reverse("account_logout"))

        assert set(response.cookies) == {settings.SESSION_COOKIE_NAME}


@pytest.mark.django_db
class TestComparison:
    @pytest.mark.parametrize("comparison", COMPARISONS, ids=lambda comparison: comparison.slug)
    def test_page_shows_both_sides_with_their_sources(self, comparison):
        response = Client().get(reverse("comparison", args=[comparison.slug]))

        assert response.status_code == 200
        content = response.content.decode()
        assert f"DAIV and {comparison.name}</h1>" in content
        assert f'<meta property="og:title" content="DAIV and {comparison.name} compared">' in content
        for row in comparison.rows:
            for source in (*row.daiv.sources, *row.theirs.sources):
                assert f'href="{source}"' in content

    def test_unknown_comparison_is_not_found(self):
        assert Client().get("/compare/nothing-like-this/").status_code == 404

    def test_signed_in_user_can_read_it_without_links_into_the_homepage(self, member_client):
        response = member_client.get(reverse("comparison", args=[COMPARISONS[0].slug]))

        assert response.status_code == 200
        assert f'href="{reverse("homepage")}#' not in response.content.decode()

    def test_sitemap_lists_every_comparison(self):
        content = Client().get(reverse("sitemap")).content.decode()

        for comparison in COMPARISONS:
            assert reverse("comparison", args=[comparison.slug]) in content
        assert f"<lastmod>{CHECKED:%Y-%m-%d}</lastmod>" in content

    def test_page_says_when_it_was_checked(self):
        content = Client().get(reverse("comparison", args=[COMPARISONS[0].slug])).content.decode()

        assert f"as of {CHECKED:%B %Y}." in content

    def test_json_ld_dates_the_comparison(self):
        comparison = COMPARISONS[0]
        content = Client().get(reverse("comparison", args=[comparison.slug])).content.decode()

        data = json_ld(content)["WebPage"]
        assert (data["dateModified"], data["url"]) == (
            f"{CHECKED:%Y-%m-%d}",
            f"https://daivagent.com/compare/{comparison.slug}/",
        )
        assert [item["name"] for item in data["about"]] == ["DAIV", comparison.name]

    @pytest.mark.parametrize("comparison", COMPARISONS, ids=lambda comparison: comparison.slug)
    def test_meta_description_fits_a_search_snippet(self, comparison):
        content = Client().get(reverse("comparison", args=[comparison.slug])).content.decode()

        description = BeautifulSoup(content, "html.parser").find("meta", attrs={"name": "description"})["content"]
        # SEO tools cut snippets at about 920px of 16px Arial, which this copy reaches near 130 characters.
        assert comparison.name in description
        assert len(description) <= 130

    def test_json_ld_has_breadcrumbs_from_home_through_compare(self):
        comparison = COMPARISONS[0]
        content = Client(HTTP_HOST="daiv.internal.example").get(reverse("comparison", args=[comparison.slug]))

        breadcrumbs = json_ld(content.content)["BreadcrumbList"]
        assert [(item["position"], item["name"], item["item"]) for item in breadcrumbs["itemListElement"]] == [
            (1, "Home", "https://daivagent.com/"),
            (2, "Compare", "https://daivagent.com/#compare"),
            (3, comparison.name, f"https://daivagent.com/compare/{comparison.slug}/"),
        ]

    @pytest.mark.parametrize("comparison", COMPARISONS, ids=lambda comparison: comparison.slug)
    def test_each_source_link_names_where_it_goes(self, comparison):
        content = Client().get(reverse("comparison", args=[comparison.slug])).content.decode()

        links = BeautifulSoup(content, "html.parser").select(".landing-compare__sources a")
        assert links
        for link in links:
            assert link.get_text() in link["aria-label"]
            assert link["href"].removeprefix("https://") in link["aria-label"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "canonical"),
    [
        ("/?utm_source=x", "https://daivagent.com/"),
        (f"/compare/{COMPARISONS[0].slug}/", f"https://daivagent.com/compare/{COMPARISONS[0].slug}/"),
    ],
)
def test_canonical_points_at_daivagent_com_on_any_host(path, canonical):
    content = Client(HTTP_HOST="daiv.internal.example").get(path).content.decode()

    assert f'<link rel="canonical" href="{canonical}">' in content
    assert f'<meta property="og:url" content="{canonical}">' in content


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["/", f"/compare/{COMPARISONS[0].slug}/"])
def test_share_image_is_on_daivagent_com_on_any_host(path):
    content = Client(HTTP_HOST="daiv.internal.example").get(path).content.decode()

    image = "https://daivagent.com/static/dashboard/img/social-preview.png"
    assert f'<meta property="og:image" content="{image}">' in content
    assert '<meta name="twitter:card" content="summary_large_image">' in content


@pytest.mark.django_db
def test_sitemap_lists_urls_at_daivagent_com_on_any_host():
    content = Client(HTTP_HOST="daiv.internal.example").get(reverse("sitemap")).content.decode()

    locations = re.findall(r"<loc>(.*?)</loc>", content)
    assert locations
    assert all(location.startswith("https://daivagent.com/") for location in locations)


UMAMI_WEBSITE_ID = uuid.UUID("0b6bd0c4-5d6c-4f2e-9a43-1d2e3f4a5b6c")
UMAMI_TAG = f'data-website-id="{UMAMI_WEBSITE_ID}"'
UMAMI_EVENTS_SCRIPT = "dashboard/js/analytics.js"
COMPARISON = ("comparison", [COMPARISONS[0].slug])


@pytest.mark.django_db
class TestUmamiAnalytics:
    @pytest.fixture
    def umami(self, monkeypatch):
        monkeypatch.setattr(dashboard_settings, "UMAMI_WEBSITE_ID", UMAMI_WEBSITE_ID)
        monkeypatch.setattr(dashboard_settings, "UMAMI_SCRIPT_URL", "https://stats.example.com/script.js")

    def test_off_unless_an_install_sets_a_website_id(self, monkeypatch):
        monkeypatch.delenv("DAIV_UMAMI_WEBSITE_ID", raising=False)
        monkeypatch.setattr(dashboard_settings, "UMAMI_WEBSITE_ID", DashboardSettings().UMAMI_WEBSITE_ID)

        content = Client().get(reverse("homepage")).content.decode()

        assert "data-website-id" not in content
        assert UMAMI_EVENTS_SCRIPT not in content

    @pytest.mark.usefixtures("umami")
    @pytest.mark.parametrize(("name", "args"), [("homepage", []), COMPARISON])
    def test_public_pages_load_the_tracker_for_signed_out_visitors(self, name, args):
        content = Client().get(reverse(name, args=args)).content.decode()

        assert f'<script defer src="https://stats.example.com/script.js" {UMAMI_TAG}' in content
        assert UMAMI_EVENTS_SCRIPT in content

    @pytest.mark.usefixtures("umami")
    @pytest.mark.parametrize(("name", "args"), [COMPARISON, ("dashboard", [])])
    def test_signed_in_users_are_never_tracked(self, member_client, name, args):
        response = member_client.get(reverse(name, args=args))
        content = response.content.decode()

        assert response.status_code == 200
        assert UMAMI_TAG not in content
        assert UMAMI_EVENTS_SCRIPT not in content


@pytest.mark.django_db
class TestHomeTitle:
    def test_page_is_called_home(self, member_client):
        content = member_client.get(reverse("dashboard")).content.decode()

        assert "<title>Home — DAIV</title>" in content
        assert ">Home</h1>" in content

    def test_team_statistics_live_on_insights(self, member_client):
        response = member_client.get(reverse("dashboard"))

        assert "activity" not in response.context
        assert "periods" not in response.context
        assert reverse("insights") in response.content.decode()


def _make_session(user, origin, *, status=RunStatus.SUCCESSFUL, days_ago=0):
    session = Session.objects.create(
        thread_id=str(uuid.uuid4()), origin=origin, repo_id="daiv/test", user=user, last_active_at=_local_noon(days_ago)
    )
    Run.objects.create(
        session=session,
        status=status,
        trigger_type=origin,
        repo_id="daiv/test",
        user=user,
        created_at=_local_noon(days_ago),
    )
    return session


def _gave_up(session, *, days_ago=0):
    """CI on the session's merge request ran out of attempts ``days_ago``."""
    make_event(
        session, EventKind.CI_FAILED, wake=False, reason=QuietReason.BUDGET_SPENT, merge_request_iid=9,
        created_at=_local_noon(days_ago),
    )  # fmt: skip


def _mcp_url() -> str:
    return f"{str(core_settings.EXTERNAL_URL).rstrip('/')}/mcp/"


def _add_run(session, *, days_ago):
    return Run.objects.create(
        session=session,
        status=RunStatus.SUCCESSFUL,
        trigger_type=session.origin,
        repo_id="daiv/test",
        user=session.user,
        created_at=_local_noon(days_ago),
    )


def _list_count(client, url: str) -> int:
    return client.get(url).context["paginator"].count


def test_every_origin_has_a_segment_colour():
    from dashboard.insights import ORIGIN_SEGMENT_CSS

    assert set(ORIGIN_SEGMENT_CSS) == set(SessionOrigin)


def _add_latest_run(session, status, *, days_ago=0, trigger_type=None, prompt="", **fields):
    run = Run.objects.create(
        session=session,
        status=status,
        trigger_type=trigger_type or session.origin,
        repo_id=session.repo_id,
        user=session.user,
        prompt=prompt,
        **fields,
    )
    Run.objects.filter(pk=run.pk).update(created_at=_local_noon(days_ago), finished_at=_local_noon(days_ago))
    Session.objects.filter(pk=session.pk).update(last_active_at=_local_noon(days_ago))
    return run


def _classified_session(user, envelope_status, *, days_ago=0):
    session = Session.objects.create(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/test", user=user, title="Scan"
    )
    run = _add_latest_run(session, RunStatus.SUCCESSFUL, days_ago=days_ago)
    RunEnvelope.objects.create(run=run, status=envelope_status)
    return session


def _failing_schedule(user, **fields):
    defaults = {
        "name": "Nightly audit",
        "prompt": "p",
        "repos": [{"repo_id": "daiv/test", "ref": ""}],
        "frequency": Frequency.DAILY,
        "time": "09:00",
        "is_enabled": True,
        "failing_since": _local_noon(1),
        "dispatch_error": DispatchError.UNEXPECTED,
    }
    return ScheduledJob.objects.create(user=user, **(defaults | fields))


def _needs_you(client):
    return client.get(reverse("dashboard")).context["needs_you"]


def _keys(panel):
    return [item.outcome.key for item in panel["items"]]


@pytest.mark.django_db
class TestNeedsYouPanel:
    def test_lists_every_source_questions_first(self, member_user, member_client):
        _classified_session(member_user, EnvelopeStatus.NEEDS_ATTENTION)
        _classified_session(member_user, EnvelopeStatus.FOUND_ISSUES)
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT)
        _gave_up(_make_session(member_user, SessionOrigin.MR_WEBHOOK, days_ago=2), days_ago=2)
        _failing_schedule(member_user)
        _make_session(member_user, SessionOrigin.UI_JOB, status=RunStatus.FAILED)
        _make_session(member_user, SessionOrigin.CHAT)

        panel = _needs_you(member_client)

        assert _keys(panel) == [
            "needs-input",
            "failed",
            "cant-run",
            "ci-still-failing",
            "found-issues",
            "needs-attention",
        ]
        assert panel["total"] == 6

    def test_schedule_links_to_its_page_and_says_why(self, member_user, member_client):
        schedule = _failing_schedule(member_user)

        (item,) = _needs_you(member_client)["items"]

        assert item.url == reverse("schedule_detail", kwargs={"pk": schedule.pk})
        assert item.title == "Nightly audit"
        assert item.detail == schedule.dispatch_error_message

    def test_a_newer_run_resolves_the_session(self, member_user, member_client):
        answered = _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT, days_ago=1)
        _add_latest_run(answered, RunStatus.RUNNING)
        fixed = _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED, days_ago=1)
        _add_latest_run(fixed, RunStatus.SUCCESSFUL)
        reclassified = _classified_session(member_user, EnvelopeStatus.FOUND_ISSUES, days_ago=1)
        _add_latest_run(reclassified, RunStatus.SUCCESSFUL)

        assert _needs_you(member_client)["items"] == []

    def test_a_retry_resolves_the_failed_session(self, member_user, member_client):
        failed = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/test", user=member_user
        )
        _add_latest_run(failed, RunStatus.FAILED, days_ago=1, prompt="Fix the flaky test")
        retry = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/test", user=member_user
        )
        _add_latest_run(retry, RunStatus.RUNNING, prompt="Fix the flaky test")

        assert _needs_you(member_client)["items"] == []

    def test_a_later_run_of_the_schedule_resolves_its_failed_run(self, member_user, member_client):
        schedule = _failing_schedule(member_user, failing_since=None, dispatch_error="")
        sessions = [
            Session.objects.create(
                thread_id=str(uuid.uuid4()),
                origin=SessionOrigin.SCHEDULE,
                repo_id="daiv/test",
                user=member_user,
                scheduled_job=schedule,
            )
            for _ in range(2)
        ]
        _add_latest_run(sessions[0], RunStatus.FAILED, days_ago=1, prompt="Audit")
        _add_latest_run(sessions[1], RunStatus.SUCCESSFUL, prompt="Audit")

        assert _needs_you(member_client)["items"] == []

    def test_a_teammates_run_of_the_same_prompt_is_not_your_retry(self, admin_user, member_user, member_client):
        failed = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, repo_id="daiv/test", user=member_user
        )
        _add_latest_run(failed, RunStatus.FAILED, days_ago=1, prompt="Fix the failing tests")
        theirs = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, repo_id="daiv/test", user=admin_user
        )
        _add_latest_run(theirs, RunStatus.SUCCESSFUL, prompt="Fix the failing tests")

        assert _keys(_needs_you(member_client)) == ["failed"]

    def test_a_teammates_question_in_a_thread_you_joined_is_not_yours(self, admin_user, member_user, member_client):
        shared = _make_session(member_user, SessionOrigin.MR_WEBHOOK, days_ago=1)
        Run.objects.create(
            session=shared,
            status=RunStatus.WAITING_INPUT,
            trigger_type=SessionOrigin.MR_WEBHOOK,
            repo_id="daiv/test",
            external_username=admin_user.username,
        )

        assert _needs_you(member_client)["items"] == []

    def test_a_different_prompt_is_not_a_retry(self, member_user, member_client):
        failed = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/test", user=member_user
        )
        _add_latest_run(failed, RunStatus.FAILED, days_ago=1, prompt="Fix the flaky test")
        other = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/test", user=member_user
        )
        _add_latest_run(other, RunStatus.SUCCESSFUL, prompt="Bump the dependencies")

        assert _keys(_needs_you(member_client)) == ["failed"]

    def test_a_run_you_cancelled_does_not_need_you(self, member_user, member_client):
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/test", user=member_user
        )
        _add_latest_run(session, RunStatus.FAILED, cancel_requested_at=timezone.now())

        assert _needs_you(member_client)["items"] == []

    def test_findings_and_a_given_up_watch_age_out_after_a_week(self, member_user, member_client):
        _classified_session(member_user, EnvelopeStatus.FOUND_ISSUES, days_ago=6)
        _classified_session(member_user, EnvelopeStatus.NEEDS_ATTENTION, days_ago=8)
        _gave_up(_make_session(member_user, SessionOrigin.MR_WEBHOOK, days_ago=8), days_ago=8)

        assert _keys(_needs_you(member_client)) == ["found-issues"]

    def test_a_failure_leaves_fourteen_days_after_it_finished(self, member_user, member_client):
        for days_ago in (13, 15):
            session = _bare_session(member_user, SessionOrigin.UI_JOB)
            _add_latest_run(session, RunStatus.FAILED, days_ago=days_ago, prompt=f"Task {days_ago}")

        assert [item.at for item in _needs_you(member_client)["items"]] == [_local_noon(13)]

    def test_an_old_question_stays(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT, days_ago=60)

        assert _keys(_needs_you(member_client)) == ["needs-input"]

    def test_a_question_outranks_older_and_newer_failures(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED, days_ago=0)
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT, days_ago=1)
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED, days_ago=2)

        assert _keys(_needs_you(member_client)) == ["needs-input", "failed", "failed"]

    def test_a_question_in_a_session_whose_ci_watch_gave_up_shows_as_the_question(self, member_user, member_client):
        _gave_up(_make_session(member_user, SessionOrigin.MR_WEBHOOK, status=RunStatus.WAITING_INPUT))

        assert _keys(_needs_you(member_client)) == ["needs-input"]

    def test_ci_that_passed_after_giving_up_is_cleared(self, member_user, member_client):
        session = _make_session(member_user, SessionOrigin.MR_WEBHOOK, days_ago=2)
        _gave_up(session, days_ago=2)
        make_event(session, EventKind.CI_PASSED, merge_request_iid=9, created_at=timezone.now() - timedelta(days=1))

        assert _needs_you(member_client)["items"] == []

    def test_all_clear_and_schedules_that_will_not_run_stay_out(self, member_user, member_client):
        _classified_session(member_user, EnvelopeStatus.ALL_CLEAR)
        _failing_schedule(member_user, is_enabled=False)
        _failing_schedule(member_user, failing_since=None, dispatch_error="")

        assert _needs_you(member_client)["items"] == []

    def test_a_service_accounts_run_an_admin_hears_as_the_fallback_says_whose_and_why(
        self, admin_user, admin_client, service_account
    ):
        rt = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, repo_id="acme/infra", user=service_account
        )
        RunAudience.objects.create(run=_add_latest_run(rt, RunStatus.FAILED), user=admin_user, fallback=True)
        own = _make_session(admin_user, SessionOrigin.CHAT, status=RunStatus.FAILED, days_ago=1)

        soup = BeautifulSoup(admin_client.get(reverse("dashboard")).content, "html.parser")

        items = {li.a["href"]: li for li in soup.select('[data-testid="needs-you-items"] li')}
        rt_item = items[reverse("session_detail", args=[rt.thread_id])]
        own_item = items[reverse("session_detail", args=[own.thread_id])]
        glyph = rt_item.select_one('[role="img"]')
        assert glyph["aria-label"] == "RT (service account)"
        assert glyph.parent.get_text(strip=True) == "RT"
        assert rt_item.select_one(".meta-pill").get_text(strip=True) == "As admin"
        assert own_item.select_one('[role="img"]') is None
        assert own_item.select_one(".meta-pill") is None

    def test_a_service_account_that_cant_run_shows_since_when_and_no_as_admin_pill(
        self, admin_user, admin_client, service_account
    ):
        started = timezone.make_aware(datetime(2026, 12, 12, 9, 14))
        User.objects.filter(pk=service_account.pk).update(
            default_agent_model="off:model-x", default_model_failing_since=started
        )

        soup = BeautifulSoup(admin_client.get(reverse("dashboard")).content, "html.parser")

        [item] = soup.select('[data-testid="needs-you-items"] li')
        assert item.a["href"] == reverse("service_account_detail", args=[service_account.pk])
        assert item.select_one('[data-outcome="cant-run"]') is not None
        assert "since Dec 12, 09:14" in item.get_text(" ", strip=True)
        assert "Default model off:model-x is no longer available" in item.get_text(" ", strip=True)
        assert item.select_one(".meta-pill") is None

    @pytest.mark.parametrize(
        ("expires_in", "outcome", "tone", "detail", "time"),
        [
            (timedelta(days=14), "key-expiring", "found", 'Key expiring API key "RT production" expires', "in 14 days"),
            (timedelta(days=-3), "key-expired", "fail", 'Key expired API key "RT production" expired', "since {date}"),
        ],
        ids=["expiring", "expired"],
    )
    def test_a_service_accounts_key_shows_its_stage_key_icon_glyph_and_time_and_no_as_admin_pill(
        self, admin_user, admin_client, service_account, expires_in, outcome, tone, detail, time
    ):
        expires_at = timezone.now() + expires_in
        _, prefix, hashed = APIKey.objects.key_generator.generate()
        APIKey.objects.create(
            user=service_account, name="RT production", prefix=prefix, hashed_key=hashed, expires_at=expires_at
        )
        date = timezone.localtime(expires_at).strftime("%b %-d, %Y")

        response = admin_client.get(reverse("dashboard"))

        [item] = BeautifulSoup(response.content, "html.parser").select('[data-testid="needs-you-items"] li')
        text = item.get_text(" ", strip=True)
        assert item.a["href"] == reverse("service_account_detail", args=[service_account.pk]) + "#api-keys"
        assert f"outcome--{tone}" in item.a["class"]
        assert item.select_one(f'[data-outcome="{outcome}"] span[style*="icons/key.svg"]') is not None
        assert text == f"RT {detail} {date} RT {time.format(date=date)}"
        assert item.select_one('[role="img"]')["aria-label"] == "RT (service account)"
        assert item.select_one(".meta-pill") is None
        assert response.context["needs_you"]["see_all"] == []

    def test_a_teammates_items_do_not_appear(self, admin_user, admin_client, member_user):
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        _classified_session(member_user, EnvelopeStatus.FOUND_ISSUES)
        _failing_schedule(member_user)

        panel = _needs_you(admin_client)

        assert panel["items"] == []
        assert panel["total"] == 0

    def test_leaves_out_archived_sessions(self, member_user, member_client):
        asking = _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT)
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        Session.objects.filter(pk=asking.pk).update(archived_at=timezone.now())

        assert _keys(_needs_you(member_client)) == ["failed"]

    def test_caps_the_list_and_links_to_the_lists_it_came_from(self, member_user, member_client):
        for days_ago in range(NEEDS_YOU_LIMIT + 2):
            _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED, days_ago=days_ago)
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT)

        panel = _needs_you(member_client)

        assert len(panel["items"]) == NEEDS_YOU_LIMIT
        assert panel["total"] == NEEDS_YOU_LIMIT + 3
        assert _keys(panel) == ["needs-input"] + ["failed"] * (NEEDS_YOU_LIMIT - 1)
        failures = [item.at for item in panel["items"][1:]]
        assert failures == sorted(failures, reverse=True)
        urls = [link["url"] for link in panel["see_all"]]
        assert urls == [
            f"{reverse('session_list')}?scope=mine&status=FAILED",
            f"{reverse('session_list')}?scope=mine&status=WAITING_INPUT",
        ]
        assert _list_count(member_client, urls[0]) == NEEDS_YOU_LIMIT + 2

    def test_empty_state(self, member_client):
        content = member_client.get(reverse("dashboard")).content.decode()

        assert "Nothing needs you" in content

    def test_seeds_the_nav_with_the_total_it_lists(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)

        with patch.object(NeedsYou, "count") as recount:
            content = member_client.get(reverse("dashboard")).content.decode()

        recount.assert_not_called()
        assert "needs_you_count: 1" in content


@pytest.mark.django_db
class TestNeedsYouIsReadOnce:
    @pytest.mark.parametrize(
        ("url_name", "query"),
        [
            ("dashboard", ""),
            ("notifications:list", ""),
            ("notifications:list", "?tab=updates"),
            ("artifact_list", ""),
            ("sandbox_envs:list", ""),
        ],
    )
    def test_a_page_reads_the_items_once_and_never_counts(self, member_user, member_client, mocker, url_name, query):
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        items, count = mocker.spy(NeedsYou, "items"), mocker.spy(NeedsYou, "count")

        content = member_client.get(reverse(url_name) + query).content.decode()

        assert (items.call_count, count.call_count) == (1, 0)
        assert "needs_you_count: 1" in content

    @pytest.mark.parametrize("url_name", ["dashboard", "notifications:list"])
    def test_a_page_about_it_fails_rather_than_say_nothing_waits(self, member_client, url_name):
        with patch.object(NeedsYou, "items", side_effect=OperationalError("gone")), pytest.raises(OperationalError):
            member_client.get(reverse(url_name))


@pytest.mark.django_db
class TestWaysToUse:
    def test_gitlab_instance(self, member_client):
        content = member_client.get(reverse("dashboard")).content.decode()

        assert "On GitLab" in content
        for label in ("daiv", "daiv-auto", "daiv-max"):
            assert f">{label}</code>" in content
        assert "@test-user" in content
        assert "@test-user /plan" in content
        assert "merge request comment" in content
        assert f"claude mcp add daiv --transport http {_mcp_url()}" in content
        assert reverse("api_keys") in content
        assert reverse("session_new_chat") in content
        assert reverse("runs:agent_run_new") not in content
        assert "hand off a task to one or many repositories" in content

    def test_github_instance(self, member_client):
        with patch.object(codebase_settings, "CLIENT", GitPlatform.GITHUB):
            content = member_client.get(reverse("dashboard")).content.decode()

        assert "On GitHub" in content
        assert "pull request comment" in content
        assert "merge request comment" not in content

    def test_mcp_url_is_the_external_url_not_the_request_host(self, member_client):
        response = member_client.get(reverse("dashboard"), HTTP_HOST="daiv-web:8000")

        assert response.context["ways"]["mcp_url"] == _mcp_url()

    def test_falls_back_to_the_label_when_the_platform_is_unreachable(self, member_client):
        RepoClient.create_instance.side_effect = RuntimeError("platform down")

        ways = member_client.get(reverse("dashboard")).context["ways"]

        assert ways["bot_mention"] == "@daiv"

    def test_an_unresolved_username_is_not_looked_up_again_on_every_load(self, member_client):
        RepoClient.create_instance.side_effect = RuntimeError("platform down")
        member_client.get(reverse("dashboard"))
        RepoClient.create_instance.reset_mock()

        member_client.get(reverse("dashboard"))

        RepoClient.create_instance.assert_not_called()

    def test_suggests_no_skill_that_the_viewers_runs_do_not_load(self, member_client):
        def suggested() -> set[str]:
            ways = member_client.get(reverse("dashboard")).context["ways"]
            return {command["name"] for command in ways["slash_commands"]}

        before = suggested()
        DisabledBuiltinSkill.objects.create(name="code-review")

        assert {"/code-review", "/help", "/clear"} <= before
        assert suggested() == before - {"/code-review"}

    def test_a_fold_that_starts_open_after_your_week(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT)

        main = BeautifulSoup(member_client.get(reverse("dashboard")).content, "html.parser").select_one("main")
        sections = main.select('[data-testid="your-week"], [data-testid="ways-to-use"]')

        assert [node["data-testid"] for node in sections] == ["your-week", "ways-to-use"]
        assert sections[1].name == "details"
        assert sections[1].has_attr("open")
        heading = main.select_one("#ways-heading")
        assert heading.name == "h2"
        assert not heading.find_parent("summary")

    def test_someone_new_gets_the_intro_and_the_slash_commands_open(self, member_user, member_client):
        def ways():
            return BeautifulSoup(member_client.get(reverse("dashboard")).content, "html.parser").select_one(
                '[data-testid="ways-to-use"]'
            )

        intro = "Start work from wherever you already are"
        first = ways()
        assert intro in first.get_text()
        assert first.select_one('[data-testid="ways-git"] details').has_attr("open")
        _make_session(member_user, SessionOrigin.CHAT)
        later = ways()
        assert intro not in later.get_text()
        assert not later.select_one('[data-testid="ways-git"] details').has_attr("open")


@pytest.mark.django_db
class TestFirstVisit:
    def _page(self, client) -> BeautifulSoup:
        return BeautifulSoup(client.get(reverse("dashboard")).content, "html.parser").select_one("main")

    def _order(self, page: BeautifulSoup) -> list[str]:
        sections = page.select('[data-testid="needs-you"], [data-testid="your-week"], [data-testid^="ways-"]')
        return [node["data-testid"] for node in sections]

    def test_nothing_started_and_nothing_waiting_opens_on_the_ways_to_start(self, member_user, member_client):
        page = self._page(member_client)

        assert self._order(page) == ["ways-to-use", "ways-dashboard", "ways-git", "ways-editor", "needs-you"]
        needs_you = page.select_one('[data-testid="needs-you"]')
        assert "Nothing needs you. Questions waiting for your answer" in needs_you.get_text()
        assert not needs_you.select(".empty-state")
        assert f"Welcome, {member_user.name or member_user.email}" in page.get_text()

    def test_something_waiting_comes_first_even_before_the_first_run(self, admin_user, admin_client, service_account):
        expires_at = timezone.now() + timedelta(days=3)
        APIKey.objects.create(user=service_account, name="CI", prefix="p", hashed_key="h", expires_at=expires_at)

        page = self._page(admin_client)

        assert self._order(page) == ["needs-you", "ways-to-use", "ways-git", "ways-editor", "ways-dashboard"]
        assert f"Welcome, {admin_user.name or admin_user.email}" in page.get_text()

    def test_the_first_run_brings_the_usual_page(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT)

        page = self._page(member_client)

        ways = ["ways-to-use", "ways-git", "ways-editor", "ways-dashboard"]
        assert self._order(page) == ["needs-you", "your-week", *ways]
        assert page.select_one('[data-testid="needs-you"] .empty-state')
        assert f"Welcome back, {member_user.name or member_user.email}" in page.get_text()


def _insights(client, **params):
    return client.get(reverse("insights"), params).context


def _merge(repo_id, *, daiv_commits=0, days_ago=0, iid=None):
    from codebase.models import MergeMetric

    return MergeMetric.objects.create(
        repo_id=repo_id,
        merge_request_iid=iid or MergeMetric.objects.count() + 1,
        merged_at=_local_noon(days_ago),
        target_branch="main",
        source_branch="feature",
        platform="gitlab",
        total_commits=4,
        daiv_commits=daiv_commits,
        lines_added=10,
        lines_removed=3,
    )


@pytest.mark.django_db
class TestInsightsPage:
    def test_renders_with_seven_days_by_default(self, member_client):
        response = member_client.get(reverse("insights"))

        assert response.status_code == 200
        assert response.context["current_period"] == "7d"
        assert "<title>Insights — DAIV</title>" in response.content.decode()

    def test_compares_with_the_seven_days_before(self, member_user, member_client):
        for days_ago in (0, 6):
            _make_session(member_user, SessionOrigin.CHAT, days_ago=days_ago)
        Run.objects.filter(session__last_active_at=_local_noon(6)).update(created_at=_local_noon(6))
        earlier = _make_session(member_user, SessionOrigin.CHAT, days_ago=9)
        Run.objects.filter(session=earlier).update(created_at=_local_noon(9))

        context = _insights(member_client)

        assert context["activity"]["total"] == 2
        assert context["activity"]["total_change"] == {"direction": "up", "amount": "100%", "was": "1", "tone": "good"}
        chat = context["breakdown"]["segments"][0]
        assert chat["value"] == 2
        assert (chat["change"]["was"], chat["change"]["relative"], chat["change"]["tone"]) == ("1", "100%", "good")

    def test_a_portuguese_page_gives_the_split_bar_widths_a_style_can_read(self, member_user, member_client):
        choose_language(member_user, "pt")
        _make_session(member_user, SessionOrigin.ISSUE_WEBHOOK)
        for _ in range(7):
            _make_session(member_user, SessionOrigin.CHAT)

        page = member_client.get(reverse("insights")).content.decode()

        assert 'style="width: 12.5%"' in page

    def test_a_session_active_in_both_periods_counts_in_both(self, member_user, member_client):
        session = _make_session(member_user, SessionOrigin.CHAT)
        _add_run(session, days_ago=9)

        (chat,) = _insights(member_client)["breakdown"]["segments"]

        assert (chat["value"], chat["change"]["was"]) == (1, "1")

    def test_a_sub_second_change_in_duration_is_no_change(self, member_user, member_client):
        current = _make_session(member_user, SessionOrigin.CHAT)
        earlier = _make_session(member_user, SessionOrigin.CHAT, days_ago=9)
        then, now = _local_noon(9), timezone.now()
        Run.objects.filter(session=earlier).update(
            created_at=then, started_at=then, finished_at=then + timedelta(seconds=62)
        )
        Run.objects.filter(session=current).update(started_at=now, finished_at=now + timedelta(seconds=62.4))

        change = _insights(member_client)["activity"]["avg_duration_change"]

        assert change["direction"] == "flat"

    def test_all_time_has_no_comparison(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT)

        context = _insights(member_client, period="all")

        assert context["previous_window"] is None
        assert context["activity"]["total_change"] is None
        assert context["breakdown"]["segments"][0]["change"] is None

    def test_every_count_matches_the_list_its_link_opens(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT, days_ago=6)
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        _make_session(member_user, SessionOrigin.ISSUE_WEBHOOK, days_ago=8)

        breakdown = _insights(member_client)["breakdown"]

        for segment in breakdown["segments"]:
            assert _list_count(member_client, segment["url"]) == segment["value"], segment["label"]
        assert _list_count(member_client, breakdown["sessions_url"]) == breakdown["sessions_total"] == 2
        assert _list_count(member_client, breakdown["sessions_failed_url"]) == breakdown["sessions_failed"] == 1

    def test_a_stopped_session_is_not_one_whose_latest_run_failed(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        stopped = _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        stopped.runs.update(cancel_requested_at=timezone.now())

        breakdown = _insights(member_client)["breakdown"]

        assert _list_count(member_client, breakdown["sessions_failed_url"]) == breakdown["sessions_failed"] == 1

    def test_archived_sessions_are_still_counted(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT)
        archived = _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        Session.objects.filter(pk=archived.pk).update(archived_at=timezone.now())

        breakdown = _insights(member_client)["breakdown"]

        assert (breakdown["sessions_total"], breakdown["sessions_failed"]) == (2, 1)
        assert _list_count(member_client, breakdown["sessions_url"]) == 2
        assert _list_count(member_client, breakdown["sessions_failed_url"]) == 1

    def test_runs_chart_has_a_column_per_day_by_outcome(self, member_user, member_client):
        changed = _make_session(member_user, SessionOrigin.UI_JOB, days_ago=2)
        Run.objects.filter(session=changed).update(code_changes=True, created_at=_local_noon(2))
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)

        chart = _insights(member_client)["activity"]["chart"]

        assert [c["label"] for c in chart["columns"]][-1] == "Today"
        assert len(chart["columns"]) == 7
        assert {item["label"]: item["count"] for item in chart["legend"]} == {
            "Changed code": 1,
            "Done, no changes": 0,
            "Needs input": 0,
            "Failed": 1,
        }
        two_days_ago = chart["columns"][4]
        assert [(s["label"], s["count"]) for s in two_days_ago["segments"]] == [("Changed code", 1)]
        assert _list_count(member_client, two_days_ago["url"]) == 1

    @pytest.mark.parametrize(
        "fields",
        [{"cancel_requested_at": timezone.now()}, {"error_message": NOT_STARTED_CLOSED}],
        ids=["stopped", "never-ran"],
    )
    def test_a_stopped_or_never_run_run_is_no_failure(self, member_user, member_client, fields):
        _make_session(member_user, SessionOrigin.CHAT)
        unfailed = _make_session(member_user, SessionOrigin.API_JOB, status=RunStatus.FAILED)
        unfailed.runs.update(**fields)

        activity = _insights(member_client)["activity"]

        assert {item["label"]: item["count"] for item in activity["chart"]["legend"]}["Failed"] == 0
        assert (activity["total"], activity["success_rate"]) == (2, "100%")

    def test_success_rate_change_is_in_points_and_was_a_rate(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        earlier = _make_session(member_user, SessionOrigin.CHAT, days_ago=9)
        Run.objects.filter(session=earlier).update(created_at=_local_noon(9))

        change = _insights(member_client)["activity"]["success_rate_change"]

        assert change == {"direction": "down", "amount": "100 pts", "was": "100%", "tone": "bad"}

    def test_no_runs_shows_an_empty_state_not_a_blank_chart(self, member_client):
        response = member_client.get(reverse("insights"))

        assert response.context["activity"]["chart"]["empty"] is True
        content = response.content.decode()
        assert 'data-testid="runs-chart-empty"' in content
        assert 'data-testid="runs-chart"' not in content

    def test_today_has_no_over_time_column(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT)

        response = member_client.get(reverse("insights"), {"period": "today"})

        assert response.context["breakdown"]["has_sparks"] is False
        assert "Over time" not in response.content.decode()

    def test_one_day_has_no_chart(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT)

        assert _insights(member_client, period="today")["activity"]["chart"] is None

    def test_long_periods_group_by_week(self, member_user, member_client):
        _make_session(member_user, SessionOrigin.CHAT, days_ago=20)

        chart = _insights(member_client, period="30d")["activity"]["chart"]

        assert 5 <= len(chart["columns"]) <= 6

    def test_sparkline_counts_a_session_on_each_day_it_ran(self, member_user, member_client):
        session = _make_session(member_user, SessionOrigin.CHAT)
        _add_run(session, days_ago=1)

        (chat,) = _insights(member_client)["breakdown"]["segments"]

        assert [bar["count"] for bar in chat["spark"]] == [0, 0, 0, 0, 0, 1, 1]


@pytest.mark.django_db
class TestInsightsVelocity:
    def test_a_member_sees_merges_on_repositories_they_can_read(self, member_user, member_client):
        from tests.unit_tests.sessions.conftest import grant_read_access

        grant_read_access(member_user, "daiv/readable")
        _merge("daiv/readable", daiv_commits=2)
        _merge("daiv/readable")
        _merge("daiv/hidden", daiv_commits=1)

        velocity = _insights(member_client)["velocity"]

        assert velocity["total_merges"] == 2
        assert velocity["daiv_merges"] == 1
        assert velocity["daiv_merges_pct"] == "50%"

    def test_a_member_without_access_sees_no_section(self, member_client):
        _merge("daiv/hidden")

        response = member_client.get(reverse("insights"))

        assert response.context["velocity"] is None
        assert 'data-testid="insights-velocity"' not in response.content.decode()

    def test_an_admin_sees_every_repository(self, admin_client):
        _merge("daiv/one", daiv_commits=1)
        _merge("daiv/two")

        velocity = _insights(admin_client)["velocity"]

        assert velocity["total_merges"] == 2

    def test_merges_chart_splits_by_daiv_involvement(self, admin_client):
        _merge("daiv/one", daiv_commits=1, days_ago=1)
        _merge("daiv/one", days_ago=1)
        _merge("daiv/one", days_ago=10)

        chart = _insights(admin_client)["velocity"]["chart"]

        assert {item["label"]: item["count"] for item in chart["legend"]} == {"Involved DAIV": 1, "People only": 1}
        assert chart["columns"][5]["total"] == 2


def _week(client):
    return client.get(reverse("dashboard")).context["your_week"]


def _week_run(session, status=RunStatus.SUCCESSFUL, *, days_ago=0, trigger_type=None, **fields):
    run = Run.objects.create(
        session=session,
        status=status,
        trigger_type=trigger_type or session.origin,
        repo_id=session.repo_id,
        user=session.user,
        **fields,
    )
    Run.objects.filter(pk=run.pk).update(created_at=_local_noon(days_ago))
    return run


def _bare_session(user, origin=SessionOrigin.CHAT, *, days_ago=0, title="Work"):
    return Session.objects.create(
        thread_id=str(uuid.uuid4()),
        origin=origin,
        repo_id="daiv/test",
        user=user,
        title=title,
        last_active_at=_local_noon(days_ago),
    )


@pytest.mark.django_db
class TestYourWeek:
    def test_counts_your_runs_by_outcome(self, member_user, member_client):
        session = _bare_session(member_user)
        _week_run(session, code_changes=True)
        _week_run(session)
        _week_run(session, RunStatus.WAITING_INPUT)
        flagged = _week_run(session, days_ago=1)
        RunEnvelope.objects.create(run=flagged, status=EnvelopeStatus.FOUND_ISSUES)
        _week_run(session, RunStatus.FAILED)
        _week_run(session, RunStatus.FAILED, cancel_requested_at=timezone.now())
        _week_run(session, RunStatus.FAILED, error_message=NOT_STARTED_CLOSED)
        _week_run(session, RunStatus.RUNNING)

        week = _week(member_client)

        legend = {item["label"]: item["count"] for item in week["chart"]["legend"]}
        assert legend == {"Changed code": 1, "Done, no changes": 1, "Needed you": 2, "Failed": 1}
        assert (week["runs"], week["sessions"]) == (5, 1)

    def test_still_counts_archived_sessions(self, member_user, member_client):
        _week_run(_bare_session(member_user))
        archived = _bare_session(member_user, title="Archived work")
        _week_run(archived, RunStatus.FAILED, merge_request_iid=7)
        Session.objects.filter(pk=archived.pk).update(archived_at=timezone.now())

        week = _week(member_client)

        assert (week["runs"], week["sessions"]) == (2, 2)
        assert len(week["merge_requests"]) == 1
        assert "archived=all" in week["chart"]["columns"][-1]["url"]

    def test_only_your_sessions_and_the_last_seven_days(self, admin_user, member_user, member_client):
        mine = _bare_session(member_user, days_ago=7)
        _week_run(mine, days_ago=6)
        _week_run(mine, days_ago=7)
        _week_run(_bare_session(admin_user), RunStatus.FAILED)

        week = _week(member_client)

        assert week["runs"] == 1
        assert [c["total"] for c in week["chart"]["columns"]] == [1, 0, 0, 0, 0, 0, 0]
        assert week["chart"]["columns"][-1]["label"] == "Today"

    def test_a_day_opens_your_sessions_active_that_day(self, member_user, member_client):
        session = _bare_session(member_user, days_ago=2)
        _week_run(session, days_ago=2)

        column = _week(member_client)["chart"]["columns"][4]

        assert column["total"] == 1
        assert "scope=mine" in column["url"]
        assert _list_count(member_client, column["url"]) == 1

    def test_a_day_opens_the_sessions_that_ran_that_day_even_if_active_since(self, member_user, member_client):
        session = _bare_session(member_user)
        _week_run(session, days_ago=2)
        _week_run(session)

        column = _week(member_client)["chart"]["columns"][4]

        assert _list_count(member_client, column["url"]) == 1

    def test_counts_only_the_runs_you_started_in_a_shared_thread(self, admin_user, member_user, member_client):
        session = _bare_session(member_user, SessionOrigin.MR_WEBHOOK)
        _week_run(session)
        Run.objects.create(
            session=session,
            status=RunStatus.SUCCESSFUL,
            trigger_type=SessionOrigin.MR_WEBHOOK,
            repo_id="daiv/test",
            external_username=admin_user.username,
        )

        assert _week(member_client)["runs"] == 1

    def test_one_session_is_singular(self, member_user, member_client):
        session = _bare_session(member_user)
        _week_run(session)
        _week_run(session)

        content = " ".join(member_client.get(reverse("dashboard")).content.decode().split())

        assert "in 1 session" in content
        assert "1 sessions" not in content

    def test_a_merge_request_keeps_the_url_an_older_run_has(self, member_user, member_client):
        session = _bare_session(member_user)
        _week_run(session, days_ago=1, merge_request_iid=7, merge_request_web_url="https://x/7")
        _week_run(session, merge_request_iid=7)

        assert _week(member_client)["merge_requests"][0]["url"] == "https://x/7"

    def test_merge_requests_are_listed_once_newest_first(self, member_user, member_client):
        for iid, days_ago in [(1, 5), (2, 4), (3, 3), (4, 2)]:
            session = _bare_session(member_user, title=f"Change {iid}")
            _week_run(session, days_ago=days_ago, merge_request_iid=iid, merge_request_web_url=f"https://x/{iid}")
            _week_run(session, days_ago=days_ago, merge_request_iid=iid)

        week = _week(member_client)

        assert [mr["iid"] for mr in week["merge_requests"]] == [4, 3, 2]
        assert (week["merge_requests_total"], week["merge_requests_more"]) == (4, 1)
        assert week["merge_requests"][0]["title"] == "Change 4"

    @pytest.mark.parametrize("state", [MergeRequestState.MERGED, MergeRequestState.CLOSED])
    def test_a_merge_request_carries_its_state(self, member_user, member_client, state):
        session = _bare_session(member_user)
        _week_run(session, merge_request_iid=7)
        MergeRequestOwnership.objects.create(
            session=session,
            repo_id=session.repo_id,
            merge_request_iid=7,
            source_branch="chore/x",
            merged=state == MergeRequestState.MERGED,
            closed_at=timezone.now(),
        )

        assert _week(member_client)["merge_requests"][0]["state"] == state

    def test_a_merge_request_daiv_does_not_own_is_open(self, member_user, member_client):
        _week_run(_bare_session(member_user), merge_request_iid=7)

        assert _week(member_client)["merge_requests"][0]["state"] == MergeRequestState.OPEN

    def test_started_from_groups_triggers(self, member_user, member_client):
        session = _bare_session(member_user, SessionOrigin.ISSUE_WEBHOOK)
        _week_run(session)
        _week_run(session, trigger_type=SessionOrigin.MR_WEBHOOK)
        _week_run(session, trigger_type=SessionOrigin.MCP_JOB)
        _week_run(session, trigger_type=SessionOrigin.CHAT)

        assert _week(member_client)["started_from"] == [
            {"label": "GitLab", "count": 2},
            {"label": "Your editor", "count": 1},
            {"label": "Here", "count": 1},
        ]

    def test_a_submodule_merge_counts_as_started_from_the_platform(self, member_user, member_client):
        session = _bare_session(member_user, SessionOrigin.CHAT)
        _week_run(session, trigger_type=SessionOrigin.SUBMODULE_MERGE)

        assert _week(member_client)["started_from"] == [{"label": "GitLab", "count": 1}]

    def test_started_from_covers_every_trigger(self, member_user, member_client):
        session = _bare_session(member_user, SessionOrigin.API_JOB)
        for origin in SessionOrigin.values:
            _week_run(session, trigger_type=origin)

        week = _week(member_client)

        assert sum(source["count"] for source in week["started_from"]) == week["runs"] == len(SessionOrigin.values)
        assert {"label": "GitLab", "count": 4} in week["started_from"]

    def test_quiet_week_shows_a_nudge(self, member_user, member_client):
        _week_run(_bare_session(member_user, days_ago=10), days_ago=10)

        response = member_client.get(reverse("dashboard"))

        assert response.context["your_week"]["chart"]["empty"] is True
        assert 'data-testid="your-week-empty"' in response.content.decode()

    def test_hidden_when_you_have_no_sessions(self, member_client):
        response = member_client.get(reverse("dashboard"))

        assert response.context["your_week"] is None
        assert 'data-testid="your-week"' not in response.content.decode()

    def test_shown_when_all_your_sessions_are_archived(self, member_user, member_client):
        archived = _make_session(member_user, SessionOrigin.CHAT)
        Session.objects.filter(pk=archived.pk).update(archived_at=timezone.now())

        assert member_client.get(reverse("dashboard")).context["your_week"] is not None


@pytest.mark.django_db
class TestSidebarListsView:
    def test_requires_login(self, client):
        response = client.get(reverse("sidebar_lists"))

        assert response.status_code == 302
        assert response.url.startswith("/accounts/login/")

    @pytest.mark.parametrize(("query", "limit"), [("", 8), ("?limit=16", 16), ("?limit=9999", 9999), ("?limit=abc", 8)])
    def test_parses_limit(self, member_client, mocker, query, limit):
        spy = mocker.patch.object(Sidebar, "for_request")
        spy.return_value.lists.return_value = SidebarLists()

        member_client.get(reverse("sidebar_lists") + query)

        spy.assert_called_once_with(ANY, viewing="", viewing_schedule=None)
        spy.return_value.lists.assert_called_once_with(limit=limit)

    @pytest.mark.parametrize(
        ("query", "viewing", "viewing_schedule"),
        [
            ("?viewing=thread-1&schedule=", "thread-1", None),
            ("?schedule=1234", "", 1234),
            ("?schedule=x", "", None),
            ("?schedule=1,234", "", None),
        ],
    )
    def test_passes_what_the_page_shows(self, member_client, mocker, query, viewing, viewing_schedule):
        spy = mocker.patch.object(Sidebar, "for_request")
        spy.return_value.lists.return_value = SidebarLists()

        member_client.get(reverse("sidebar_lists") + query)

        spy.assert_called_once_with(ANY, viewing=viewing, viewing_schedule=viewing_schedule)

    def test_shows_what_needs_you_from_one_read(self, member_user, member_client, mocker):
        _make_session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        items, count = mocker.spy(NeedsYou, "items"), mocker.spy(NeedsYou, "count")

        lists = member_client.get(reverse("sidebar_lists")).context["nav_sidebar"]

        assert (lists.needs_you.total, lists.sessions) == (1, ())
        assert (items.call_count, count.call_count) == (1, 0)

    def test_an_unreadable_needs_you_still_refreshes_the_lists(self, member_user, member_client):
        session = _make_session(member_user, SessionOrigin.CHAT)

        with patch.object(NeedsYou, "items", side_effect=OperationalError("gone")):
            response = member_client.get(reverse("sidebar_lists"))

        assert response.status_code == 200
        lists = response.context["nav_sidebar"]
        assert lists.needs_you.failed is True
        assert [row.thread_id for row in lists.sessions] == [session.thread_id]

    @pytest.mark.parametrize(("query", "section"), [("?section=schedules", "schedules"), ("", "")])
    def test_highlights_the_section_of_the_page_it_refreshes(self, member_client, query, section):
        response = member_client.get(reverse("sidebar_lists") + query)

        assert response.context["nav_active_section"] == section
        heading = BeautifulSoup(response.content, "html.parser").select_one('[data-testid="nav-scheduled-heading"]')
        assert ("sidebar__nav-item--active" in heading["class"]) is bool(section)


def _spend_page(client, **params):
    return client.get(reverse("insights_spend"), params)


@pytest.fixture
def other_user(django_user_model):
    return django_user_model.objects.create_user(username="other", email="other@x.io")


@pytest.mark.django_db
class TestInsightsSpendPage:
    def test_signed_out_visitors_are_sent_to_sign_in(self, client):
        assert _spend_page(client).status_code == 302

    @pytest.mark.parametrize(("client_fixture", "scope"), [("admin_client", "all"), ("member_client", "mine")])
    def test_opens_on_thirty_days_and_on_everyone_for_admins_and_mine_for_members(self, request, client_fixture, scope):
        response = _spend_page(request.getfixturevalue(client_fixture))

        assert response.status_code == 200
        assert (response.context["current_period"], response.context["current_scope"]) == ("30d", scope)
        assert response.context["nav_active_section"] == "insights"

    def test_an_invalid_period_or_scope_falls_back_to_the_default(self, member_client):
        context = _spend_page(member_client, period="1y", scope="theirs").context

        assert (context["current_period"], context["current_scope"]) == ("30d", "mine")

    def test_an_empty_period_says_so_alone(self, admin_client):
        soup = BeautifulSoup(_spend_page(admin_client).content, "html.parser")

        assert soup.select_one("[data-testid=spend-empty]").get_text(strip=True) == "Nothing was spent in this period"
        assert soup.select_one("[data-testid=spend-summary]") is None

    def test_the_insights_views_link_each_other_on_the_same_period(self, admin_client):
        names = ("insights", "insights_spend", "insights_impact")
        for name in names:
            soup = BeautifulSoup(admin_client.get(reverse(name), {"period": "90d"}).content, "html.parser")
            nav = soup.select_one("nav[aria-label=Insights]")
            assert [a["href"] for a in nav.select("a")] == [f"{reverse(other)}?period=90d" for other in names]
            assert nav.select_one("[aria-current]")["href"] == f"{reverse(name)}?period=90d"

    def test_tiles_badges_panels_and_tables_render(self, admin_user, admin_client):
        for index in range(7):
            run = spend_run(spend_session(admin_user, repo_id=f"r/{index}"), days_ago=index * 4)
            spend_record(run, model=f"m{index}", cost=str(index + 1), days_ago=index * 4, cache_reported=True)
        old = spend_run(spend_session(admin_user), days_ago=40)
        spend_record(old, days_ago=40, cost="1", cache_reported=True, cache_read_tokens=90)

        soup = BeautifulSoup(_spend_page(admin_client).content, "html.parser")

        tiles = [tile["data-testid"] for tile in soup.select(".stat-tile[data-testid^=tile-]")]
        assert tiles == ["tile-cost", "tile-tokens", "tile-cache", "tile-runs", "tile-avg", "tile-avg-changed"]
        tones = {
            tile["data-testid"]: tile.select_one("[data-testid=change-badge]")["data-tone"]
            for tile in soup.select(".stat-tile[data-testid^=tile-]")
            if tile.select_one("[data-testid=change-badge]")
        }
        assert (tones["tile-cost"], tones["tile-cache"], tones["tile-runs"]) == ("bad", "bad", "neutral")
        assert len(soup.select("[data-testid=spend-split]")) == 2
        assert soup.select("[data-testid=spend-chart] [data-testid=chart-card][role=tooltip]")
        repos = soup.select_one("[data-testid=breakdown-repository]")
        assert len(repos.select("[data-testid=hidden-row]")) == 2
        assert (
            repos.select_one("[data-testid=show-all]").get_text(" ", strip=True).startswith("Show all 7 repositories")
        )
        assert repos.select_one("[data-testid=rest-row]")
        started_by = soup.select_one("[data-testid=breakdown-started_by]")
        assert started_by.select_one("[data-testid=show-all]") is None
        assert soup.select_one("[data-testid=top-sessions]")
        assert soup.select_one("[data-testid=download-csv]")["href"].endswith("?period=30d&scope=all")

    def test_the_activity_chart_has_no_hover_cards(self, admin_user, admin_client):
        for days_ago in (0, 3):
            spend_run(spend_session(admin_user), days_ago=days_ago)

        soup = BeautifulSoup(admin_client.get(reverse("insights")).content, "html.parser")

        assert soup.select_one("[data-testid=runs-chart]")
        assert soup.select("[data-testid=chart-card]") == []

    def test_rows_without_a_list_say_why(self, admin_user, admin_client):
        spend_record(spend_run(spend_session(admin_user)))
        spend_record(None, task=SpendTask.MEMORY_CONSOLIDATION, repo_id="acme/api", cost="1")

        soup = BeautifulSoup(_spend_page(admin_client).content, "html.parser")
        people = soup.select_one("[data-testid=breakdown-person]")

        daiv = next(span for span in people.select("[data-testid=no-link]") if span.find(string=True).strip() == "DAIV")
        assert daiv["title"]
        assert daiv.select_one(".sr-only").get_text(strip=True) == f"({daiv['title']})"

    def test_the_mine_scope_says_what_it_covers(self, member_user, member_client):
        spend_record(spend_run(spend_session(member_user)))

        soup = BeautifulSoup(_spend_page(member_client).content, "html.parser")

        assert soup.select_one("[data-testid=mine-note]")
        assert "What your work with DAIV cost." in soup.get_text()

    def test_a_member_sees_nothing_from_a_repository_they_cannot_read(self, member_user, other_user, member_client):
        grant_read_access(member_user, "acme/api")
        spend_record(spend_run(spend_session(member_user)), model="mine-model")
        spend_record(spend_run(spend_session(other_user, repo_id="acme/api", title="Shared")), model="shared-model")
        secret = spend_run(spend_session(other_user, repo_id="acme/secret", title="Secret session"))
        spend_record(secret, model="secret-model", unpriced_tokens=5, cost="0", provider="secret-provider")

        mine = _spend_page(member_client, scope="mine")
        everyone = _spend_page(member_client, scope="all")

        assert mine.context["totals"]["cost"] == Decimal("1")
        assert everyone.context["totals"]["cost"] == Decimal("2")
        page = everyone.content.decode()
        for leak in ("acme/secret", "secret-model", "Secret session", "Secret-Provider"):
            assert leak not in page
        assert everyone.context["coverage"]["unpriced_models"] == []


def _streamed(response) -> str:
    """The body of a response streamed from an async iterator, as ASGI serves it."""

    async def _collect():
        return b"".join([chunk.encode() if isinstance(chunk, str) else chunk async for chunk in response])

    return async_to_sync(_collect)().decode()


@pytest.mark.django_db
class TestSpendExport:
    @pytest.fixture(autouse=True)
    def _fresh_throttle(self):
        cache.clear()

    @staticmethod
    def _csv(client, **params):
        response = client.get(reverse("insights_spend_export"), params)
        assert response.status_code == 200
        return response, list(csv.DictReader(io.StringIO(_streamed(response))))

    def test_past_ten_exports_an_hour_the_next_waits(self, admin_user, admin_client):
        statuses = [admin_client.get(reverse("insights_spend_export")).status_code for _ in range(11)]

        assert statuses == [200] * 10 + [429]

    def test_the_cost_column_sums_to_the_page_total(self, admin_user, admin_client):
        for index in range(3):
            spend_record(spend_run(spend_session(admin_user)), cost=f"{index}.25", days_ago=index)
        spend_record(None, task=SpendTask.TITLE, user=admin_user, cost="0.5")
        spend_record(spend_run(spend_session(admin_user), days_ago=45), cost="9", days_ago=45)

        response, rows = self._csv(admin_client, period="30d")

        total = _spend_page(admin_client, period="30d").context["totals"]["cost"]
        assert sum(Decimal(row["cost_usd"]) for row in rows) == total
        assert response["Content-Type"] == "text/csv; charset=utf-8"
        assert response["Content-Disposition"].startswith('attachment; filename="daiv-spend-')

    def test_a_portuguese_reader_gets_machine_dates_and_numbers(self, admin_user, admin_client):
        choose_language(admin_user, "pt")
        spend_record(spend_run(spend_session(admin_user)), cost="1234.5")

        response, rows = self._csv(admin_client, period="30d")

        today = timezone.localdate()
        start = (today - timedelta(days=29)).isoformat()
        assert response["Content-Disposition"] == f'attachment; filename="daiv-spend-{start}-{today.isoformat()}.csv"'
        assert rows[0]["cost_usd"] == "1234.500000"
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z", rows[0]["occurred_at"])

    def test_the_header_follows_the_contract(self, admin_client):
        response = admin_client.get(reverse("insights_spend_export"))

        header = _streamed(response).splitlines()[0]

        assert header.split(",") == list(COLUMNS)

    def test_a_value_a_spreadsheet_would_run_as_a_formula_is_quoted(self, admin_client):
        spend_record(
            None, task=SpendTask.TITLE, deleted_user_id=7, person_name='=HYPERLINK("http://x")', repo_id="@acme/api"
        )

        _response, rows = self._csv(admin_client)

        assert (rows[0]["person"], rows[0]["repo_id"]) == ('\'=HYPERLINK("http://x")', "'@acme/api")
        assert rows[0]["cost_usd"] == "1.000000"

    def test_a_service_account_is_named_by_its_name(self, service_account, admin_client):
        spend_record(spend_run(spend_session(service_account)))

        _response, rows = self._csv(admin_client, scope="all")

        assert [(row["person"], row["person_kind"]) for row in rows] == [("RT", "user")]

    def test_a_member_never_gets_a_row_from_a_private_repository(self, member_user, other_user, member_client):
        grant_read_access(member_user, "acme/api")
        spend_record(spend_run(spend_session(other_user, repo_id="acme/api")))
        spend_record(spend_run(spend_session(other_user, repo_id="acme/secret")), repo_id="acme/secret")

        _response, rows = self._csv(member_client, scope="all")

        assert [row["repo_id"] for row in rows] == ["acme/api"]


@pytest.mark.django_db
def test_a_signed_in_page_starts_with_a_skip_link_to_main(member_client):
    page = BeautifulSoup(member_client.get(reverse("dashboard")).content, "html.parser")

    first_link = page.body.find("a")
    assert "skip-link" in first_link["class"]
    assert page.find(id=first_link["href"].removeprefix("#")).name == "main"


@pytest.mark.django_db
class TestErrorPages:
    def test_an_unknown_address_gets_the_landing_404_page(self):
        response = Client().get("/this-does-not-exist")

        assert response.status_code == 404
        assert "404.html" in [t.name for t in response.templates]
        page = BeautifulSoup(response.content, "html.parser")
        assert page.select_one('meta[name="robots"]')["content"] == "noindex"
        assert {reverse("homepage"), DOCS_URL, reverse("blog:index")} <= {a["href"] for a in page.select("main a")}
        assert {link.url for link in landing.SOCIAL_LINKS} <= {a["href"] for a in page.select("footer a")}

    def test_a_signed_in_user_is_sent_back_to_the_dashboard(self, member_client):
        response = member_client.get("/this-does-not-exist")

        assert response.status_code == 404
        assert BeautifulSoup(response.content, "html.parser").select_one("main").find("a", href=reverse("dashboard"))

    def test_a_member_opening_an_admin_page_gets_the_403_page_with_a_way_back(self, member_client, settings):
        settings.DEBUG = False

        response = member_client.get(reverse("user_list"))

        assert response.status_code == 403
        assert "403.html" in [t.name for t in response.templates]
        page = BeautifulSoup(response.content, "html.parser")
        assert page.select_one('meta[name="robots"]')["content"] == "noindex"
        assert page.select_one("main").find("a", href=reverse("dashboard"))
        assert {link.url for link in landing.SOCIAL_LINKS} <= {a["href"] for a in page.select("footer a")}

    def test_a_database_error_reading_the_user_renders_the_page_signed_out(self, member_client):
        with patch("django.contrib.auth.get_user", side_effect=OperationalError):
            response = member_client.get("/this-does-not-exist")

        assert response.status_code == 404
        assert BeautifulSoup(response.content, "html.parser").select_one("main").find("a", href=reverse("homepage"))

    def test_the_500_page_renders_when_static_files_cannot(self, settings, tmp_path):
        settings.STATIC_ROOT = tmp_path
        settings.STORAGES = {
            **settings.STORAGES,
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"},
        }

        response = Client(raise_request_exception=False).get(reverse("homepage"))

        assert response.status_code == 500
        assert "Something went wrong</h1>" in response.content.decode()

    def test_a_portuguese_reader_gets_the_404_page_in_portuguese(self, member_user, member_client):
        choose_language(member_user, "pt")

        with catalog({"Page not found": "Página não encontrada"}, code="pt"):
            response = member_client.get("/this-does-not-exist")

        page = BeautifulSoup(response.content, "html.parser")
        assert response.status_code == 404
        assert page.html["lang"] == "pt"
        assert page.select_one("main h1").get_text() == "Página não encontrada"

    def test_a_string_without_a_portuguese_entry_reads_in_english(self, member_user, member_client):
        choose_language(member_user, "pt")

        with catalog({"Page not found": "Página não encontrada"}, code="pt"):
            response = member_client.get("/this-does-not-exist")

        lede = BeautifulSoup(response.content, "html.parser").select_one("main .landing-lede").get_text()
        assert lede.startswith("Nothing lives at this address.")

    def test_a_missing_blog_post_gets_the_404_page_in_english(self, member_user, member_client):
        choose_language(member_user, "pt")

        with catalog({"Page not found": "Página não encontrada"}, code="pt"):
            response = member_client.get(reverse("blog:post", args=["no-such-post"]))

        page = BeautifulSoup(response.content, "html.parser")
        assert response.status_code == 404
        assert page.html["lang"] == "en"
        assert page.select_one("main h1").get_text() == "Page not found"

    def test_the_500_page_reads_in_its_readers_language(self, member_user):
        choose_language(member_user, "pt")
        client = Client(raise_request_exception=False)
        client.force_login(member_user)

        with (
            catalog({"Something went wrong": "Algo correu mal"}, code="pt"),
            patch.object(dashboard_views.DashboardView, "get_context_data", side_effect=RuntimeError),
        ):
            response = client.get(reverse("dashboard"))

        assert response.status_code == 500
        assert '<html lang="pt">' in response.content.decode()
        assert "<h1>Algo correu mal</h1>" in response.content.decode()


@pytest.mark.django_db
def test_a_portuguese_page_gives_the_nav_counts_a_script_can_read(member_user, member_client):
    choose_language(member_user, "pt")

    with patch("notifications.context_processors.query_unread_count", return_value=1234):
        page = member_client.get(reverse("dashboard")).content.decode()

    assert "unread_count: 1234," in page


@pytest.mark.django_db
class TestCsrfHeader:
    @pytest.mark.parametrize(
        "path",
        ["/", f"/compare/{COMPARISONS[0].slug}/", "/blog/", "/this-does-not-exist"],
        ids=["homepage", "comparison", "blog", "not-found"],
    )
    def test_a_signed_out_public_page_saves_no_session(self, settings, path):
        response = Client().get(path)

        assert response.status_code in (200, 404)
        assert not response.cookies
        assert "X-CSRFToken" not in response.content.decode()

    def test_a_signed_in_page_sends_htmx_its_csrf_token(self, member_client):
        content = member_client.get(reverse("dashboard")).content.decode()

        token = BeautifulSoup(content, "html.parser").body["hx-headers"]
        assert json.loads(token)["X-CSRFToken"]


@pytest.mark.django_db
class TestScheduleListViewTemplateContext:
    """The schedule list view exposes the same template payload for the gallery."""

    def test_includes_templates_when_present(self, member_client, admin_user):
        ScheduleTemplate.objects.create(
            name="Nightly scan",
            description="Runs nightly.",
            prompt="Scan.",
            frequency=Frequency.HOURLY,
            created_by=admin_user,
        )
        response = member_client.get(reverse("schedule_list"))
        assert response.status_code == 200
        [row] = response.context["schedule_templates"]
        assert row["name"] == "Nightly scan"
        assert row["frequency_summary"] == "Every hour"

    def test_empty_when_no_templates(self, member_client):
        response = member_client.get(reverse("schedule_list"))
        assert response.status_code == 200
        assert response.context["schedule_templates"] == []

    def test_orders_templates_by_usage_count_then_name(self, member_client, member_user, admin_user):
        popular = ScheduleTemplate.objects.create(
            name="Popular", prompt="p", frequency=Frequency.HOURLY, created_by=admin_user
        )
        ScheduleTemplate.objects.create(name="Zebra", prompt="p", frequency=Frequency.HOURLY, created_by=admin_user)
        ScheduleTemplate.objects.create(name="Alpha", prompt="p", frequency=Frequency.HOURLY, created_by=admin_user)
        ScheduledJob.objects.create(
            user=member_user,
            name="From popular",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency="hourly",
            source_template=popular,
        )
        response = member_client.get(reverse("schedule_list"))
        names = [row["name"] for row in response.context["schedule_templates"]]
        assert names == ["Popular", "Alpha", "Zebra"]

    def test_tied_usage_counts_break_alphabetically(self, member_client, member_user, admin_user):
        # Locks the secondary ``name`` sort: a refactor to ``order_by("-usage_count")``
        # alone would silently regress without this assertion.
        beta = ScheduleTemplate.objects.create(
            name="Beta", prompt="p", frequency=Frequency.HOURLY, created_by=admin_user
        )
        alpha = ScheduleTemplate.objects.create(
            name="Alpha", prompt="p", frequency=Frequency.HOURLY, created_by=admin_user
        )
        for tpl in (alpha, beta):
            ScheduledJob.objects.create(
                user=member_user,
                name=f"From {tpl.name}",
                prompt="p",
                repos=[{"repo_id": "x/y", "ref": ""}],
                frequency="hourly",
                source_template=tpl,
            )
        response = member_client.get(reverse("schedule_list"))
        names = [row["name"] for row in response.context["schedule_templates"]]
        assert names == ["Alpha", "Beta"]

    def test_picker_payload_is_single_query(self, member_client, admin_user, django_assert_num_queries):
        # PICKER_FIELDS must cover every field ``to_picker_dict()`` reads, or ``.only(...)``
        # triggers a deferred-field SELECT per row. Pins the contract called out at
        # ``schedules/models.py`` PICKER_FIELDS to catch silent regressions.
        for name in ("A", "B", "C"):
            ScheduleTemplate.objects.create(name=name, prompt="p", frequency=Frequency.HOURLY, created_by=admin_user)
        with django_assert_num_queries(1):
            payload = ScheduleTemplate.picker_payload()
        assert len(payload) == 3


@pytest.mark.django_db
class TestScheduleListViewGalleryWiring:
    """The schedule list page renders the gallery trigger and empty-state CTA."""

    @pytest.fixture
    def tpl(self, admin_user):
        return ScheduleTemplate.objects.create(
            name="Nightly scan",
            description="Runs nightly.",
            prompt="Scan.",
            frequency=Frequency.DAILY,
            time=time(2, 0),
            created_by=admin_user,
        )

    def test_header_button_and_gallery_present_when_templates_exist(self, member_client, tpl):
        response = member_client.get(reverse("schedule_list"))
        body = response.content.decode()
        assert "From template" in body
        assert "schedule-templates-data" in body

    def test_header_button_absent_when_no_templates(self, member_client):
        response = member_client.get(reverse("schedule_list"))
        body = response.content.decode()
        assert "From template" not in body
        assert "schedule-templates-data" not in body

    def test_empty_state_shows_template_cta_when_templates_exist(self, member_client, tpl):
        response = member_client.get(reverse("schedule_list"))
        body = response.content.decode()
        assert "No schedules yet" in body
        assert "Start from template" in body

    def test_empty_state_without_templates_keeps_only_create_button(self, member_client):
        response = member_client.get(reverse("schedule_list"))
        body = response.content.decode()
        assert "No schedules yet" in body
        assert "Start from template" not in body

    def test_gallery_apply_url_matches_prefill_contract(self, member_client, tpl):
        # Pins the gallery <-> prefill contract: the drawer's "Use this template"
        # anchor must navigate to the URL that ScheduleCreateView's ?template=<id>
        # prefill path accepts. Renamed params or routes would break both sides
        # silently without this assertion.
        response = member_client.get(reverse("schedule_list"))
        body = response.content.decode()
        assert f"{reverse('schedule_create')}?template=${{tpl.id}}" in body


def _schedule_rows(client, url=None):
    soup = BeautifulSoup(client.get(url or reverse("schedule_list")).content, "html.parser")
    return soup.select("#schedule-list .schedule-row")


def _schedule_row(client, schedule):
    return next(row for row in _schedule_rows(client) if row["id"] == f"schedule-{schedule.pk}")


@pytest.mark.django_db
class TestScheduleListView:
    def test_the_url_is_unchanged_and_served_by_dashboard(self):
        assert reverse("schedule_list") == "/dashboard/schedules/"
        assert resolve("/dashboard/schedules/").func.view_class is dashboard_views.ScheduleListView

    def test_the_list_shows_a_failing_schedule_with_its_reason(self, member_client, member_user):
        schedule = make_schedule(member_user, repos=[{"repo_id": "owner/repo", "ref": ""}])
        schedule.record_dispatch_failure(
            DispatchError.REPO_ACCESS_DENIED, at=datetime(2026, 10, 1, 8, 30, tzinfo=UTC), repo_ids=["owner/repo"]
        )
        schedule.save()

        page = html.unescape(member_client.get(reverse("schedule_list")).content.decode())

        assert "Can't run" in page
        assert "Couldn't confirm the owner's write access to owner/repo" in page

    def test_rows_follow_the_board_order(self, member_client, member_user):
        make_schedule(member_user, name="Paused one", is_enabled=False)
        make_schedule(member_user, name="Active one", next_run_at=timezone.now() + timedelta(hours=1))
        make_schedule(member_user, name="Failing one", failing_since=timezone.now())

        names = [row.select_one(".schedule-row__name").get_text(strip=True) for row in _schedule_rows(member_client)]

        assert names == ["Failing one", "Active one", "Paused one"]

    def test_count_line_hides_zero_buckets(self, member_client, member_user):
        make_schedule(member_user, next_run_at=timezone.now() + timedelta(hours=1))

        soup = BeautifulSoup(member_client.get(reverse("schedule_list")).content, "html.parser")
        summary = soup.select_one("#schedule-list .list-summary").get_text(" ", strip=True)

        assert "1 active" in summary
        assert "paused" not in summary
        assert "running" not in summary

    def test_a_row_opens_its_detail_page(self, member_client, member_user):
        active = make_schedule(member_user, name="active")
        fired = make_schedule(member_user, name="fired", frequency=Frequency.ONCE, is_enabled=False, run_count=1)

        for schedule in (active, fired):
            link = _schedule_row(member_client, schedule).select_one(".schedule-row__link")
            assert link["href"] == reverse("schedule_detail", args=[schedule.pk])

    def test_a_fired_one_off_menu_opens_it(self, member_client, member_user):
        fired = make_schedule(member_user, frequency=Frequency.ONCE, is_enabled=False, run_count=1)

        item = _schedule_row(member_client, fired).select_one(
            f'.card__menu-panel a[href="{reverse("schedule_detail", args=[fired.pk])}"]'
        )

        assert item.get_text(strip=True) == "Open"

    def test_a_running_row_disables_run_now(self, member_client, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.RUNNING)

        row = _schedule_row(member_client, schedule)
        button = row.select_one(f'form[action="{reverse("schedule_run_now", args=[schedule.pk])}"] button')

        assert button.has_attr("disabled")
        assert row.select_one(".schedule-row__next").get_text(strip=True) == "Running"

    def test_a_fired_one_off_offers_no_run_or_toggle(self, member_client, member_user):
        fired = make_schedule(member_user, frequency=Frequency.ONCE, is_enabled=False, run_count=1)

        row = _schedule_row(member_client, fired)

        assert row.select_one(f'form[action="{reverse("schedule_run_now", args=[fired.pk])}"]') is None
        assert row.select_one(f'[hx-post="{reverse("schedule_toggle", args=[fired.pk])}"]') is None

    def test_the_menu_links_the_schedules_runs_without_a_count(self, member_client, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.SUCCESSFUL)

        link = _schedule_row(member_client, schedule).select_one(
            f'.card__menu-panel a[href="{reverse("session_list")}?schedule={schedule.pk}"]'
        )

        assert link.get_text(strip=True) == "View runs"

    def test_a_running_fired_one_off_offers_no_run_or_toggle(self, member_client, member_user):
        fired = make_schedule(member_user, frequency=Frequency.ONCE, is_enabled=False, run_count=1)
        make_firing(fired, RunStatus.RUNNING)

        row = _schedule_row(member_client, fired)

        assert row.select_one(f'form[action="{reverse("schedule_run_now", args=[fired.pk])}"]') is None
        assert row.select_one(f'[hx-post="{reverse("schedule_toggle", args=[fired.pk])}"]') is None
        assert row.select_one(".schedule-row__link")["href"] == reverse("schedule_detail", args=[fired.pk])

    def test_a_paused_failing_row_keeps_its_reason(self, member_client, member_user):
        schedule = make_schedule(member_user, is_enabled=False)
        schedule.record_dispatch_failure(DispatchError.UNEXPECTED, at=timezone.now())
        schedule.save()

        row = _schedule_row(member_client, schedule)

        assert row.select_one(".schedule-row__next").get_text(strip=True) == "Paused"
        assert schedule.dispatch_error_message in row.select_one(".schedule-row__error").get_text()

    def test_the_toggle_reloads_the_panel(self, member_client, member_user):
        schedule = make_schedule(member_user)

        soup = BeautifulSoup(member_client.get(reverse("schedule_list") + "?page=1").content, "html.parser")
        panel = soup.select_one("section#schedule-list")
        toggle = panel.select_one(f'[hx-post="{reverse("schedule_toggle", args=[schedule.pk])}"]')

        assert panel["hx-trigger"] == "schedules-changed from:body"
        assert panel["hx-select"] == "#schedule-list"
        assert panel["hx-get"] == reverse("schedule_list") + "?page=1"
        assert toggle["hx-swap"] == "none"
        assert toggle["aria-pressed"] == "false"

    def test_the_countdown_is_a_time_element(self, member_client, member_user):
        next_run_at = timezone.now() + timedelta(minutes=42, seconds=30)
        schedule = make_schedule(member_user, next_run_at=next_run_at)

        countdown = _schedule_row(member_client, schedule).select_one("time[data-countdown]")

        assert countdown.get_text(strip=True) == "in 42 m"
        assert datetime.fromisoformat(countdown["datetime"]) == next_run_at

    def test_page_query_count_is_flat(self, member_client, member_user, admin_user):
        def schedule_with_runs(name):
            schedule = make_schedule(member_user, name=name)
            schedule.subscribers.add(admin_user)
            make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.FAILED, minutes_ago=60)
            make_firing(schedule, RunStatus.RUNNING)

        schedule_with_runs("first")
        member_client.get(reverse("schedule_list"))
        with CaptureQueriesContext(connection) as one:
            member_client.get(reverse("schedule_list"))

        for n in range(9):
            schedule_with_runs(f"more {n}")
        with CaptureQueriesContext(connection) as ten:
            response = member_client.get(reverse("schedule_list"))

        assert len(response.context["rows"]) == 10
        assert len(ten) == len(one)


@pytest.mark.django_db
class TestScheduleListStrip:
    def test_each_row_has_fourteen_slots(self, member_client, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.SUCCESSFUL)

        assert len(_schedule_row(member_client, schedule).select(".run-strip__bar")) == 14

    def test_a_one_run_bar_opens_its_session(self, member_client, member_user):
        schedule = make_schedule(member_user)
        _, [session] = make_firing(schedule, RunStatus.SUCCESSFUL)
        RunEnvelope.objects.create(
            run=session.runs.get(), status=EnvelopeStatus.FOUND_ISSUES, summary="Two new errors in the handler."
        )

        [link] = _schedule_row(member_client, schedule).select(".run-strip__link")
        card = link.select_one('[role="tooltip"]').get_text(" ", strip=True)

        assert link["href"] == reverse("session_detail", kwargs={"thread_id": session.thread_id})
        assert "Found issues" in card
        assert "daiv/test" in card
        assert "Two new errors in the handler." in card
        assert "Click to open this session" in card

    def test_a_multi_repository_bar_opens_its_batch(self, member_client, member_user):
        schedule = make_schedule(member_user)
        batch_id, _ = make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.FAILED, RunStatus.SUCCESSFUL)

        [link] = _schedule_row(member_client, schedule).select(".run-strip__link")
        card = link.select_one('[role="tooltip"]')

        assert link["href"] == reverse("session_list") + f"?batch={batch_id}&archived=all"
        assert "3 repositories" in card.get_text(" ", strip=True)
        assert [item.get_text(" ", strip=True) for item in card.select("li")] == ["Failed 1", "Done 2"]
        assert "Click to open these 3 sessions" in card.get_text(" ", strip=True)

    def test_bars_stay_out_of_the_tab_order(self, member_client, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=60)
        make_firing(schedule, RunStatus.FAILED)

        links = _schedule_row(member_client, schedule).select(".run-strip__link")

        assert len(links) == 2
        assert all(link["tabindex"] == "-1" and link["aria-hidden"] == "true" for link in links)

    def test_the_strip_names_its_runs(self, member_client, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.FAILED, minutes_ago=60)
        _, [session] = make_firing(schedule, RunStatus.SUCCESSFUL)
        RunEnvelope.objects.create(run=session.runs.get(), status=EnvelopeStatus.ALL_CLEAR)

        strip = _schedule_row(member_client, schedule).select_one(".run-strip")

        assert strip["role"] == "img"
        assert strip["aria-label"] == "Last 2 runs: 1 failed, 1 all clear"

    def test_the_legend_lists_done_only_when_shown(self, member_client, member_user):
        def legend():
            soup = BeautifulSoup(member_client.get(reverse("schedule_list")).content, "html.parser")
            return soup.select_one("#schedule-list .run-strip__legend").get_text(" ", strip=True)

        _, [session] = make_firing(make_schedule(member_user, name="classified"), RunStatus.SUCCESSFUL)
        RunEnvelope.objects.create(run=session.runs.get(), status=EnvelopeStatus.ALL_CLEAR)
        assert "Done" not in legend()

        make_firing(make_schedule(member_user, name="unclassified"), RunStatus.SUCCESSFUL)
        assert "Done" in legend()

    def test_the_legend_lists_stopped_only_when_shown(self, member_client, member_user):
        def legend():
            soup = BeautifulSoup(member_client.get(reverse("schedule_list")).content, "html.parser")
            return soup.select_one("#schedule-list .run-strip__legend").get_text(" ", strip=True)

        _, [session] = make_firing(make_schedule(member_user), RunStatus.FAILED)
        assert "Stopped" not in legend()

        session.runs.update(cancel_requested_at=timezone.now())
        assert "Stopped" in legend()

    def test_a_paused_row_dims_its_bars(self, member_client, member_user):
        paused = make_schedule(member_user, name="paused", is_enabled=False)
        active = make_schedule(member_user, name="active")

        assert "run-strip--paused" in _schedule_row(member_client, paused).select_one(".run-strip")["class"]
        assert "run-strip--paused" not in _schedule_row(member_client, active).select_one(".run-strip")["class"]


def _service_account_page(client, account):
    return client.get(reverse("service_account_detail", args=[account.pk]))


def _text_of(response) -> str:
    content = re.sub(r'<span x-text="saved">([^<]*)</span>', r"\1", response.content.decode())
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", content)).split())


@pytest.mark.django_db
class TestServiceAccountDetailView:
    def test_header_shows_the_name_field_status_and_actions(self, admin_client, service_account):
        response = _service_account_page(admin_client, service_account)

        html = response.content.decode()
        text = _text_of(response)
        assert response.status_code == 200
        assert '<label for="service-account-name" class="sr-only">Service account name</label>' in html
        assert re.search(r'id="service-account-name"[^>]*value="RT"', html)
        assert TextByTestId.of(html, "service-account-status") == ["Active"]
        assert "Service account · can't sign in · created" in text
        assert "Deactivate RT? DAIV rejects its API keys until you activate it again, so RT's calls fail." in text
        assert f'href="{reverse("user_delete", args=[service_account.pk])}"' in html
        assert response.context["breadcrumbs"] == [
            {"label": "Users", "url": reverse("user_list")},
            {"label": "RT", "url": None, "rename_event": "service-account-renamed"},
        ]
        assert response.context["nav_active_section"] == "users"

    def test_confirm_guards_deactivate_and_revoke_but_not_activate(self, admin_client, service_account):
        key, prefix, hashed = APIKey.objects.key_generator.generate()
        APIKey.objects.create(user=service_account, name="RT production", prefix=prefix, hashed_key=hashed)

        soup = BeautifulSoup(_service_account_page(admin_client, service_account).content, "html.parser")

        def button(text):
            return next(b for b in soup.select("button.schedule-head__run") if b.get_text(strip=True) == text)

        assert button("Deactivate")["@click"] == "$refs.deactivateDialog.showModal()"
        assert button("Activate")["@click"] == "setActive(true)"
        danger = soup.select_one(
            "[x-data^=serviceAccountPage] dialog[x-ref=deactivateDialog] .confirm-dialog__button--danger"
        )
        assert danger["@click"] == "$el.closest('dialog').close(); setActive(false)"
        revoke = soup.select_one("[data-testid=api-key-row] dialog.confirm-dialog")
        assert revoke.h2.get_text() == "Revoke key 'RT production'?"
        assert revoke.form["action"] == reverse(
            "service_account_api_key_revoke", args=[service_account.pk, APIKey.objects.get().pk]
        )

    def test_delete_asks_on_the_page_and_posts_to_the_delete_page(self, admin_client, service_account):
        soup = BeautifulSoup(_service_account_page(admin_client, service_account).content, "html.parser")

        delete = soup.select_one("dialog#delete-user")
        assert delete.form["action"] == reverse("user_delete", args=[service_account.pk])
        assert delete.h2.get_text() == "Delete RT?"

    def test_every_name_copy_follows_a_rename(self, admin_client, service_account):
        response = _service_account_page(admin_client, service_account)

        soup = BeautifulSoup(response.content, "html.parser")
        crumb = soup.select_one("[data-testid='app-breadcrumb'] span[x-data]")
        assert (crumb.get_text(), crumb["@service-account-renamed.window"]) == (
            "RT",
            "$el.textContent = $event.detail.name",
        )
        assert len(soup.select("[x-data^=serviceAccountPage] span[x-text='saved']")) == 18
        assert soup.select_one("[x-data^=serviceAccountPage] #id_key_name")[":placeholder"] == "keyPlaceholder"

    def test_shows_no_role_or_email_field(self, admin_client, service_account):
        html = _service_account_page(admin_client, service_account).content.decode()

        assert 'name="role"' not in html
        assert 'name="email"' not in html

    def test_page_init_carries_the_save_endpoint_and_saved_state(self, admin_client, service_account):
        response = _service_account_page(admin_client, service_account)

        init = response.context["page_init"]
        assert init["url"] == reverse("api:service_account_update", args=[service_account.pk])
        assert (init["name"], init["active"]) == ("RT", True)
        assert "labels" not in init

    def test_inactive_header_badge(self, admin_client, service_account):
        service_account.is_active = False
        service_account.save(update_fields=["is_active"])

        html = _service_account_page(admin_client, service_account).content.decode()

        assert TextByTestId.of(html, "service-account-status") == ["Inactive"]

    @pytest.mark.parametrize(
        ("is_active", "failing", "badge", "banner"),
        [(True, False, "Active", False), (True, True, "Can't run", True), (False, True, "Inactive", False)],
    )
    def test_the_header_badge_and_banner_follow_the_default_models_streak(
        self, admin_client, service_account, is_active, failing, badge, banner
    ):
        User.objects.filter(pk=service_account.pk).update(
            is_active=is_active,
            default_agent_model="off:model-x",
            default_model_failing_since=timezone.make_aware(datetime(2026, 12, 12, 9, 14)) if failing else None,
        )

        response = _service_account_page(admin_client, service_account)

        html = response.content.decode()
        soup = BeautifulSoup(html, "html.parser")
        notice = soup.select_one('[data-testid="cant-run-banner"]')
        section = soup.select_one('[data-testid="service-account-model"]')
        assert TextByTestId.of(html, "service-account-status") == [badge]
        assert notice["x-show"] == "cantRun && active"
        assert ("x-cloak" not in notice.attrs) is banner
        assert response.context["page_init"]["cantRun"] is failing
        assert (
            "cantRun && active ? savedModel : ''"
            in section.select_one("input[type=hidden][x-effect*=stale]")["x-effect"]
        )
        assert section.select_one('.field-error[x-show="!modelError && cantRun && active"]') is not None

    @pytest.mark.parametrize("expires_in", [timedelta(days=3), timedelta(days=-3)], ids=["expiring", "expired"])
    def test_an_alerting_key_marks_only_its_row(self, admin_client, service_account, expires_in):
        from notifications.tasks import notify_expiring_keys_cron_task

        _, prefix, hashed = APIKey.objects.key_generator.generate()
        APIKey.objects.create(
            user=service_account,
            name="RT production",
            prefix=prefix,
            hashed_key=hashed,
            expires_at=timezone.now() + expires_in,
        )
        notify_expiring_keys_cron_task.func()

        response = _service_account_page(admin_client, service_account)

        html = response.content.decode()
        assert TextByTestId.of(html, "service-account-status") == ["Active"]
        assert BeautifulSoup(html, "html.parser").select_one('[data-testid="cant-run-banner"]').has_attr("x-cloak")
        assert response.context["page_init"]["cantRun"] is False
        service_account.refresh_from_db()
        assert service_account.default_model_failing_since is None

    def test_the_cant_run_banner_and_stale_error_name_the_model(self, admin_client, service_account):
        User.objects.filter(pk=service_account.pk).update(
            default_agent_model="off:model-x",
            default_model_failing_since=timezone.make_aware(datetime(2026, 12, 12, 9, 14)),
        )

        text = _text_of(_service_account_page(admin_client, service_account))

        assert "RT can't start new sessions. DAIV has refused its new jobs since Dec 12, 09:14." in text
        assert (
            "Its default model, off:model-x, is no longer available, and those jobs named no model of their own. "
            "Follow-ups on RT's existing sessions still run."
        ) in text
        assert (
            "off:model-x is no longer available. DAIV refuses every new job from RT that names no model until you "
            "pick another or go back to the default."
        ) in text

    def test_the_model_section_seeds_the_picker_with_the_saved_defaults(self, admin_client, service_account):
        sonnet = "openrouter:anthropic/claude-sonnet-5.5"
        User.objects.filter(pk=service_account.pk).update(
            default_agent_model=sonnet, default_agent_thinking_level="high"
        )

        response = _service_account_page(admin_client, service_account)

        soup = BeautifulSoup(response.content, "html.parser")
        section = soup.select_one('[data-testid="service-account-model"]')
        picker = section.select_one("[x-data^=agentPicker]")
        seeded = json.loads(picker["data-picker"])
        init = response.context["page_init"]
        assert section["@agent-picker-closed"] == "saveModel($event.detail)"
        assert section.select_one("fieldset")[":disabled"] == "saving === 'model'"
        assert (seeded["model"], seeded["thinkingLevel"], seeded["required"]) == (sonnet, "high", False)
        assert (seeded["default"]["name"], seeded["default"]["label"]) == (
            "Repository or site",
            "Repository or site default",
        )
        assert f"closedEvent: '{escapejs('agent-picker-closed')}'" in picker["x-data"]
        assert "x-cloak" not in section.select_one('[data-testid="model-use-default"]').attrs
        assert init["modelUrl"] == reverse("api:service_account_model_update", args=[service_account.pk])
        assert (init["model"], init["thinkingLevel"], init["cantRun"]) == (sonnet, "high", False)
        assert (
            "New sessions RT starts run on this model and thinking level, ahead of each repository's .daiv.yml, "
            "unless the job names its own. Follow-up jobs keep their session's model. With nothing set here, "
            ".daiv.yml decides, then the site default."
        ) in _text_of(response)

    def test_with_nothing_set_use_the_default_is_hidden(self, admin_client, service_account):
        soup = BeautifulSoup(_service_account_page(admin_client, service_account).content, "html.parser")

        assert "x-cloak" in soup.select_one('[data-testid="model-use-default"]').attrs

    def test_empty_sections(self, admin_client, service_account):
        text = _text_of(_service_account_page(admin_client, service_account))

        assert "The integration authenticates as RT with one of these keys." in text
        assert "No API keys. RT can't call DAIV until it has one." in text
        assert (
            "Personal servers that load only in RT's runs. Global servers load too; no person's personal servers do."
            in text
        )
        assert "No personal MCP servers. Optional. RT's runs get the global servers." in text

    def test_key_form_offers_the_expiry_choices(self, admin_client, service_account):
        response = _service_account_page(admin_client, service_account)

        html = response.content.decode()
        options = re.findall(r'<option value="([^"]*)"(?: selected)?>([^<]+)</option>', html)
        assert options == [("", "Never expires"), ("30", "In 30 days"), ("90", "In 90 days"), ("365", "In 1 year")]
        assert '<option value="" selected>Never expires</option>' in html
        assert 'placeholder="Key name (e.g. RT production)"' in html
        assert "RT's calls fail once the key expires. Create the next key before then." in _text_of(response)

    def test_key_rows_follow_the_clock(self, admin_client, service_account):
        now = timezone.now()
        key, prefix, hashed = APIKey.objects.key_generator.generate()
        APIKey.objects.create(
            user=service_account, name="RT production", prefix=prefix, hashed_key=hashed, expires_at=now + timedelta(30)
        )
        key, prefix, hashed = APIKey.objects.key_generator.generate()
        APIKey.objects.create(user=service_account, name="RT forever", prefix=prefix, hashed_key=hashed)

        def rows(days_later):
            clock = SimpleNamespace(now=lambda: now + timedelta(days_later))
            with patch("dashboard.service_accounts.timezone", clock):
                page = _service_account_page(admin_client, service_account).content.decode()
            return {row.split(" Prefix")[0]: row for row in TextByTestId.of(page, "api-key-row")}, page

        today, _ = rows(0)
        assert f"Expires {(now + timedelta(30)).strftime('%b %-d, %Y')}" in today["RT production"]
        assert "Never expires" in today["RT forever"]

        soon, page = rows(20)
        assert "Expires in 10 days" in soon["RT production"]
        assert '<span class="text-status-found">Expires in 10 days</span>' in page

        later, page = rows(31)
        assert "RT production Expired" in later
        assert "Revoke" in later["RT production Expired"]
        assert "Never expires" in later["RT forever"]
        assert page.count(" opacity-50") == 1

    def test_lists_its_mcp_servers_and_adds_one_for_it(self, admin_client, service_account):
        from mcp_connectors.models import MCPServer

        server = MCPServer.objects.create(
            name="rt-tickets",
            scope=MCPServer.Visibility.USER,
            user=service_account,
            transport=MCPServer.Transport.HTTP,
            url="https://rt.example.com/mcp",
        )

        response = _service_account_page(admin_client, service_account)

        html = response.content.decode()
        [row] = TextByTestId.of(html, "mcp-server-row")
        assert row.endswith("rt-tickets rt.example.com/mcp · HTTP · Not synced Active Edit")
        assert f'href="{reverse("mcp_connectors:detail", args=[server.pk])}"' in html
        assert f'href="{reverse("mcp_connectors:create")}?owner={service_account.pk}"' in html

    def test_member_gets_403(self, member_client, service_account):
        assert _service_account_page(member_client, service_account).status_code == 403

    def test_a_person_is_404(self, admin_client, member_user):
        assert _service_account_page(admin_client, member_user).status_code == 404


def _catalog_row(slug, *, synced_at=None, provider="gitlab"):
    return RepositoryCatalog.objects.create(
        provider=provider,
        slug=slug,
        name=slug.split("/")[-1],
        default_branch="main",
        html_url=f"https://example/{slug}",
        synced_at=synced_at or timezone.now(),
    )


@pytest.mark.django_db
class TestServiceAccountRepositoriesSection:
    @pytest.fixture(autouse=True)
    def _real_access(self):
        with patch("codebase.authorization._enqueue_sync"):
            yield

    def test_rows_hold_its_list_in_order_with_what_daiv_can_reach(self, admin_client, service_account):
        _catalog_row("acme/web-shop")
        _catalog_row("acme/infra", synced_at=timezone.now() - timedelta(hours=25))
        for provider, slug in (("gitlab", "acme/web-shop"), ("gitlab", "acme/infra"), ("github", "acme/elsewhere")):
            ServiceAccountRepository.objects.create(service_account=service_account, provider=provider, repo_id=slug)

        init = _service_account_page(admin_client, service_account).context["page_init"]

        assert init["repositories"] == [
            {"repo_id": "acme/web-shop", "reachable": True, "subscribers": []},
            {"repo_id": "acme/infra", "reachable": False, "subscribers": []},
        ]
        assert init["repositoryAddUrl"] == reverse("api:service_account_repository_add", args=[service_account.pk])
        assert init["repositoryRemoveUrl"] == reverse(
            "api:service_account_repository_remove", args=[service_account.pk]
        )

    def test_the_section_comes_first_with_its_note_dialog_and_picker(self, admin_client, service_account):
        response = _service_account_page(admin_client, service_account)

        content = response.content.decode()
        text = _text_of(response)
        assert content.index('id="repositories"') < content.index('id="api-keys"')
        assert (
            "Repositories RT reaches only the repositories listed here, and only while DAIV can reach them. "
            "Anything else answers as not found."
        ) in text
        assert "DAIV can't reach this repository now. RT's jobs on it answer not found." in text
        assert "Remove from RT's list? RT's jobs on it answer not found until you add it again. Cancel Remove" in text
        assert '<span x-text="removing"></span>' in content
        assert f'hx-get="{reverse("codebase:picker-repositories")}"' in content
        assert ':hx-vals="JSON.stringify({ exclude: listedSlugs })"' in content

    def test_each_row_holds_its_subscribers_chips_and_the_page_their_endpoints(
        self, admin_client, service_account, member_user
    ):
        _catalog_row("acme/web-shop")
        row = ServiceAccountRepository.objects.create(
            service_account=service_account, provider="gitlab", repo_id="acme/web-shop"
        )
        row.subscribers.add(member_user)

        init = _service_account_page(admin_client, service_account).context["page_init"]

        [repository] = init["repositories"]
        [chip] = repository["subscribers"]
        assert (chip["id"], chip["name"], chip["tag"], chip["warn"]) == (
            member_user.pk,
            "member",
            "can't read now",
            True,
        )
        assert init["subscriberAddUrl"] == reverse("api:service_account_subscriber_add", args=[service_account.pk])
        assert init["subscriberRemoveUrl"] == reverse(
            "api:service_account_subscriber_remove", args=[service_account.pk]
        )

    def test_the_section_says_who_hears_and_holds_one_subscriber_picker(self, admin_client, service_account):
        response = _service_account_page(admin_client, service_account)

        soup = BeautifulSoup(response.content, "html.parser")
        text = _text_of(response)
        assert (
            "Anything else answers as not found. Each one's subscribers hear about RT's runs there; with no subscriber "
            "who can read it, every admin does."
        ) in text
        [picker] = soup.select("[data-testid=subscriber-picker]")
        search = picker.select_one("input[type=search]")
        assert search["hx-get"] == reverse("service_account_subscriber_picker", args=[service_account.pk])
        assert search[":hx-vals"] == "JSON.stringify({ repo_id: subscriberRepo, exclude: subscriberExclude })"
        assert search["hx-trigger"] == "input[this.value.trim().length >= 1] delay:200ms, search"
        assert picker.select_one("#subscriber-picker-list")["data-error-message"] == "Could not load users."
        assert " ".join(picker.select_one(".sa-pop__foot").get_text().split()) == (
            "Only people who can read the repository can subscribe. Service accounts never appear here."
        )
        assert soup.select_one("#remove-repository-dialog-body [data-testid=removal-note]")["x-text"] == "removalNote"

    def test_a_rows_subscribers_have_one_add_button_and_notes_for_when_admins_hear(self, admin_client, service_account):
        content = _service_account_page(admin_client, service_account).content.decode()

        row = content[content.index('data-testid="repository-row"') : content.index('data-testid="repositories-empty"')]
        assert row.count(":data-add-subscriber=") == 1
        assert 'x-show="!repo.subscribers.length"' in row
        assert "Add subscriber" in row
        assert "No subscribers, so every admin hears about" in row
        assert "No subscriber can read this repository now, so every admin hears about" in row

    def test_an_empty_list_shows_the_pages_only_accent_button(self, admin_client, service_account):
        response = _service_account_page(admin_client, service_account)

        soup = BeautifulSoup(response.content, "html.parser")
        page = soup.select_one("[x-data^=serviceAccountPage]")
        empty = page.select_one("[data-testid=repositories-empty]")
        assert "x-cloak" not in empty.attrs
        assert " ".join(empty.get_text(" ").split()) == (
            "No repositories yet. Until you add one, every job RT submits answers as not found. Add repository"
        )
        [accent] = page.select(".btn-accent")
        assert accent.get_text(strip=True) == "Add repository"
        assert "x-cloak" in page.select_one("[data-testid=add-repository]").attrs

    def test_a_listed_repository_hides_the_empty_state_until_alpine_runs(self, admin_client, service_account):
        _catalog_row("acme/web-shop")
        ServiceAccountRepository.objects.create(
            service_account=service_account, provider="gitlab", repo_id="acme/web-shop"
        )

        soup = BeautifulSoup(_service_account_page(admin_client, service_account).content, "html.parser")

        assert "x-cloak" in soup.select_one("[data-testid=repositories-empty]").attrs
        assert "x-cloak" not in soup.select_one("[data-testid=add-repository]").attrs
