"""Repository-wide check that templates and project scripts mark the text they show (INV-3).

Lives at the top of tests/unit_tests/ like test_template_comments.py: it covers every template and
script DAIV ships, not a daiv module. The rules are heuristics, and translation_exceptions.toml holds
what they leave unmarked on purpose: the public pages, the blog, names, units and text the model
reads. Python modules are out of scope; review checks those.
"""

from __future__ import annotations

import html
import re
import subprocess  # noqa: S404
import tomllib
from dataclasses import dataclass
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING

from django.template.base import Lexer, TokenType

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
DAIV_DIR = REPO_ROOT / "daiv"
EXCEPTIONS_FILE = Path(__file__).with_name("translation_exceptions.toml")
EXCEPTIONS = tomllib.loads(EXCEPTIONS_FILE.read_text(encoding="utf-8"))
PUBLIC_TEMPLATES: list[str] = EXCEPTIONS["public_templates"]
WORDS = frozenset(EXCEPTIONS["words"])
SCRIPT_STRINGS = frozenset(EXCEPTIONS["script_strings"])

PLACEHOLDER = "\x00"
BLANKED_BLOCKS = {"comment": "endcomment", "blocktranslate": "endblocktranslate", "blocktrans": "endblocktrans"}
UNCHECKED_TAGS = frozenset({"translate", "trans", "blocktranslate", "blocktrans", "load", "extends", "url", "static"})
TAG_LITERAL = re.compile(r"""(?P<marked>_\(\s*)?(?P<literal>"[^"]*"|'[^']*')""")

TEXT_ATTRIBUTE = re.compile(
    r"title|placeholder|aria-label|aria-description|alt|hx-confirm|hx-prompt"
    r"|data-(?:[\w-]+-)?(?:label|message|confirm|title|text)"
)
PLAIN_ALPINE_ATTRIBUTES = frozenset({"x-ref", "x-cloak", ":class", ":style", "x-bind:class", "x-bind:style"})
ATTRIBUTE = re.compile(r"""(?P<name>[^\s"'>/=]+)(?:\s*=\s*(?P<value>"[^"]*"|'[^']*'|[^\s"'>]+))?""")
SCRIPT_TYPES = frozenset({"", "module", "text/javascript", "application/javascript"})

CODE_CHARACTER = re.compile(r"[\d_:/\\.=@$#{}\[\]<>|*+~^]")
SHORTCODE = re.compile(r":[\w+-]+:")
PUNCTUATION = "()\"',.;:!?…—–-«»“”‘’"

NAME = re.compile(r"[A-Za-z_$][\w$]*")
NUMBER = re.compile(r"\d[\w.]*")
ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\n": ""}
REGEX_AFTER_PUNCTUATION = frozenset("(,=:[!&|?{};+-*%<>~^")
KEYWORDS = frozenset({"return", "typeof", "case", "do", "else", "in", "of", "new", "delete", "void", "throw", "yield"})
REGEX_AFTER_WORDS = KEYWORDS | {"await"}

GETTEXT_CALLS = frozenset({"gettext", "ngettext", "pgettext", "npgettext", "gettext_noop"})
QUIET_CALLS = frozenset({
    "Error",
    "TypeError",
    "RangeError",
    "querySelector",
    "querySelectorAll",
    "closest",
    "matches",
    "getElementById",
    "getAttribute",
    "removeAttribute",
    "hasAttribute",
    "toggleAttribute",
    "addEventListener",
    "removeEventListener",
    "dispatchEvent",
    "Event",
    "CustomEvent",
    "createElement",
    "startsWith",
    "endsWith",
    "includes",
    "fetch",
})

HTML_TAG = re.compile(r"<[^<>]*>")
FORMAT_PLACEHOLDER = re.compile(r"%\(\w+\)[sd]|%[sd]")
NOT_PROSE = re.compile(r"[\[\]{}=#/\\_<>]")
PROSE_WORD = re.compile(r"[A-Za-z][a-z'’]+[.,:;!?…]?")
CAPITALISED_WORD = re.compile(r"[A-Z][a-z]+[.!?…:]?")


def readable(text: str) -> str:
    return " ".join(text.replace(PLACEHOLDER, " … ").split())


def flagged_words(text: str) -> list[str]:
    """The words of template text or of a text attribute that read as unmarked prose."""
    flagged = []
    for word in text.replace(PLACEHOLDER, " ").split():
        if SHORTCODE.fullmatch(word):
            continue
        core = word.strip(PUNCTUATION)
        if sum(character.isalpha() for character in core) < 2:
            continue
        if CODE_CHARACTER.search(core) or core.isupper() or core in WORDS:
            continue
        flagged.append(core)
    return flagged


