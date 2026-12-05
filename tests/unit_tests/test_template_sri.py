"""Repository-wide guard: every script or stylesheet a template loads from another origin carries SRI.

Lives at the top of tests/unit_tests/ rather than mirroring an app package: it covers every template
the project ships, not a daiv module.
"""

from __future__ import annotations

from django.template.base import Lexer, TokenType

from bs4 import BeautifulSoup

from tests.unit_tests.test_template_comments import DAIV_DIR, iter_template_files

LOADING_LINK_RELS = {"stylesheet", "modulepreload", "preload"}


def external_subresources_missing_sri(source: str) -> list[str]:
    markup = "".join(token.contents for token in Lexer(source).tokenize() if token.token_type is TokenType.TEXT)
    missing = []
    for element in BeautifulSoup(markup, "html.parser").find_all(["script", "link"]):
        url = element.get("src" if element.name == "script" else "href")
        if not url or not url.startswith(("http://", "https://", "//")):
            continue
        if element.name == "link" and not LOADING_LINK_RELS & {rel.lower() for rel in element.get("rel", [])}:
            continue
        if not element.get("integrity", "").startswith("sha384-") or element.get("crossorigin") != "anonymous":
            missing.append(url)
    return missing


def test_external_scripts_and_stylesheets_carry_sri():
    offenders = {
        str(path.relative_to(DAIV_DIR)): missing
        for path in iter_template_files()
        if path.suffix == ".html" and (missing := external_subresources_missing_sri(path.read_text(encoding="utf-8")))
    }
    assert offenders == {}


def test_guard_flags_a_cdn_script_without_integrity():
    source = """
        <script defer src="https://cdn.example/lib.js"></script>
        <link rel="stylesheet" href="https://cdn.example/lib.css">
        <link rel="canonical" href="https://daiv.example/">
        <script src="{% static 'app.js' %}"></script>
        <script src="https://cdn.example/ok.js" integrity="sha384-abc" crossorigin="anonymous"></script>
        <script defer src=https://cdn.example/unquoted.js></script>
        <script {% if count > 0 %}defer{% endif %} src="https://cdn.example/after-tag.js"></script>
    """
    assert external_subresources_missing_sri(source) == [
        "https://cdn.example/lib.js",
        "https://cdn.example/lib.css",
        "https://cdn.example/unquoted.js",
        "https://cdn.example/after-tag.js",
    ]
