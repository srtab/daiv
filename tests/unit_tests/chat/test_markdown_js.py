"""The DOMPurify hook in ``chat/js/markdown.js`` that keeps agent markdown from loading other origins.

Driven under node with a stub DOMPurify that hands back the registered hook, which then runs on fake
element nodes; the real sanitizer is checked in the browser.
"""

from __future__ import annotations

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

MARKDOWN_JS = DAIV_DIR / "chat" / "static" / "chat" / "js" / "markdown.js"

_HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { src, nodes } = JSON.parse(readFileSync(0, "utf8"));
const hooks = [];
const configs = [];
const sandbox = {
  URL,
  console,
  location: { href: "https://daiv.test/sessions/1/", origin: "https://daiv.test" },
  marked: { parse: (raw) => raw },
  hljs: { highlightElement: () => {} },
  DOMPurify: {
    addHook: (entry, fn) => hooks.push([entry, fn]),
    sanitize: (html, config) => { configs.push(config); return html; },
  },
  document: {
    createElement: () => ({ innerHTML: "", content: { querySelectorAll: () => [] } }),
  },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(readFileSync(src, "utf8"), sandbox);
sandbox.renderMarkdown("first");
sandbox.renderMarkdown("second");

const fake = ({ tag, attrs }) => ({
  nodeType: 1,
  tagName: tag.toUpperCase(),
  attrs: { ...attrs },
  removed: false,
  hasAttribute(name) { return name in this.attrs; },
  getAttribute(name) { return this.attrs[name]; },
  setAttribute(name, value) { this.attrs[name] = value; },
  removeAttribute(name) { delete this.attrs[name]; },
  remove() { this.removed = true; },
});

const results = nodes.map((spec) => {
  const node = fake(spec);
  hooks.forEach(([, fn]) => fn(node));
  return { removed: node.removed, attrs: node.attrs };
});
process.stdout.write(JSON.stringify({
  hooks: hooks.map(([entry]) => entry),
  forbidAttr: configs[0].FORBID_ATTR,
  results,
}));
"""


def _run(*nodes: dict) -> dict:
    return run_node(_HARNESS, {"src": str(MARKDOWN_JS), "nodes": list(nodes)})


def test_hook_is_installed_once_and_inline_resource_attributes_are_forbidden():
    out = _run()
    assert out["hooks"] == ["afterSanitizeAttributes"]
    assert set(out["forbidAttr"]) >= {"style", "srcset"}


@pytest.mark.parametrize(
    "node",
    [
        {"tag": "img", "attrs": {"src": "https://evil.example/?d=secret"}},
        {"tag": "img", "attrs": {"src": "//evil.example/pixel.png"}},
        {"tag": "img", "attrs": {"src": "http://daiv.test/pixel.png"}},
        {"tag": "video", "attrs": {"src": "/media/clip.mp4", "poster": "https://evil.example/p.png"}},
        {"tag": "audio", "attrs": {"src": "https://evil.example/a.mp3"}},
        {"tag": "source", "attrs": {"src": "https://evil.example/v.webm"}},
    ],
)
def test_elements_loading_another_origin_are_dropped(node):
    assert _run(node)["results"][0]["removed"] is True


@pytest.mark.parametrize(
    "src",
    [
        "/media/artifacts/chart.png",
        "chart.png",
        "https://daiv.test/media/chart.png",
        "data:image/png;base64,iVBORw0KGgo=",
        "blob:https://daiv.test/6c1f5a0e-1b8e-4d1e-9c55-0f3c2a1d7e10",
    ],
)
def test_same_origin_data_and_blob_images_are_kept(src):
    result = _run({"tag": "img", "attrs": {"src": src}})["results"][0]
    assert result == {"removed": False, "attrs": {"src": src}}


def test_external_background_attribute_is_stripped_but_the_element_stays():
    result = _run({"tag": "table", "attrs": {"background": "https://evil.example/bg.png"}})["results"][0]
    assert result == {"removed": False, "attrs": {}}


def test_links_that_keep_target_get_noopener_noreferrer():
    blank, area, plain = _run(
        {"tag": "a", "attrs": {"href": "https://example.com", "target": "_blank", "rel": "opener"}},
        {"tag": "area", "attrs": {"href": "https://example.com", "target": "_blank", "rel": "opener"}},
        {"tag": "a", "attrs": {"href": "https://example.com"}},
    )["results"]
    assert blank["attrs"]["rel"] == "noopener noreferrer"
    assert area["attrs"]["rel"] == "noopener noreferrer"
    assert plain["removed"] is False
    assert "rel" not in plain["attrs"]
