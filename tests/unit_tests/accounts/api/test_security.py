import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.utils import timezone

import pytest
from ninja.testing import TestAsyncClient

from accounts.api.security import AuthBearer
from accounts.models import APIKey, User
from daiv.api import api


@pytest.fixture
def auth():
    return AuthBearer()


@pytest.fixture
async def user():
    return await User.objects.acreate_user(
        username="testuser",
        email="test@example.com",
        password="testpass123",  # noqa: S106
    )


@pytest.fixture
async def api_key() -> tuple[APIKey, str]:
    user = await User.objects.acreate_user(
        username="testuser",
        email="test@example.com",
        password="testpass123",  # noqa: S106
    )
    return await APIKey.objects.create_key(user=user, name="Test Key")


@pytest.mark.django_db(transaction=True)
async def test_authenticate_valid_key(auth: AuthBearer, api_key: tuple[APIKey, str]):
    """Test authentication with a valid API key."""
    authenticated_user = await auth.authenticate(None, api_key[1])
    assert authenticated_user == api_key[0].user


@pytest.mark.django_db(transaction=True)
async def test_authenticate_nonexistent_key(auth: AuthBearer):
    """Test authentication with a non-existent API key."""
    authenticated_user = await auth.authenticate(None, "nonexistent_key")
    assert authenticated_user is None


@pytest.mark.django_db(transaction=True)
async def test_authenticate_revoked_key(auth: AuthBearer, api_key: tuple[APIKey, str]):
    """Test authentication with a revoked API key."""
    api_key[0].revoked = True
    await api_key[0].asave()
    authenticated_user = await auth.authenticate(None, api_key[1])
    assert authenticated_user is None


@pytest.mark.django_db(transaction=True)
async def test_authenticate_expired_key(auth: AuthBearer, api_key: tuple[APIKey, str]):
    """Test authentication with an expired API key."""
    api_key[0].expires_at = timezone.now() - timedelta(days=1)
    await api_key[0].asave()
    authenticated_user = await auth.authenticate(None, api_key[1])
    assert authenticated_user is None


@pytest.mark.django_db(transaction=True)
async def test_authenticate_future_expiry_key(auth: AuthBearer, api_key: tuple[APIKey, str]):
    """Test authentication with a key that expires in the future."""
    api_key[0].expires_at = timezone.now() + timedelta(days=1)
    await api_key[0].asave()
    authenticated_user = await auth.authenticate(None, api_key[1])
    assert authenticated_user == api_key[0].user


@pytest.mark.django_db(transaction=True)
async def test_authenticate_inactive_user_rejected(auth: AuthBearer, api_key: tuple[APIKey, str]):
    api_key[0].user.is_active = False
    await api_key[0].user.asave(update_fields=["is_active"])

    assert await auth.authenticate(None, api_key[1]) is None


@pytest.fixture
def api_client():
    return TestAsyncClient(api)


@pytest.fixture
def _no_throttle_history():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
async def rt_key(service_account) -> str:
    _, raw = await APIKey.objects.create_key(user=service_account, name="RT key")
    return raw


def _bearer(raw_key: str) -> dict:
    return {"Authorization": f"Bearer {raw_key}"}


def _keys_checked_at(moment):
    return patch("accounts.managers.timezone", **{"now.return_value": moment})


@pytest.mark.django_db(transaction=True)
async def test_service_account_key_authenticates_on_the_jobs_api(api_client, rt_key):
    response = await api_client.get(f"/jobs/{uuid.uuid4()}", headers=_bearer(rt_key))

    assert response.status_code == 404
    assert response.json() == {"detail": "Job not found"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("_no_throttle_history")
@pytest.mark.parametrize(
    ("path", "params", "active_answer"),
    [
        pytest.param(f"/jobs/{uuid.uuid4()}", {}, (404, {"detail": "Job not found"}), id="jobs"),
        pytest.param("/chat/spend", {"thread_id": str(uuid.uuid4())}, (404, {"detail": "Thread not found"}), id="chat"),
        pytest.param(f"/sessions/{uuid.uuid4()}/up-next", {}, (404, {"detail": "Session not found"}), id="sessions"),
        pytest.param(
            "/spend/records",
            {"from": "2026-11-01", "to": "2026-11-02"},
            (200, {"items": [], "next_cursor": None}),
            id="spend",
        ),
    ],
)
async def test_inactive_service_account_key_is_refused_until_reactivated(
    api_client, service_account, rt_key, path, params, active_answer
):
    service_account.is_active = False
    await service_account.asave(update_fields=["is_active"])
    refused = await api_client.get(path, query_params=params, headers=_bearer(rt_key))

    service_account.is_active = True
    await service_account.asave(update_fields=["is_active"])
    answered = await api_client.get(path, query_params=params, headers=_bearer(rt_key))

    assert refused.status_code == 401
    assert (answered.status_code, answered.json()) == active_answer


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("expires_in", "checked_after", "status"),
    [
        pytest.param(timedelta(days=30), timedelta(days=20), 404, id="30-day-key-on-day-20-authenticates"),
        pytest.param(timedelta(days=30), timedelta(days=31), 401, id="30-day-key-on-day-31-is-refused"),
        pytest.param(None, timedelta(days=31), 404, id="never-expiring-key-on-day-31-authenticates"),
    ],
)
async def test_service_account_key_authenticates_until_it_expires(
    api_client, service_account, expires_in, checked_after, status
):
    created = timezone.now()
    _, raw = await APIKey.objects.create_key(
        user=service_account, name="RT key", expires_at=created + expires_in if expires_in else None
    )

    with _keys_checked_at(created + checked_after):
        response = await api_client.get(f"/jobs/{uuid.uuid4()}", headers=_bearer(raw))

    assert response.status_code == status
