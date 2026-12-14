from django.test import Client
from django.urls import reverse

import pytest

from accounts.middleware import RENEWED_ON

pytestmark = pytest.mark.django_db


def test_a_signed_in_visit_renews_the_session_once_a_day(settings, member_client):
    first = member_client.get(reverse("dashboard"))
    second = member_client.get(reverse("dashboard"))

    assert settings.SESSION_COOKIE_NAME in first.cookies
    assert settings.SESSION_COOKIE_NAME not in second.cookies


def test_the_first_visit_of_a_new_day_renews_it(settings, member_client):
    member_client.get(reverse("dashboard"))
    session = member_client.session
    session[RENEWED_ON] = "2000-01-01"
    session.save()

    assert settings.SESSION_COOKIE_NAME in member_client.get(reverse("dashboard")).cookies


def test_a_signed_out_session_is_not_renewed(settings):
    client = Client()
    client.get(reverse("account_login"))

    assert settings.SESSION_COOKIE_NAME not in client.get(reverse("homepage")).cookies
