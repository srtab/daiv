from django.core.cache import cache

import pytest
from oauth2_provider.models import Application


@pytest.fixture(autouse=True)
def _clear_jobs_throttle_cache():
    """MCP submit_job shares the JobsRateThrottle per-user cache bucket with the REST/chat
    endpoints; clear it per test so ordering can't produce spurious 429-style rejections."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def oauth_app(db):
    return Application.objects.create(
        name="test-app",
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris="http://localhost/callback",
    )