def is_sentence(text: str) -> bool:
    """Whether a script literal reads as prose: two words, or one capitalised word, and nothing code-like."""
    text = FORMAT_PLACEHOLDER.sub(" ", HTML_TAG.sub(" ", text)).replace(PLACEHOLDER, " ")
    if NOT_PROSE.search(text):
        return False
    words = text.split()
    if sum(bool(PROSE_WORD.fullmatch(word)) for word in words) >= 2:
        return True
    return len(words) == 1 and CAPITALISED_WORD.fullmatch(words[0]) is not None


@dataclass(frozen=True)
class Token:
    kind: str
    text: str
    line: int
    expressions: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class Frame:
    bracket: str
    callee: tuple[str, ...] = ()
    subscript: bool = False


def tokenize(source: str) -> list[Token]:
    """Names, punctuation and string or template literals; comments and regex literals are dropped."""
    tokens: list[Token] = []
    position, line = 0, 1
    while position < len(source):
        character = source[position]
        if source.startswith("//", position):
            end = source.find("\n", position)
            end = len(source) if end < 0 else end
        elif source.startswith("/*", position):
            end = source.find("*/", position + 2)
            end = len(source) if end < 0 else end + 2
        elif character in "'\"`":
            text, end, expressions = read_literal(source, position)
            tokens.append(Token("string", text, line, tuple((line + offset, code) for offset, code in expressions)))
        elif character == "/" and regex_may_start(tokens):
            end = regex_end(source, position)
        elif match := NAME.match(source, position):
            end = match.end()
            tokens.append(Token("name", match.group(), line))
        elif match := NUMBER.match(source, position):
            end = match.end()
        else:
            end = position + 1
            if not character.isspace():
                tokens.append(Token("punct", character, line))
        line += source.count("\n", position, end)
        position = end
    return tokens


def read_literal(source: str, start: int) -> tuple[str, int, list[tuple[int, str]]]:
    """The text of the string or template literal at `start`, each `${…}` a placeholder, and where it ends.

    Each `${…}` expression is returned too, with its line offset from `start`.
    """
    quote = source[start]
    parts = []
    expressions = []
    position = start + 1
    while position < len(source):
        character = source[position]
        if character == quote:
            return "".join(parts), position + 1, expressions
        if character == "\\":
            escaped = source[position + 1 : position + 2]
            parts.append(ESCAPES.get(escaped, escaped))
            position += 2
        elif quote == "`" and source.startswith("${", position):
            parts.append(PLACEHOLDER)
            end = expression_end(source, position + 2)
            expressions.append((source.count("\n", start, position), source[position + 2 : end - 1]))
            position = end
        elif character == "\n" and quote != "`":
            return "".join(parts), position, expressions
        else:
            parts.append(character)
            position += 1
    return "".join(parts), position, expressions


def expression_end(source: str, position: int) -> int:
    depth = 1
    while position < len(source):
        character = source[position]
        if character in "'\"`":
            _, position, _ = read_literal(source, position)
            continue
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if not depth:
                return position + 1
        position += 1
    return position


def regex_may_start(tokens: list[Token]) -> bool:
    if not tokens:
        return True
    last = tokens[-1]
    if last.kind == "punct":
        return last.text in REGEX_AFTER_PUNCTUATION
    return last.kind == "name" and last.text in REGEX_AFTER_WORDS


def regex_end(source: str, start: int) -> int:
    position = start + 1
    in_class = False
    while position < len(source) and source[position] != "\n":
        character = source[position]
        if character == "\\":
            position += 2
            continue
        if character == "[":
            in_class = True
        elif character == "]":
            in_class = False
        elif character == "/" and not in_class:
            break
        position += 1
    position += 1
    while position < len(source) and source[position].isalpha():
        position += 1
    return position


def open_frame(tokens: list[Token], index: int) -> Frame:
    bracket = tokens[index].text
    previous = tokens[index - 1] if index else None
    if bracket == "(" and previous is not None and previous.kind == "name":
        callee = [previous.text]
        cursor = index - 2
        while cursor > 0 and tokens[cursor].text == "." and tokens[cursor - 1].kind == "name":
            callee.insert(0, tokens[cursor - 1].text)
            cursor -= 2
        return Frame(bracket, callee=tuple(callee))
    if bracket == "[" and previous is not None:
        follows_value = previous.text in ")]" or (previous.kind in ("name", "string") and previous.text not in KEYWORDS)
        return Frame(bracket, subscript=follows_value)
    return Frame(bracket)


