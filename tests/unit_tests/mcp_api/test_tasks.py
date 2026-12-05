from datetime import timedelta

from django.utils import timezone

import pytest
from mcp_api.tasks import prune_unused_oauth_clients_cron_task
from oauth2_provider.models import AccessToken, Application


def _client(name: str, *, age: timedelta, user=None) -> Application:
    app = Application.objects.create(
        name=name,
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris="http://localhost/callback",
        user=user,
    )
    Application.objects.filter(pk=app.pk).update(created=timezone.now() - age)
    return app


@pytest.mark.django_db
def test_prunes_only_old_registered_clients_that_never_got_a_token(member_user):
    _client("abandoned", age=timedelta(days=2))
    in_progress = _client("in progress", age=timedelta(hours=1))
    used = _client("used", age=timedelta(days=30))
    AccessToken.objects.create(
        user=member_user,
        application=used,
        token="t",  # noqa: S106
        expires=timezone.now() + timedelta(hours=1),
        scope="mcp",
    )
    owned = _client("owned", age=timedelta(days=30), user=member_user)

    prune_unused_oauth_clients_cron_task.call()

    assert set(Application.objects.values_list("pk", flat=True)) == {in_progress.pk, used.pk, owned.pk}
