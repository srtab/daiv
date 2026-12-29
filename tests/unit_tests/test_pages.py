"""Repository-wide guard: every page opens for every kind of visitor, and its HTML holds together.

A page is found in the URLconf, so a new one is covered from its first commit (see ``page_crawl.py``).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from django.apps import apps
from django.conf import settings
from django.core.cache import cache
from django.forms import ModelForm
from django.test import Client
from django.urls import reverse

import pytest

from accounts.models import User as AccountUser
from codebase.base import GitPlatform
from core.models import EncryptedFieldDescriptor, EncryptedJSONFieldDescriptor
from core.sandbox.capabilities import CAPABILITIES_CACHE_KEY, UNREACHABLE
from daiv.api import api
from tests.unit_tests.page_crawl import FIRST_PK, NOT_PAGES, PageReader, pages, routes, visit
from tests.unit_tests.test_contracts import classes

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.db.models import Model

pytestmark = pytest.mark.django_db

#: Forms that only check a POST. No page renders them.
NOT_IN_A_CONTEXT = {"APIKeyCreateForm", "ServiceAccountModelForm"}

#: Fields a page shows only for some objects. The others hold no value in them, so there is nothing to reset.
LEFT_OUT_WHEN_BLANK = {
    "ProviderForm": {  # read for OpenAI-typed providers only
        "max_concurrent_calls",
        "max_output_tokens",
        "response_timeout_seconds",
        "send_reasoning_effort",
        "use_responses_api",
    }
}

#: What anyone may read. Everything else sends a visitor to sign in, or refuses.
PUBLIC = {
    "",
    "compare/<slug:slug>/",
    "privacy/",
    "blog/",
    "blog/feed/",
    "blog/<slug:slug>/",
    "accounts/login/",
    "accounts/login/code/",
    "accounts/3rdparty/login/cancelled/",
    ".well-known/oauth-authorization-server",
    "-/alive/",
    "-/version/",
    "llms.txt",
    "sitemap.xml",
}

#: Signing in keeps its state there.
STARTS_A_SESSION = {"accounts/login/", "accounts/login/code/"}

#: Registering an OAuth client comes before there is anyone to authenticate.
PUBLIC_API = {("POST", "/api/oauth/register")}


def test_every_route_with_an_object_has_one_to_open(page_objects):
    unopened = {route for route, _ in routes() if "<" in route} - page_objects.samples().keys() - NOT_PAGES.keys()

    assert not unopened, f"Give each of these an object in PageObjects.samples: {sorted(unopened)}"


def test_no_exempted_route_is_gone(page_objects):
    known = {route for route, _ in routes()}

    assert not (NOT_PAGES.keys() | page_objects.samples().keys() | PUBLIC) - known


def api_operations() -> Iterator[tuple[str, str]]:
    """Each method and path of the API, with every parameter filled in."""
    for path, methods in api.get_openapi_schema()["paths"].items():
        yield from ((method.upper(), re.sub(r"{\w+}", str(FIRST_PK), path)) for method in methods)


@pytest.mark.parametrize("platform", [GitPlatform.GITLAB, GitPlatform.GITHUB], indirect=True)
def test_the_api_answers_nobody_it_does_not_know(platform):
    answered = {
        (method, path)
        for method, path in api_operations()
        if Client(raise_request_exception=False).generic(method, path).status_code not in {401, 403}
    }

    assert not answered - PUBLIC_API, "These ran for a caller who proved nothing"
    assert not PUBLIC_API - answered


def test_every_page_opens_and_holds_together(page_visitors, page_objects):
    """One crawl for each thing a page must hold, as opening them all is the slow part.

    A field that a model form saves and its page leaves out reads as blank or unticked, so saving the page resets it.
    """
    problems, opened, started = [], set(), set()
    reset, reached = {}, set()
    for page in pages(page_objects):
        for visitor, client in page_visitors.items():
            response, fragment = visit(client, page.url)
            found = [*_problems(response), *_problems(fragment)]
            problems += [f"{page.url} as {visitor}: {problem}" for problem in found]
            if visitor != "anonymous" and _asks_to_sign_in(response):
                problems.append(f"{page.url} as {visitor}: asks to sign in again")
            if visitor == "anonymous" and response.status_code == 200:
                opened.add(page.route)
            if visitor == "anonymous" and settings.SESSION_COOKIE_NAME in response.cookies:
                started.add(page.route)
                client.cookies.clear()
            for form, left_out in [*_model_forms(response), *_model_forms(fragment)]:
                reached.add(form)
                if left_out:
                    reset[page.url, form] = left_out

    assert not problems, "\n".join(problems)
    assert not opened - PUBLIC, "These open without signing in; if they should, add them to PUBLIC"
    assert not PUBLIC - opened, "These no longer open without signing in"
    assert not (started & opened) - STARTS_A_SESSION, "Each visit to one of these stores a session"
    assert not reset, "Saving one of these pages resets the fields it leaves out"
    unreached = {form.__name__ for form in classes() if issubclass(form, ModelForm)} - reached
    assert unreached == NOT_IN_A_CONTEXT, "Give the crawl a page that shows the form"


def test_every_page_opens_after_the_encryption_key_is_lost(page_visitors, page_objects):
    """A new ``DAIV_ENCRYPTION_KEY`` must leave the pages that take the secrets again open."""
    page_objects.samples()
    for model, columns in _encrypted_columns().items():
        assert model._base_manager.update(**dict.fromkeys(columns, "encrypted with a lost key")), f"Make a {model}"
    cache.clear()
    cache.set(CAPABILITIES_CACHE_KEY, UNREACHABLE)
    page_visitors["admin"].force_login(AccountUser.objects.get(username="admin"))

    responses = [
        (page.url, answer) for page in pages(page_objects) for answer in visit(page_visitors["admin"], page.url)
    ]

    assert not [f"{url} {_problems(response)}" for url, response in responses if response.status_code >= 500]
    assert not [url for url, response in responses if _asks_to_sign_in(response)]


def _encrypted_columns() -> dict[type[Model], list[str]]:
    kinds = (EncryptedFieldDescriptor, EncryptedJSONFieldDescriptor)
    columns = {
        model: [value.db_column for value in vars(model).values() if isinstance(value, kinds)]
        for model in apps.get_models()
    }
    return {model: names for model, names in columns.items() if names}


def _left_out(form: ModelForm, sent: set[str]) -> set[str]:
    may_be_blank = LEFT_OUT_WHEN_BLANK.get(type(form).__name__, ())
    return {
        name
        for name in form._meta.fields or ()
        if name in form.fields
        and not form.fields[name].disabled
        and form.add_prefix(name) not in sent
        and (form[name].initial or name not in may_be_blank)
    }


def _model_forms(response) -> Iterator[tuple[str, set[str]]]:
    """Each model form of the page, by name, with the fields it saves that the page leaves out."""
    if response.status_code != 200 or response.streaming or response.context is None:
        return
    sent = set(re.findall(r'\bname="([^"]+)"', response.content.decode()))
    layers = [layer for rendered in response.context for layer in getattr(rendered, "dicts", [rendered])]
    for form in {value for layer in layers for value in layer.values() if issubclass(type(value), ModelForm)}:
        yield type(form).__name__, _left_out(form, sent)


def _asks_to_sign_in(response) -> bool:
    return response.headers.get("Location", "").startswith(f"{reverse('account_login')}?")


def _problems(response) -> list[str]:
    if response.status_code >= 500:
        error = response.exc_info[1] if getattr(response, "exc_info", None) else ""
        return [f"answered {response.status_code}: {error!r}"]
    if response.streaming or not response.get("Content-Type", "").startswith("text/html"):
        return []
    return list(PageReader(response).problems())


@pytest.mark.parametrize(
    ("html", "problem"),
    [
        ('<html><label for="id_a"></label></html>', "names an id"),
        ('<html><a href="#main">Skip</a></html>', "leads nowhere"),
        ('<html><div aria-controls="x"></div></html>', "names an id"),
        ('<p id="a"></p><p id="a"></p>', "used 2 times"),
        ("<p>/schedules/12,345/</p>", "is printed as '12,345'"),
        ('<html><div x-data="missing({a: 1})"></div></html>', "registered by no script"),
        ('<html><label for="a"></label><input id="a"><a href="#a">A</a><div x-data="{open: 1}"></div></html>', ""),
        ("""<html><div x-data="here"></div><script>Alpine.data("here", () => ({}))</script></html>""", ""),
    ],
)
def test_the_reader_sees_each_problem(html, problem):
    from django.http import HttpResponse

    found = list(PageReader(HttpResponse(html)).problems())

    assert (len(found) == 1 and problem in found[0]) if problem else not found