def is_code_string(tokens: list[Token], index: int, frame: Frame | None) -> bool:
    """Whether the literal at `index` is a msgid, an argument nobody reads, a compared value, a key or a mirror."""
    before = [token.text for token in tokens[max(0, index - 2) : index]]
    after = [token.text for token in tokens[index + 1 : index + 3]]
    if frame is not None and frame.bracket == "(" and frame.callee:
        if frame.callee[-1] in GETTEXT_CALLS and before[-1:] in (["("], [","]) and after[:1] in ([")"], [","]):
            return True
        if frame.callee[-1] == "setAttribute":
            name = tokens[index - 2] if index >= 2 and before[-1:] == [","] else None
            return name is None or name.kind != "string" or not TEXT_ATTRIBUTE.fullmatch(name.text)
        if frame.callee[-1] in QUIET_CALLS or frame.callee[-2:-1] == ("console",):
            return True
    if before[-2:] in (["=", "="], ["!", "="]) or after[:2] in (["=", "="], ["!", "="]) or before[-1:] == ["case"]:
        return True
    if frame is not None and frame.bracket == "{" and before[-1:] in (["{"], [","]) and after[:1] == [":"]:
        return True
    if frame is not None and frame.subscript and before[-1:] == ["["] and after[:1] == ["]"]:
        return True
    return tokens[index].text in SCRIPT_STRINGS


def scan_script(source: str) -> list[tuple[int, str]]:
    """Line and text of each prose string literal in a script that no `gettext`-family call marks."""
    tokens = tokenize(source)
    frames: list[Frame] = []
    hits = []
    for index, token in enumerate(tokens):
        if token.kind == "punct" and token.text in "([{":
            frames.append(open_frame(tokens, index))
        elif token.kind == "punct" and token.text in ")]}":
            if frames:
                frames.pop()
        elif (
            token.kind == "string"
            and is_sentence(token.text)
            and not is_code_string(tokens, index, frames[-1] if frames else None)
        ):
            hits.append((token.line, f'"{readable(token.text)}"'))
        for line, expression in token.expressions:
            hits.extend((line + offset - 1, text) for offset, text in scan_script(expression))
    return hits


def tag_literals(contents: str) -> list[str]:
    """The prose literals of a block or variable tag, except `_("…")` and those of tags that take names or paths."""
    if contents.split(maxsplit=1)[0] in UNCHECKED_TAGS:
        return []
    literals = (match["literal"][1:-1] for match in TAG_LITERAL.finditer(contents) if not match["marked"])
    return [literal for literal in literals if is_sentence(literal)]


def flatten(source: str) -> tuple[str, list[tuple[int, str]]]:
    """The template as HTML, each tag a placeholder and comment and blocktranslate bodies blank, lines kept.

    Also returns the line and text of each prose literal written inside a tag.
    """
    parts = []
    hits = []
    closing = ""
    for token in Lexer(source).tokenize():
        if token.token_type in (TokenType.BLOCK, TokenType.VAR):
            name = token.contents.split(maxsplit=1)[0] if token.contents.strip() else ""
            if not closing and name:
                hits.extend((token.lineno, f'"{readable(literal)}"') for literal in tag_literals(token.contents))
            if token.token_type is TokenType.BLOCK:
                if closing and name == closing:
                    closing = ""
                elif not closing:
                    closing = BLANKED_BLOCKS.get(name, "")
            parts.append(PLACEHOLDER)
        elif token.token_type is TokenType.TEXT:
            parts.append(re.sub(r"[^\n]", " ", token.contents) if closing else token.contents)
    return "".join(parts), hits


