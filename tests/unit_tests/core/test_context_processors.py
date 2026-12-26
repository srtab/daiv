from datetime import UTC, datetime

from django.contrib.auth.models import AnonymousUser
from django.utils import timezone

import pytest

from core.context_processors import _compute_build_info, build_info, provider_health
from core.models import Provider, ProviderFailureKind
from daiv import __version__

FULL_SHA = "5e4f0d09441f31cf8fc6e59b3cc316ecad1205b5"


def test_build_info_exposes_version_under_context_key():
    assert build_info(None)["build_info"]["version"] == __version__


def test_build_info_exposes_the_user_docs_url():
    assert build_info(None)["build_info"]["docs_url"] == "https://docs.daivagent.com/latest/"


def test_compute_without_stamp(monkeypatch):
    monkeypatch.setattr("core.context_processors.GIT_SHA", "")
    monkeypatch.setattr("core.context_processors.GIT_SHA_SHORT", "")
    monkeypatch.setattr("core.context_processors.BUILD_DATE", "")

    info = _compute_build_info()

    assert info["sha"] is None
    assert info["sha_short"] is None
    assert info["build_date"] is None
    assert info["commit_url"] is None


def test_compute_with_stamp(monkeypatch):
    monkeypatch.setattr("core.context_processors.GIT_SHA", FULL_SHA)
    monkeypatch.setattr("core.context_processors.GIT_SHA_SHORT", FULL_SHA[:7])
    monkeypatch.setattr("core.context_processors.BUILD_DATE", "2026-08-12T10:00:00.000Z")
    monkeypatch.setattr("core.context_processors.REPO_URL", "https://github.com/acme/daiv-fork")

    info = _compute_build_info()

    assert info["sha"] == FULL_SHA
    assert info["sha_short"] == "5e4f0d0"
    assert info["build_date"] == datetime(2026, 8, 12, 10, 0, tzinfo=UTC)
    assert info["commit_url"] == f"https://github.com/acme/daiv-fork/commit/{FULL_SHA}"
    assert info["feature_request_url"].startswith("https://github.com/acme/daiv-fork/issues/new?")


def test_compute_with_malformed_build_date(monkeypatch):
    monkeypatch.setattr("core.context_processors.GIT_SHA", FULL_SHA)
    monkeypatch.setattr("core.context_processors.GIT_SHA_SHORT", FULL_SHA[:7])
    monkeypatch.setattr("core.context_processors.BUILD_DATE", "not-a-date")

    info = _compute_build_info()

    assert info["build_date"] is None
    assert info["sha_short"] == "5e4f0d0"


def _mark_provider(slug: str, kind: str, when=None):
    when = when or timezone.now()
    Provider.objects.filter(slug=slug).update(
        failure_kind=kind, failure_model="gpt-x", last_failed_at=when, failing_since=when, is_enabled=True
    )
    Provider.invalidate_cache()


@pytest.mark.django_db
def test_provider_health_is_empty_for_a_non_admin(rf, member_user):
    request = rf.get("/")
    request.user = member_user

    assert provider_health(request) == {}


@pytest.mark.django_db
def test_provider_health_is_empty_for_an_anonymous_user(rf):
    request = rf.get("/")
    request.user = AnonymousUser()

    assert provider_health(request) == {}


@pytest.mark.django_db
def test_provider_health_lists_the_marked_provider_for_an_admin(rf, admin_user):
    _mark_provider("openrouter", ProviderFailureKind.OUT_OF_CREDITS)
    request = rf.get("/")
    request.user = admin_user

    assert [row.slug for row in provider_health(request)["provider_failures"]] == ["openrouter"]
