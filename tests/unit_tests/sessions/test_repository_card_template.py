from __future__ import annotations

import html
import json
import re

from django.template.loader import render_to_string


def _submodule_label(path: str, parent: str) -> str:
    """The label the card's Alpine getter builds for a submodule row: its template string with each placeholder
    replaced as the JavaScript ``.replace`` calls do."""
    rendered = render_to_string("sessions/_repository_card.html", {})
    getter = html.unescape(re.search(r'data-testid="repository-card-submodule"\s+x-data="([^"]*)"', rendered).group(1))
    literal = re.search(r"return '((?:[^'\\]|\\.)*)'", getter).group(1)
    label = json.loads(f'"{literal}"')
    values = {"row.submodule.path": path, "row.submodule.parent": parent}
    for placeholder, expression in re.findall(r"\.replace\('([^']*)', (row\.submodule\.\w+)\)", getter):
        label = label.replace(placeholder, values[expression], 1)
    return label


def test_a_submodule_card_names_its_path_and_the_repository_that_records_it():
    assert _submodule_label("libs/lib", "demo/app") == "submodule libs/lib of demo/app"
