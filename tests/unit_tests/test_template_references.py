"""Repository-wide guard: a template compiles, and the files, templates and components it names exist.

Django finds each of these out only when the branch that holds it renders, and Alpine only in the browser.
"""

from __future__ import annotations

import re
from functools import cache
from typing import TYPE_CHECKING

from django.contrib.staticfiles import finders
from django.template import TemplateDoesNotExist, engines
from django.template.base import Lexer, TokenType

import pytest

from tests.unit_tests.template_rules import markup
from tests.unit_tests.test_template_comments import DAIV_DIR, iter_template_files

if TYPE_CHECKING:
    from pathlib import Path

QUOTED = r"""["']([^"'{}]+)["']"""
STATIC = re.compile(rf"static\s+{QUOTED}")
INCLUDED = re.compile(rf"(?:include|extends)\s+{QUOTED}")
#: ``Alpine.data("name", ({ a, b = 1 }) =>``, or a function of that name put on ``window``.
COMPONENT = re.compile(r"""Alpine\.data\(\s*["'](\w+)["']|\bfunction (\w+)\(|\bconst (\w+) = (?:async )?\(""")
CALL = re.compile(r"\s*([A-Za-z_]\w*)\s*(\((.*)\))?\s*\Z", re.DOTALL)
OPENING, CLOSING = "([{", ")]}"
BUILT_BY_TAILWIND = "css/styles.css"


def html_templates() -> list[Path]:
    return [path for path in iter_template_files() if path.suffix == ".html"]


def tags(path: Path) -> list[str]:
    tokens = Lexer(path.read_text(encoding="utf-8")).tokenize()
    return [token.contents for token in tokens if token.token_type is TokenType.BLOCK]


def test_every_template_compiles():
    broken = []
    for path in iter_template_files():
        try:
            engines["django"].from_string(path.read_text(encoding="utf-8"))
        except Exception as error:
            broken.append(f"{path.relative_to(DAIV_DIR)}: {error}")

    assert not broken, "\n".join(broken)


def static_file(name: str) -> bool:
    return name == BUILT_BY_TAILWIND or finders.find(name) is not None


def template(name: str) -> bool:
    try:
        engines["django"].engine.find_template(name)
    except TemplateDoesNotExist:
        return False
    return True


@pytest.mark.parametrize(("pattern", "exists"), [(STATIC, static_file), (INCLUDED, template)])
def test_every_file_a_template_names_exists(pattern, exists):
    missing = [
        f"{path.relative_to(DAIV_DIR)}: {name}"
        for path in iter_template_files()
        for tag in tags(path)
        for name in pattern.findall(tag)
        if not exists(name)
    ]

    assert not missing, "\n".join(missing)


def test_a_page_takes_scripts_that_go_together_from_their_partial():
    """A page that lists them by hand lacks the next one added, which only a form it loads later may need."""
    scripts = {path: {name for tag in tags(path) for name in STATIC.findall(tag)} for path in html_templates()}
    # A partial also takes scripts of other apps, which pages use on their own.
    together = {
        name: path
        for path, names in scripts.items()
        if path.stem.endswith("_scripts")
        for name in names
        if name.startswith(f"{path.parent.name}/")
    }

    by_hand = [
        f"{path.relative_to(DAIV_DIR)}: include {together[name].name} for {name}"
        for path, names in scripts.items()
        for name in names & together.keys()
        if path != together[name]
    ]

    assert together
    assert not by_hand, "\n".join(by_hand)


def top_level_parts(text: str) -> list[str]:
    """``text`` split at the commas outside any bracket or string."""
    parts, depth, quote, start = [], 0, "", 0
    for index, char in enumerate(text):
        if quote:
            quote = "" if char == quote and text[index - 1] != "\\" else quote
        elif char in "\"'`":
            quote = char
        elif char in OPENING:
            depth += 1
        elif char in CLOSING:
            depth -= 1
        elif char == "," and not depth:
            parts.append(text[start:index])
            start = index + 1
    return [part.strip() for part in [*parts, text[start:]] if part.strip()]


def bracketed(text: str, start: int) -> str:
    """What the bracket that opens at or after ``start`` holds."""
    opening = next(index for index in range(start, len(text)) if text[index] in OPENING)
    depth = 0
    for index in range(opening, len(text)):
        depth += (text[index] in OPENING) - (text[index] in CLOSING)
        if not depth:
            return text[opening + 1 : index]
    return ""


def option_names(argument: str) -> set[str] | None:
    """The keys of an object literal or pattern; ``None`` for any other argument, or one that takes the rest."""
    if not argument.startswith("{"):
        return None
    parts = top_level_parts(bracketed(argument, 0))
    if any(part.startswith("...") for part in parts):
        return None
    return {re.match(r"""["']?(\w+)""", part)[1] for part in parts if re.match(r"""["']?\w""", part)}


@cache
def components() -> dict[str, list[set[str] | None]]:
    """Each component a script defines and the options each of its arguments takes."""
    found, aliases = {}, {}
    for path in DAIV_DIR.glob("*/static/*/js/**/*.js"):
        source = path.read_text(encoding="utf-8")
        for match in COMPONENT.finditer(source):
            registered, *defined = match.groups()
            name = registered or next(filter(None, defined))
            start = match.end() if registered else match.end() - 1
            if registered and not re.match(r"\s*,\s*(?:function\s*)?\(", source[start:]):
                aliases[name] = re.match(r"\s*,\s*(\w+)", source[start:])[1]
                continue
            found[name] = [option_names(argument) for argument in top_level_parts(bracketed(source, start))]
    return found | {name: found[target] for name, target in aliases.items() if target in found}


def unknown_options(expression: str, known: dict[str, list[set[str] | None]]) -> list[str]:
    match = CALL.match(expression)
    if not match:
        return []
    name, arguments = match[1], top_level_parts(match[3] or "")
    if name not in known:
        return [f"no script defines the component {name}"]
    return [
        f"{name} takes no option {option}"
        for argument, taken in zip(arguments, known[name], strict=False)
        for option in sorted((option_names(argument) or set()) - (taken or set()) if taken is not None else ())
    ]


def test_every_component_takes_the_options_its_template_passes():
    """Alpine drops an option the component does not name, without a word."""
    problems = [
        f"{path.relative_to(DAIV_DIR)}: {problem}"
        for path in html_templates()
        for tag in markup(path.read_text(encoding="utf-8")).find_all(attrs={"x-data": True})
        for problem in unknown_options(str(tag["x-data"]), components())
    ]

    assert not problems, "\n".join(problems)


@pytest.mark.parametrize(
    ("expression", "problems"),
    [
        ("picker({ repos: 'a', open: [1, 2] })", []),
        ("picker({ repos: 'a', closed: 1 })", ["picker takes no option closed"]),
        ("picker", []),
        ("piker()", ["no script defines the component piker"]),
        ("{ open: false }", []),
        ("anything({ whatever: 1 })", []),
    ],
)
def test_an_option_no_component_takes_is_seen(expression, problems):
    known = {"picker": [option_names("{ repos, open = [] } = {}")], "anything": [option_names("{ a, ...rest }")]}

    assert unknown_options(expression, known) == problems
