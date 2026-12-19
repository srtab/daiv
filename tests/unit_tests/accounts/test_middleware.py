import logging
import uuid

from django.conf.locale.en import formats as en_formats
from django.conf.locale.pt import formats as pt_formats
from django.contrib.auth.models import AnonymousUser
from django.db import DatabaseError
from django.http import HttpResponse
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import translation
from django.utils.formats import get_format, number_format
from django.utils.functional import SimpleLazyObject

import pytest
from asgiref.sync import async_to_sync

from accounts.middleware import RENEWED_ON, LanguageMiddleware
from accounts.models import APIKey, User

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


def _reader(request):
    """The language a view sees for ``request`` behind ``LanguageMiddleware``, and the response."""
    seen = []

    def view(request):
        seen.append(translation.get_language())
        return HttpResponse()

    response = LanguageMiddleware(view)(request)
    return seen[0], response


def _request(path="/dashboard/", user=None):
    request = RequestFactory().get(path)
    request.user = user if user is not None else AnonymousUser()
    return request


def _choose_portuguese(user):
    user.language = "pt"
    user.save(update_fields=["language"])


@pytest.fixture
def portuguese_default(monkeypatch):
    monkeypatch.setenv("DAIV_LANGUAGE", "pt")


@pytest.fixture(autouse=True)
def _reset_active_language():
    yield
    translation.deactivate()


class TestLanguageMiddleware:
    def test_a_signed_in_person_reads_their_account_language(self):
        language, response = _reader(_request(user=User(language="pt")))

        assert language == "pt"
        assert response["Content-Language"] == "pt"

    def test_a_person_without_an_account_language_reads_the_instance_default(self, portuguese_default):
        assert _reader(_request(user=User(language="")))[0] == "pt"

    def test_a_signed_out_visitor_reads_the_instance_default(self, portuguese_default):
        assert _reader(_request("/accounts/login/"))[0] == "pt"

    def test_a_sessionless_api_call_is_answered_in_english(self, portuguese_default):
        language, response = _reader(_request("/api/jobs/"))

        assert language == "en"
        assert response["Content-Language"] == "en"

    def test_a_session_users_api_call_is_answered_in_their_language(self):
        assert _reader(_request("/api/chat/spend", user=User(language="pt")))[0] == "pt"

    def test_an_unreadable_user_reads_the_instance_default_and_logs_a_warning(self, portuguese_default, caplog):
        def unreadable():
            raise DatabaseError("database down")

        assert _reader(_request(user=SimpleLazyObject(unreadable)))[0] == "pt"

        assert [record.levelno for record in caplog.records] == [logging.WARNING]
        assert "Could not read the signed-in user" in caplog.text

    def test_a_views_page_language_overrides_the_readers(self):
        def view(request):
            return HttpResponse()

        view.page_language = "en"
        middleware = LanguageMiddleware(view)
        request = _request(user=User(language="pt"))
        middleware.process_request(request)

        middleware.process_view(request, view, (), {})

        assert translation.get_language() == "en"

    def test_the_default_language_is_active_again_after_the_response(self):
        _reader(_request(user=User(language="pt")))

        assert translation.get_language() == "en"

    async def test_an_async_view_sees_the_readers_language(self):
        seen = []

        async def view(request):
            seen.append(translation.get_language())
            return HttpResponse()

        await LanguageMiddleware(view)(_request(user=User(language="pt")))

        assert seen == ["pt"]

    @pytest.mark.parametrize(("language", "formats"), [("pt", pt_formats), ("en", en_formats)])
    def test_a_page_formats_dates_and_numbers_by_its_readers_conventions(self, language, formats):
        seen = []

        def view(request):
            seen.append((get_format("DATETIME_FORMAT"), number_format(1234)))
            return HttpResponse()

        LanguageMiddleware(view)(_request(user=User(language=language)))

        assert seen == [(formats.DATETIME_FORMAT, f"1{formats.THOUSAND_SEPARATOR}234")]


class TestPageLanguageTag:
    def test_an_upgraded_instance_renders_every_page_in_english(self, member_client):
        response = member_client.get(reverse("dashboard"))

        assert response["Content-Language"] == "en"
        assert '<html lang="en"' in response.content.decode()

    def test_a_page_is_tagged_with_its_readers_language(self, member_client, member_user):
        _choose_portuguese(member_user)

        response = member_client.get(reverse("dashboard"))

        assert response["Content-Language"] == "pt"
        assert '<html lang="pt"' in response.content.decode()

    def test_the_sign_in_page_follows_the_instance_default(self, portuguese_default):
        response = Client().get(reverse("account_login"))

        assert response["Content-Language"] == "pt"
        assert '<html lang="pt"' in response.content.decode()

    def test_llms_txt_is_answered_in_english(self, portuguese_default):
        assert Client().get(reverse("llms_txt"))["Content-Language"] == "en"

    def test_an_api_key_call_is_answered_in_english_whatever_its_owners_language(self, member_user):
        _choose_portuguese(member_user)
        _, raw_key = async_to_sync(APIKey.objects.create_key)(user=member_user, name="ci", expires_at=None)

        response = Client().get(f"/api/jobs/{uuid.uuid4()}", HTTP_AUTHORIZATION=f"Bearer {raw_key}")

        assert response.status_code == 404
        assert response["Content-Language"] == "en"
