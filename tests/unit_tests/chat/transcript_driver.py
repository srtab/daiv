"""Boot the transcript modules (labels, tool rows, run blocks) under node, without the chat component."""

from __future__ import annotations

from typing import Any

from tests.unit_tests.chat.chat_stream_driver import (
    DIFF_STUB,
    TOOL_RENDERERS_JS,
    TRANSCRIPT_BLOCKS_JS,
    TRANSCRIPT_LABELS_JS,
)
from tests.unit_tests.jsdriver import ask_node

_HARNESS = f"""
import {{ readFileSync }} from "node:fs";
import vm from "node:vm";

const escape = (s) => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
const markdown = (raw) => escape(raw).replace(/\\*\\*(.+?)\\*\\*/g, "<strong>$1</strong>");
const answer = (payload) => {{
  const script = payload.labels == null ? null : {{ textContent: JSON.stringify(payload.labels) }};
  const sandbox = {{
    document: {{
      documentElement: {{ lang: payload.lang }},
      getElementById: (id) => (id === "chat-transcript-labels" ? script : null),
    }},
    Diff: {DIFF_STUB},
    vars: payload.vars,
    console,
    URL,
  }};
  if (payload.markdown) sandbox.renderMarkdown = markdown;
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  for (const src of payload.sources) vm.runInContext(readFileSync(src, "utf8"), sandbox);
  return vm.runInContext(payload.expr, sandbox, {{ timeout: 60_000 }});
}};
"""


def run_transcript(
    expr: str,
    values: dict,
    *,
    blocks: bool = True,
    labels: dict | None = None,
    markdown: bool = False,
    lang: str = "en",
    catalog: dict | None = None,
) -> Any:
    """Evaluate ``expr`` once the modules have loaded, with ``values`` bound to ``vars``; return its JSON value.

    ``labels`` is the ``chat-transcript-labels`` payload the page would carry (e.g. ``{"show_raw": True}``).
    ``markdown`` installs a ``renderMarkdown`` stand-in: ``**x**`` becomes ``<strong>x</strong>``, the rest is escaped.
    ``lang`` is the page's ``<html lang>``, and ``catalog`` the translations its catalog adds (see ``jsdriver``).
    """
    sources = [TRANSCRIPT_LABELS_JS, TOOL_RENDERERS_JS, *([TRANSCRIPT_BLOCKS_JS] if blocks else [])]
    payload = {
        "sources": [str(src) for src in sources],
        "expr": expr,
        "vars": values,
        "markdown": markdown,
        "lang": lang,
    }
    if labels is not None:
        payload["labels"] = labels
    return ask_node(_HARNESS, payload, catalog=catalog, lang=lang)
