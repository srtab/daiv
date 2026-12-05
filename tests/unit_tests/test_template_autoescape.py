"""Repository-wide guard: no template turns autoescaping off except the reviewed uses below.

Autoescaping alone makes JSON safe inside an attribute; `|safe` there lets an admin-set value inject markup.
"""

from __future__ import annotations

from django.template.base import Lexer, TokenType

from tests.unit_tests.test_template_comments import DAIV_DIR, iter_template_files

UNESCAPING_FILTERS = {"safe", "safeseq"}
REVIEWED = {
    ("blog/templates/blog/post.html", "post.html|safe"),
    ("dashboard/templates/dashboard/homepage.html", "faq.answer|safe"),
}


def unescaped_outputs(source: str) -> list[str]:
    found = []
    for token in Lexer(source).tokenize():
        if token.token_type is TokenType.VAR:
            filters = {part.split(":", 1)[0].strip() for part in token.contents.split("|")[1:]}
            if filters & UNESCAPING_FILTERS:
                found.append(token.contents)
        elif token.token_type is TokenType.BLOCK and token.contents.split() == ["autoescape", "off"]:
            found.append(token.contents)
    return found


def test_no_template_turns_autoescaping_off_unreviewed():
    found = {
        (str(path.relative_to(DAIV_DIR)), contents)
        for path in iter_template_files()
        if path.suffix == ".html"
        for contents in unescaped_outputs(path.read_text(encoding="utf-8"))
    }
    assert found - REVIEWED == set()


def test_guard_flags_safe_filters_and_autoescape_off():
    source = "{{ a }} {{ b|safe }} {{ c|default:'x'|safeseq }} {% autoescape off %}{{ d }}{% endautoescape %}"
    assert unescaped_outputs(source) == ["b|safe", "c|default:'x'|safeseq", "autoescape off"]
