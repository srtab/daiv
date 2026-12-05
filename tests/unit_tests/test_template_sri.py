"""Repository-wide guard: every script or stylesheet a template loads from another origin carries SRI.

Lives at the top of tests/unit_tests/ rather than mirroring an app package: it covers every template
the project ships, not a daiv module.
"""

from __future__ import annotations

import re

from tests.unit_tests.test_template_comments import DAIV_DIR, iter_template_files

TEMPLATE_SYNTAX_RE = re.compile(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", re.DOTALL)
TAG_RE = re.compile(r"<(script|link)\b([^>]*)>", re.IGNORECASE)
ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""")
LOADING_LINK_RELS = {"stylesheet", "modulepreload", "preload"}


def external_subresources_missing_sri(source: str) -> list[str]:
    missing = []
    for match in TAG_RE.finditer(TEMPLATE_SYNTAX_RE.sub(" ", source)):
        tag = match.group(1).lower()
        attrs = {
            m.group(1).lower(): next(value for value in m.group(2, 3, 4) if value is not None)
            for m in ATTR_RE.finditer(match.group(2))
        }
        url = attrs.get("src") if tag == "script" else attrs.get("href")
        if not url or not url.startswith(("http://", "https://", "//")):
            continue
        if tag == "link" and not LOADING_LINK_RELS & set(attrs.get("rel", "").lower().split()):
            continue
        if not attrs.get("integrity", "").startswith("sha384-") or attrs.get("crossorigin") != "anonymous":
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
