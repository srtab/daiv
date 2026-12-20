from __future__ import annotations

import re

from django.contrib.staticfiles import finders

from sessions.transcript_icons import TRANSCRIPT_ICONS, transcript_icons

from tests.unit_tests.test_template_comments import DAIV_DIR

CHAT_JS = DAIV_DIR / "chat" / "static" / "chat" / "js"
TRANSCRIPT_JS = ("tool-renderers.js", "transcript-blocks.js", "chat-stream.js", "transcript-labels.js")
ICON_LITERAL = re.compile(r"""\bicon:\s*["']([\w-]+)["']|iconHTML\(\s*["']([\w-]+)["']""")


def test_every_icon_the_transcript_js_names_ships_rendered():
    sources = [(CHAT_JS / name).read_text(encoding="utf-8") for name in TRANSCRIPT_JS]
    named = {a or b for source in sources for a, b in ICON_LITERAL.findall(source)}
    assert {"document-text", "puzzle-piece", "light-bulb"} <= named
    assert named <= set(transcript_icons())
    assert [name for name in TRANSCRIPT_ICONS if not finders.find(f"core/img/icons/{name}.svg")] == []


def test_the_browser_icon_ships():
    assert "browser" in TRANSCRIPT_ICONS
    assert finders.find("core/img/icons/browser.svg")
