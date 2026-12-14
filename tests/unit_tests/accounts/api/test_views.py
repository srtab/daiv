import json
from unittest.mock import patch

from django.urls import reverse

import pytest
from bs4 import BeautifulSoup

from accounts.models import Kind, Role, User


def _patch(client, account, **payload):
    url = reverse("api:service_account_update", args=[account.pk])
    return client.patch(url, data=json.dumps(payload), content_type="application/json")


@pytest.fixture
def jira(db):
    return User.objects.create(username="service_jira", name="Jira sync", kind=Kind.SERVICE)


@pytest.mark.django_db
class TestServiceAccountUpdate:
    def test_renames_with_the_name_stripped(self, admin_client, service_account):
        response = _patch(admin_client, service_account, name=" RT 2 ")

        assert response.status_code == 200
        assert response.json() == {"name": "RT 2", "is_active": True}
        service_account.refresh_from_db()
        assert service_account.name == "RT 2"

    @pytest.mark.parametrize("name", ["", "   "])
    def test_an_empty_name_keeps_the_saved_one(self, admin_client, service_account, name):
        response = _patch(admin_client, service_account, name=name)

        assert response.status_code == 422
        assert response.json() == {"detail": "Enter a name."}
        service_account.refresh_from_db()
        assert service_account.name == "RT"

    @pytest.mark.parametrize("name", ["RT", "rt"])
    def test_another_service_accounts_name_keeps_the_saved_one(self, admin_client, service_account, jira, name):
        response = _patch(admin_client, jira, name=name)

        assert response.status_code == 422
        assert response.json() == {"detail": "Another service account is named RT."}
        jira.refresh_from_db()
        assert jira.name == "Jira sync"

    def test_its_own_name_in_another_case_is_a_rename(self, admin_client, service_account):
        response = _patch(admin_client, service_account, name="rt")

        assert response.status_code == 200
        assert response.json()["name"] == "rt"

    def test_a_lost_race_is_answered_as_a_duplicate(self, admin_client, service_account, jira):
        with patch("accounts.forms.ServiceAccountNameForm.clean_name", lambda form: form.cleaned_data["name"]):
            response = _patch(admin_client, jira, name="rt")

        assert response.status_code == 422
        assert response.json() == {"detail": "Another service account is named RT."}
        jira.refresh_from_db()
        assert jira.name == "Jira sync"

    def test_deactivates_and_activates(self, admin_client, service_account):
        assert _patch(admin_client, service_account, is_active=False).json() == {"name": "RT", "is_active": False}
        service_account.refresh_from_db()
        assert not service_account.is_active

        assert _patch(admin_client, service_account, is_active=True).json() == {"name": "RT", "is_active": True}
        service_account.refresh_from_db()
        assert service_account.is_active

    def test_a_role_or_email_is_ignored(self, admin_client, service_account):
        response = _patch(admin_client, service_account, role=Role.ADMIN, email="rt@example.com", is_superuser=True)

        assert response.status_code == 200
        service_account.refresh_from_db()
        assert (service_account.role, service_account.email, service_account.is_superuser) == (Role.MEMBER, None, False)

    def test_member_gets_403(self, member_client, service_account):
        response = _patch(member_client, service_account, name="Mine", is_active=False)

        assert response.status_code == 403
        service_account.refresh_from_db()
        assert (service_account.name, service_account.is_active) == ("RT", True)

    def test_a_person_is_404(self, admin_client, member_user):
        response = _patch(admin_client, member_user, name="Renamed", is_active=False)

        assert response.status_code == 404
        member_user.refresh_from_db()
        assert (member_user.name, member_user.is_active) == ("", True)

    def test_signed_out_gets_401(self, client, service_account):
        assert _patch(client, service_account, is_active=False).status_code == 401


@pytest.mark.django_db
def test_saving_needs_the_csrf_token_the_page_hands_out(admin_user, service_account):
    from django.test import Client

    browser = Client(enforce_csrf_checks=True)
    browser.force_login(admin_user)
    page = browser.get(reverse("service_account_detail", args=[service_account.pk]))
    url = reverse("api:service_account_update", args=[service_account.pk])

    refused = browser.patch(url, data={"is_active": False}, content_type="application/json")
    page_init = BeautifulSoup(page.content, "html.parser").find(id="service-account-page-init")
    token = json.loads(page_init.string)["csrfToken"]
    accepted = browser.patch(url, data={"is_active": False}, content_type="application/json", HTTP_X_CSRFTOKEN=token)

    assert (refused.status_code, accepted.status_code) == (403, 200)
