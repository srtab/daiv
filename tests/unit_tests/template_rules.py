"""Rules over DAIV's templates for mistakes that have reached ``main``: the template compiles and the page returns 200.

Built like ``source_rules.py``: each rule carries what it flags and what it allows, and ``test_template_rules.py``
proves the rule before it judges the repository.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from django.template.base import Lexer, TokenType

from bs4 import BeautifulSoup

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from bs4 import Tag

UNLOCALIZING = {"unlocalize", "stringformat", "escapejs", "urlencode"}
UNLOCALIZED_NAME = re.compile(r"\b(\w+)=[\w.]+(?:\|\w+(?::[^\s|]+)?)*\|(?:unlocalize|stringformat)\b")
TRIGGER = re.compile(
    r"\s*(?:every\s+\S+|[\w:.-]+)(?:\[.*\])?"
    r"(?:\s+(?:once|changed|consume|(?:delay|throttle|queue|threshold|from|target|root):\S+))*\s*"
)


@dataclass(frozen=True)
class TemplateRule:
    """``find`` yields the offending text of one template's source; ``remedy`` tells the author what to write."""

    name: str
    remedy: str
    find: Callable[[str], Iterator[str]]
    flags: tuple[str, ...]
    allows: tuple[str, ...]
    suffixes: tuple[str, ...] = (".html",)
    #: ``path: text`` of each use a reviewer accepted, with the reason beside it.
    reviewed: dict[str, str] = field(default_factory=dict)


def markup(source: str) -> BeautifulSoup:
    """The template's own markup: each output becomes ``x`` and each tag nothing, so attributes stay whole."""
    parts = {TokenType.TEXT: lambda token: token.contents, TokenType.VAR: lambda token: "x"}
    text = "".join(parts.get(token.token_type, lambda token: "")(token) for token in Lexer(source).tokenize())
    return BeautifulSoup(text, "html.parser")


def attributes(tag: Tag) -> str:
    return " ".join(f'{name}="{tag[name]}"' for name in ("name", "id", "x-model", "x-ref") if tag.has_attr(name))


def localized_ids(source: str) -> Iterator[str]:
    bound = set(UNLOCALIZED_NAME.findall(source))
    for token in Lexer(source).tokenize():
        if token.token_type is not TokenType.VAR:
            continue
        value, *filters = (part.strip() for part in token.contents.split("|"))
        names_a_number = re.fullmatch(r"(?:[\w.]+\.)?(?:\w+_)?iid|(?:[\w.]+\.)?(?:pk|id)", value)
        if names_a_number and value not in bound and not {part.split(":")[0] for part in filters} & UNLOCALIZING:
            yield token.contents


def unparsed_triggers(source: str) -> Iterator[str]:
    for tag in markup(source).find_all(attrs={"hx-trigger": True}):
        trigger = str(tag["hx-trigger"])
        if not all(TRIGGER.fullmatch(clause) for clause in re.split(r",(?![^\[]*\])", trigger)):
            yield trigger


def searches_with_history(source: str) -> Iterator[str]:
    for tag in markup(source).find_all("input", type="search"):
        if tag.get("autocomplete") != "off":
            yield f"<input type=search {attributes(tag)}>"


def escaped_plain_text(source: str) -> Iterator[str]:
    depth = 0
    for token in Lexer(source).tokenize():
        if token.token_type is TokenType.BLOCK and token.contents == "autoescape off":
            depth += 1
        elif token.token_type is TokenType.BLOCK and token.contents == "endautoescape":
            depth -= 1
        elif token.token_type is TokenType.VAR and not depth:
            yield token.contents


RULES = (
    TemplateRule(
        name="ids-are-not-localized",
        remedy="Add `|unlocalize` (`{% load l10n %}`): from 1000 on, the id gets a separator, as in `1,000`.",
        find=localized_ids,
        flags=("{{ schedule.pk }}", "!{{ mr.iid }}", "{{ merge_request_iid|default:'' }}", "{{ pk }}"),
        allows=(
            "{{ schedule.pk|unlocalize }}",
            "{% with pk=schedule.pk|unlocalize %}{{ pk }}{% endwith %}",
            "{% blocktranslate with iid=mr.iid|unlocalize %}!{{ iid }}{% endblocktranslate %}",
            "{% with pk=run.pk|default:0|add:1|unlocalize %}{{ pk }}{% endwith %}",
            "{{ row.pk|stringformat:'s' }} {{ session.thread_id }}",
        ),
        reviewed={
            "configuration/templates/configuration/provider_row.html: row.id": "the formset's hidden id field",
            "configuration/templates/configuration/web_fetch_auth_header_row.html: row.id": "the hidden id field",
        },
    ),
    TemplateRule(
        name="htmx-reads-every-trigger",
        remedy="Write `event[filter] modifier:value`: htmx ignores a filter that follows a modifier.",
        find=unparsed_triggers,
        flags=(
            '<input hx-trigger="input changed delay:200ms [this.value.length >= 2]">',
            '<input hx-trigger="load, input changed[this.value]">',
        ),
        allows=(
            '<input hx-trigger="input[this.value.length >= 2] changed delay:200ms, search">',
            '<input hx-trigger="input[a(b, c)] once, every 2s, x-y from:body">',
        ),
    ),
    TemplateRule(
        name="searches-keep-no-history",
        remedy='Add `autocomplete="off"`: the browser otherwise draws its own history over the results.',
        find=searches_with_history,
        flags=('<input type="search" name="q">',),
        allows=('<input type="search" name="q" autocomplete="off">', '<input type="text" name="q">'),
    ),
    TemplateRule(
        name="plain-text-is-not-escaped",
        remedy="Wrap the body in `{% autoescape off %}`: outside HTML, `&#x27;` reaches the reader as it is.",
        find=escaped_plain_text,
        flags=("Hi {{ name }}", "{% autoescape off %}{{ a }}{% endautoescape %}{{ b }}"),
        allows=("{% autoescape off %}Hi {{ name }}{% endautoescape %}",),
        suffixes=(".txt", ".md"),
    ),
)
