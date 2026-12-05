import json

from django.core.cache import cache

import pytest


@pytest.fixture
def api_client():
    from django.test import Client

    return Client()


@pytest.fixture(autouse=True)
def _clear_throttle_cache():
    """Clear the cache before each test to avoid rate limiting across tests."""
    cache.clear()


@pytest.mark.django_db
def test_register_client_success(api_client):
    response = api_client.post(
        "/api/oauth/register",
        data=json.dumps({"client_name": "Test MCP Client", "redirect_uris": ["http://localhost:8080/callback"]}),
        content_type="application/json",
    )

    assert response.status_code == 201
    data = response.json()
    assert "client_id" in data
    assert data["client_name"] == "Test MCP Client"
    assert data["redirect_uris"] == ["http://localhost:8080/callback"]
    assert data["grant_types"] == ["authorization_code", "refresh_token"]
    assert data["response_types"] == ["code"]
    assert data["token_endpoint_auth_method"] == "none"  # noqa: S105
    assert "client_secret" not in data


@pytest.mark.django_db
def test_register_client_confidential(api_client):
    response = api_client.post(
        "/api/oauth/register",
        data=json.dumps({
            "client_name": "Confidential Client",
            "redirect_uris": ["http://localhost:8080/callback"],
            "token_endpoint_auth_method": "client_secret_post",
        }),
        content_type="application/json",
    )

    assert response.status_code == 201
    data = response.json()
    assert data["client_secret"] is not None
    assert len(data["client_secret"]) > 0


@pytest.mark.django_db
def test_register_client_default_client_name(api_client):
    response = api_client.post(
        "/api/oauth/register",
        data=json.dumps({"redirect_uris": ["http://localhost/callback"]}),
        content_type="application/json",
    )

    assert response.status_code == 201
    data = response.json()
    assert data["client_name"] == "MCP Client"


def test_register_client_invalid_json(api_client):
    response = api_client.post("/api/oauth/register", data="not json", content_type="application/json")

    assert response.status_code == 400


def test_register_client_missing_redirect_uris(api_client):
    response = api_client.post(
        "/api/oauth/register", data=json.dumps({"client_name": "Test"}), content_type="application/json"
    )

    assert response.status_code == 422


def test_register_client_empty_redirect_uris(api_client):
    response = api_client.post(
        "/api/oauth/register",
        data=json.dumps({"client_name": "Test", "redirect_uris": []}),
        content_type="application/json",
    )

    assert response.status_code == 422


def test_register_client_invalid_auth_method(api_client):
    response = api_client.post(
        "/api/oauth/register",
        data=json.dumps({
            "client_name": "Test",
            "redirect_uris": ["http://localhost/callback"],
            "token_endpoint_auth_method": "client_secret_basic",
        }),
        content_type="application/json",
    )

    assert response.status_code == 422


def test_register_client_rejects_too_many_redirect_uris(api_client):
    response = api_client.post(
        "/api/oauth/register",
        data=json.dumps({"redirect_uris": [f"http://localhost/callback/{i}" for i in range(11)]}),
        content_type="application/json",
    )

    assert response.status_code == 422


def test_register_client_rejects_an_overlong_redirect_uri(api_client):
    response = api_client.post(
        "/api/oauth/register",
        data=json.dumps({"redirect_uris": ["http://localhost/" + "a" * 2048]}),
        content_type="application/json",
    )

    assert response.status_code == 422


def test_register_client_rejects_whitespace_inside_a_redirect_uri(api_client):
    response = api_client.post(
        "/api/oauth/register",
        data=json.dumps({"redirect_uris": ["http://localhost/a http://localhost/b"]}),
        content_type="application/json",
    )

    assert response.status_code == 422


@pytest.mark.django_db
def test_register_client_accepts_the_largest_allowed_redirect_uris(api_client):
    uris = [f"http://localhost/{i}/" + "a" * (2048 - len(f"http://localhost/{i}/")) for i in range(10)]

    response = api_client.post(
        "/api/oauth/register", data=json.dumps({"redirect_uris": uris}), content_type="application/json"
    )

    assert response.status_code == 201


@pytest.mark.django_db
def test_register_client_throttle_ignores_spoofed_forwarded_for_entries(api_client):
    def register(spoofed: str):
        return api_client.post(
            "/api/oauth/register",
            data=json.dumps({"redirect_uris": ["http://localhost/callback"]}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR=f"{spoofed}, 203.0.113.9",
        )

    for i in range(5):
        assert register(f"10.0.0.{i}").status_code == 201

    assert register("10.0.0.99").status_code == 429
