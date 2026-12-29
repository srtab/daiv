from __future__ import annotations

from django.template import Context, Template
from django.test import RequestFactory

import pytest


@pytest.mark.parametrize(
    ("key", "query"), [("repo", "?repo=g%2Fr&amp;q=x"), ("status", "?mr=9&amp;q=x&amp;status=g%2Fr")]
)
def test_a_pick_empties_the_filters_that_depend_on_it(key, query):
    template = Template(
        "{% load query_tags %}{% querystring request.GET key|query_param:value clears|emptied_with:key page=None %}"
    )
    request = RequestFactory().get(
        "/", {"repo": "old", "mr": "9", "q": "x", "page": "2"} if key == "repo" else {"mr": "9", "q": "x"}
    )

    html = template.render(Context({"request": request, "key": key, "value": "g/r", "clears": {"repo": ["mr"]}}))

    assert html == query


@pytest.mark.parametrize(("value", "label"), [("a", "Alpha"), ("gone", "gone")])
def test_a_choice_without_a_label_shows_its_value(value, label):
    template = Template("{% load query_tags %}{{ options|option_label:value }}")

    assert template.render(Context({"options": [("a", "Alpha")], "value": value})) == label
