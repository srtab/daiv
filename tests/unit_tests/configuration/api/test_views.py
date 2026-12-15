import json
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

import pytest

from accounts.models import User

SONNET = "openrouter:anthropic/claude-sonnet-5.5"


def _patch(client, account, **payload):
    url = reverse("api:service_account_model_update", args=[account.pk])
    return client.patch(url, data=json.dumps(payload), content_type="application/json")


def _defaults(account):
    account.refresh_from_db()
    return account.default_agent_model, account.default_agent_thinking_level


@pytest.mark.django_db
@pytest.mark.usefixtures("model_providers")
class TestServiceAccountModelUpdate:
    def test_sets_then_clears_the_model_and_level(self, admin_client, service_account):
        saved = _patch(admin_client, service_account, agent_model=SONNET, agent_thinking_level="high")

        assert saved.status_code == 200
        assert saved.json() == {"agent_model": SONNET, "agent_thinking_level": "high", "cant_run": False}
        assert _defaults(service_account) == (SONNET, "high")

        cleared = _patch(admin_client, service_account, agent_model="", agent_thinking_level="")

        assert cleared.json() == {"agent_model": "", "agent_thinking_level": "", "cant_run": False}
        assert _defaults(service_account) == ("", "")

    def test_a_level_alone_is_saved(self, admin_client, service_account):
        response = _patch(admin_client, service_account, agent_model="", agent_thinking_level="high")

        assert response.status_code == 200
        assert _defaults(service_account) == ("", "high")

    @pytest.mark.parametrize("model", ["off:model-x", "nokey:model-x", "nopesuch:model-x", "openrouter:"])
    def test_a_model_daiv_cant_use_is_refused_and_the_saved_defaults_stay(self, admin_client, service_account, model):
        User.objects.filter(pk=service_account.pk).update(
            default_agent_model=SONNET, default_agent_thinking_level="low"
        )

        response = _patch(admin_client, service_account, agent_model=model, agent_thinking_level="high")

        assert response.status_code == 422
        assert response.json() == {"detail": f"DAIV can't use {model} now. Pick another model."}
        assert _defaults(service_account) == (SONNET, "low")

    def test_an_unknown_level_is_refused(self, admin_client, service_account):
        response = _patch(admin_client, service_account, agent_thinking_level="extreme")

        assert response.status_code == 422
        assert _defaults(service_account) == ("", "")

    def test_a_save_ends_the_streak_and_pokes_the_admins(self, admin_client, admin_user, service_account):
        User.objects.filter(pk=service_account.pk).update(
            default_agent_model="off:model-x", default_model_failing_since=timezone.now()
        )

        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _patch(admin_client, service_account, agent_model="")

        assert response.json() == {"agent_model": "", "agent_thinking_level": "", "cant_run": False}
        service_account.refresh_from_db()
        assert service_account.default_model_failing_since is None
        assert {c.args[0] for c in publish.call_args_list} == {admin_user.pk}

    def test_member_gets_403(self, member_client, service_account):
        response = _patch(member_client, service_account, agent_model=SONNET, agent_thinking_level="high")

        assert (response.status_code, response.json()) == (403, {"detail": "Admin required"})
        assert _defaults(service_account) == ("", "")

    def test_a_person_is_404(self, admin_client, member_user):
        assert _patch(admin_client, member_user, agent_model=SONNET).status_code == 404

    def test_signed_out_gets_401(self, client, service_account):
        assert _patch(client, service_account, agent_model=SONNET).status_code == 401