class TemplateScanner(HTMLParser):
    """Sends a flattened template's text and text attributes to the text rule, its scripts to the script rule."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.hits: list[tuple[int, str]] = []
        self._text: list[str] = []
        self._text_line = 0
        self._raw_element = ""
        self._script: list[str] | None = None
        self._script_line = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._flush_text()
        line = self.getpos()[0]
        raw = self.get_starttag_text() or ""
        for match in ATTRIBUTE.finditer(raw, len(tag) + 1):
            if match["value"] is None:
                continue
            name = match["name"].lstrip(PLACEHOLDER).lower()
            value = match["value"]
            value = html.unescape(value[1:-1] if value[0] in "\"'" else value)
            value_line = line + raw.count("\n", 0, match.start("value"))
            if TEXT_ATTRIBUTE.fullmatch(name):
                if flagged_words(value):
                    self.hits.append((value_line, f'{name}="{readable(value)}"'))
            elif name.startswith(("x-", "@", ":")) and not (
                name in PLAIN_ALPINE_ATTRIBUTES or name.startswith("x-transition")
            ):
                self.hits.extend((value_line + offset - 1, f"{name}: {text}") for offset, text in scan_script(value))
        if tag in ("script", "style"):
            self._raw_element = tag
            script_type = (dict(attrs).get("type") or "").strip().lower()
            self._script = [] if tag == "script" and script_type in SCRIPT_TYPES else None
            self._script_line = line + raw.count("\n")

    def handle_endtag(self, tag: str) -> None:
        self._flush_text()
        if tag in ("script", "style"):
            if self._script is not None:
                self.hits.extend(
                    (self._script_line + offset - 1, text) for offset, text in scan_script("".join(self._script))
                )
            self._raw_element = ""
            self._script = None

    def handle_data(self, data: str) -> None:
        if self._raw_element:
            if self._script is not None:
                self._script.append(data)
        else:
            self._add_text(data)

    def handle_entityref(self, name: str) -> None:
        self._add_text(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self._add_text(html.unescape(f"&#{name};"))

    def handle_comment(self, data: str) -> None:
        self._flush_text()

    def handle_decl(self, decl: str) -> None:
        self._flush_text()

    def close(self) -> None:
        super().close()
        self._flush_text()

    def _add_text(self, text: str) -> None:
        if not self._text:
            self._text_line = self.getpos()[0]
        self._text.append(text)

    def _flush_text(self) -> None:
        text, self._text = "".join(self._text), []
        for offset, line_text in enumerate(text.split("\n")):
            if flagged_words(line_text):
                self.hits.append((self._text_line + offset, readable(line_text)))


def scan_template(source: str) -> list[tuple[int, str]]:
    """Line and text of each unmarked string in a template's text, text attributes and scripts."""
    html_source, tag_hits = flatten(source)
    scanner = TemplateScanner()
    scanner.feed(html_source)
    scanner.close()
    return sorted(scanner.hits + tag_hits)


def is_public(relative_path: str) -> bool:
    return any(
        relative_path == entry or (entry.endswith("/") and relative_path.startswith(entry))
        for entry in PUBLIC_TEMPLATES
    )


