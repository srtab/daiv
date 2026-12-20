from django.urls import reverse

import pytest

from daiv import __version__


def test_health_check_returns_200(client):
    """Test that the health check endpoint returns 200 OK with correct content."""
    response = client.get(reverse("health_check"))

    assert response.status_code == 200
    assert response.content.decode("utf-8") == "OK"
    assert response["Content-Type"] == "text/plain"


def test_version_without_build_stamp(client, monkeypatch):
    monkeypatch.setattr("core.views.GIT_SHA", "")
    monkeypatch.setattr("core.views.BUILD_DATE", "")

    response = client.get(reverse("version"))

    assert response.status_code == 200
    assert response.json() == {"version": __version__, "sha": None, "build_date": None}


def test_version_reports_stamped_build(client, monkeypatch):
    monkeypatch.setattr("core.views.GIT_SHA", "5e4f0d09441f31cf8fc6e59b3cc316ecad1205b5")
    monkeypatch.setattr("core.views.BUILD_DATE", "2026-08-12T10:00:00.000Z")

    data = client.get(reverse("version")).json()

    assert data["version"] == __version__
    assert data["sha"] == "5e4f0d09441f31cf8fc6e59b3cc316ecad1205b5"
    assert data["build_date"] == "2026-08-12T10:00:00.000Z"


def _catalog(client, lang, version="dev"):
    return client.get(reverse("javascript-catalog", kwargs={"lang": lang, "version": version}))


@pytest.mark.parametrize(("lang", "decimal"), [("pt", ","), ("en", ".")])
def test_the_catalog_is_the_language_the_url_names(client, lang, decimal):
    response = _catalog(client, lang)

    assert response.status_code == 200
    assert response["Content-Language"] == lang
    assert f'"DECIMAL_SEPARATOR": "{decimal}"' in response.content.decode()


def test_a_language_daiv_does_not_ship_has_no_catalog(client):
    assert _catalog(client, "fr").status_code == 404


@pytest.mark.parametrize(
    ("sha", "version", "cache_control"),
    [
        ("5e4f0d0", "5e4f0d0", "public, max-age=31536000, immutable"),
        ("5e4f0d0", "1a2b3c4", "no-cache"),
        ("", "dev", "no-cache"),
    ],
)
def test_only_the_running_builds_catalog_is_cached_for_good(client, monkeypatch, sha, version, cache_control):
    monkeypatch.setattr("core.views.GIT_SHA_SHORT", sha)

    assert _catalog(client, "pt", version)["Cache-Control"] == cache_control