@cache
def listed_files() -> tuple[Path, ...]:
    """daiv/'s tracked and untracked, not ignored, files that exist, as check_translations.py copies them."""
    listed = subprocess.run(  # noqa: S603
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "daiv"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode()
    return tuple(sorted(path for name in filter(None, listed.split("\0")) if (path := REPO_ROOT / name).is_file()))


def iter_templates() -> Iterator[Path]:
    for path in listed_files():
        if "templates" in path.relative_to(DAIV_DIR).parts[:-1]:
            yield path


def iter_scripts() -> Iterator[Path]:
    for path in listed_files():
        parts = path.relative_to(DAIV_DIR).parts
        if (
            path.suffix == ".js"
            and "vendor" not in parts
            and "node_modules" not in parts
            and not path.name.endswith(".min.js")
        ):
            yield path


def test_flags_unmarked_template_text_with_its_line():
    source = "\n".join(['{% extends "base_app.html" %}', "{% load i18n %}", "<button>Save changes</button>"])

    assert scan_template(source) == [(3, "Save changes")]


def test_marked_and_hidden_template_text_passes():
    source = "\n".join([
        "{% load i18n %}",
        '<h1>{% translate "Runs" %}</h1>',
        "<p>{% blocktranslate count n=runs %}One run{% plural %}{{ n }} runs{% endblocktranslate %}</p>",
        "{% comment %}A note for maintainers{% endcomment %}",
        "{# A short note #}",
        "<!-- An HTML comment -->",
        "<style>.empty::after { content: 'Nothing here'; }</style>",
    ])

    assert scan_template(source) == []


def test_flags_literal_text_attributes():
    source = "\n".join([
        '<input type="search"',
        '       placeholder="Search runs">',
        '<button aria-label="Close panel" title="{% translate "Close" %}"></button>',
        '<div data-error-message="Loading failed" data-state="Still running"></div>',
    ])

    assert scan_template(source) == [
        (2, 'placeholder="Search runs"'),
        (3, 'aria-label="Close panel"'),
        (4, 'data-error-message="Loading failed"'),
    ]


def test_flags_script_literals_in_files_inline_scripts_and_alpine():
    template = "\n".join([
        "<script>",
        "  const label = 'Loading runs';",
        "</script>",
        "<button x-text=\"copied ? 'Copied' : label\"></button>",
        '<span x-show="open" x-transition:enter="ease-out" :class="open ? \'hidden block\' : \'\'" x-cloak></span>',
        '<script type="application/ld+json">{"name": "Some words"}</script>',
    ])

    assert scan_script("const el = document.querySelector('#copy');\nel.textContent = 'Copied';") == [(2, '"Copied"')]
    assert scan_template(template) == [(2, '"Loading runs"'), (4, 'x-text: "Copied"')]


def test_flags_prose_literals_inside_template_tags():
    source = "\n".join([
        '{% include "sessions/_details.html" with title="Session details" %}',
        '<span>{{ run.branch|default:"Not set" }}</span>',
        '{% include "accounts/_avatar.html" with user=session.user label=_("Owner") %}',
        '<a href="{% url "sessions:session_list" %}">{% translate "Save changes" %}</a>',
        '{% comment %}{% include "x.html" with title="Old details" %}{% endcomment %}',
    ])

    assert scan_template(source) == [(1, '"Session details"'), (2, '"Not set"')]


@pytest.mark.parametrize(
    "template",
    [
        "<p>DAIV</p>",
        "<p>GitLab &middot; GitHub</p>",
        "<td>42</td>",
        "<span>MCP &middot; API</span>",
        '<option value="MiB">MiB</option>',
        "<code>owner/repo</code>",
    ],
)
def test_names_numbers_and_entities_pass(template):
    assert scan_template(template) == []


@pytest.mark.parametrize(
    "script",
    [
        'button.title = gettext("Copy the link");',
        'label = interpolate(ngettext("One run", "%(count)s runs", n), {count: n}, true);',
        'console.warn("Could not copy the link", error);',
        'throw new Error("Failed to load the page");',
        "if (state === 'Not found') return;",
        "switch (kind) { case 'Some words': break; }",
        'const headers = {"Some header": 1};',
        'const value = labels["Some label"];',
        'el.closest("Some selector");',
        "const answer = `${count} runs`;",
        'const NO_PREFERENCE = "No preference";',
    ],
)
def test_marked_and_code_script_literals_pass(script):
    assert scan_script(script) == []


def test_set_attribute_value_is_checked_for_text_attributes_only():
    source = "\n".join([
        'button.setAttribute("aria-label", "Close panel");',
        'link.setAttribute("rel", "noopener noreferrer");',
    ])

    assert scan_script(source) == [(1, '"Close panel"')]


def test_literals_inside_template_literal_expressions_are_checked():
    source = "\n".join(["el.innerHTML = `<p>", '  <span>${ok ? "Copied" : "Copy failed"}</span>`;'])

    assert scan_script(source) == [(2, '"Copied"'), (2, '"Copy failed"')]


def test_script_rule_reads_past_regex_and_template_literals():
    source = "\n".join([
        "if (/'/.test(a)) b = 'Copied text';",
        "const status = `Loading ${count} runs`;",
        'const msg = gettext("Copied" + suffix);',
    ])

    assert scan_script(source) == [(1, '"Copied text"'), (2, '"Loading … runs"'), (3, '"Copied"')]


def test_public_pages_and_the_blog_are_excluded():
    assert is_public("blog/templates/blog/post.html")
    assert is_public("dashboard/templates/dashboard/homepage.html")
    assert not is_public("dashboard/templates/dashboard/landing_base.html")
    assert not is_public("dashboard/templates/dashboard/homepage_extra.html")


def test_every_public_template_entry_exists():
    missing = [entry for entry in PUBLIC_TEMPLATES if not (DAIV_DIR / entry).exists()]

    assert not missing, f"{EXCEPTIONS_FILE.name} lists public templates that no longer exist: {missing}"


def test_every_template_and_script_marks_its_text():
    """No signed-in template or project script shows a string that a translation tag or gettext doesn't mark."""
    failures: list[str] = []
    templates = scripts = 0

    for path in iter_templates():
        if is_public(path.relative_to(DAIV_DIR).as_posix()):
            continue
        templates += 1
        rel = path.relative_to(REPO_ROOT)
        failures.extend(f"{rel}:{line}: {text}" for line, text in scan_template(path.read_text(encoding="utf-8")))

    for path in iter_scripts():
        scripts += 1
        rel = path.relative_to(REPO_ROOT)
        failures.extend(f"{rel}:{line}: {text}" for line, text in scan_script(path.read_text(encoding="utf-8")))

    assert not failures, (
        "Unmarked text: mark it with {% translate %}, {% blocktranslate %} or gettext(), or, for a name, "
        f"a unit or text the model reads, add it to tests/unit_tests/{EXCEPTIONS_FILE.name}:\n" + "\n".join(failures)
    )
    assert templates > 100, f"only {templates} templates scanned: DAIV_DIR or the templates layout drifted"
    assert scripts > 30, f"only {scripts} scripts scanned: DAIV_DIR or the static layout drifted"
