"""Run a JS module under node and read back what it did.

Several suites assert on behaviour a source-string grep cannot see. They differ in the
harness they run and the payload they feed it, not in how node is invoked, so the
invocation lives here. Booting a *particular* module is a layer up: the two chat suites
share ``chat/chat_stream_driver.py``. ``run_node`` starts a node for each harness; ``ask_node``
keeps one for a harness that only maps a payload to a value, which hundreds of tests call.

Every ``vm`` context a harness creates first runs the real JavaScript catalog of ``lang`` and
``core/js/date-formats.js``, as ``base.html`` loads them before any script, so modules call
Django's own ``gettext``, ``ngettext``, ``pgettext``, ``interpolate`` and ``get_format``. Its
translations are dropped, so a test does not depend on compiled catalogs: ``catalog`` holds the
ones a test needs, such as a stand-in ``pt`` translation, a string mapping to a string and a
plural msgid to its forms.
"""

from __future__ import annotations

import atexit
import functools
import json
import shutil
import subprocess  # noqa: S404
from pathlib import Path
from typing import Any

from django.test import RequestFactory
from django.utils import translation

import pytest

NODE = shutil.which("node")
DATE_FORMATS_JS = Path(__file__).resolve().parents[2] / "daiv" / "core" / "static" / "core" / "js" / "date-formats.js"

requires_node = pytest.mark.skipif(NODE is None, reason="node is required to drive JS modules under test")

BROWSER_STORAGE = """
/* `localStorage`: entries are its enumerable keys, `blocked` makes every use of it raise, and so does an entry that
   takes it over `quota` characters, which leaves the one it replaces. */
const browserStorage = (entries = {}, { blocked = false, quota = null } = {}) => {
  const refuse = () => { throw new Error("storage blocked"); };
  const method = (fn) => ({ value: blocked ? refuse : fn, enumerable: false });
  const storage = Object.defineProperties({ ...entries }, {
    getItem: method((key) => (Object.hasOwn(storage, key) ? storage[key] : null)),
    setItem: method((key, value) => {
      const size = Object.entries({ ...storage, [key]: String(value) }).flat().join("").length;
      if (size > (quota ?? Infinity)) throw new Error("storage full");
      storage[key] = String(value);
    }),
    removeItem: method((key) => { delete storage[key]; }),
  });
  return storage;
};
"""

_PRELUDE = """
import __catalogVm from "node:vm";
{
  const source = __CATALOG_SOURCE__;
  const formats = __DATE_FORMATS_SOURCE__;
  const extra = __CATALOG_EXTRA__;
  const createContext = __catalogVm.createContext;
  __catalogVm.createContext = (sandbox, ...rest) => {
    const context = createContext(sandbox, ...rest);
    __catalogVm.runInContext(source, context);
    __catalogVm.runInContext(`django.catalog = ${JSON.stringify(extra)};`, context);
    __catalogVm.runInContext(formats, context);
    return context;
  };
}
"""

_ANSWER_EACH_LINE = """
import { createInterface } from "node:readline";
let rejected = null;
process.on("unhandledRejection", (error) => (rejected = error));
for await (const line of createInterface({ input: process.stdin })) {
  let reply;
  rejected = null;
  try {
    reply = { value: answer(JSON.parse(line)) };
    await new Promise(setImmediate);
    if (rejected) throw rejected;
  } catch (error) {
    reply = { error: String(error?.stack ?? error) };
  }
  process.stdout.write(JSON.stringify(reply) + "\\n");
}
"""


@functools.cache
def catalog_source(lang: str = "en") -> str:
    """The script ``base.html`` loads for ``lang``, as the catalog view renders it."""
    from core.views import JavaScriptCatalogView

    with translation.override(lang):
        response = JavaScriptCatalogView.as_view()(RequestFactory().get("/"), lang=lang, version="dev")
    return response.content.decode()


def _prelude(catalog: dict | None, lang: str) -> str:
    return (
        _PRELUDE
        .replace("__CATALOG_SOURCE__", json.dumps(catalog_source(lang)))
        .replace("__DATE_FORMATS_SOURCE__", json.dumps(DATE_FORMATS_JS.read_text()))
        .replace("__CATALOG_EXTRA__", json.dumps(catalog or {}))
    )


def run_node(harness: str, payload: dict, *, catalog: dict | None = None, lang: str = "en") -> Any:
    """Run ``harness`` as an ES module with ``payload`` on stdin, parsing its stdout as JSON.

    ``catalog`` holds the translations, and ``lang`` the catalog whose formats, every context the harness creates has.
    """
    proc = subprocess.run(  # noqa: S603
        [str(NODE), "--input-type=module", "-e", _prelude(catalog, lang) + harness],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def ask_node(harness: str, payload: dict, *, catalog: dict | None = None, lang: str = "en") -> Any:
    """The JSON value of ``answer(payload)``, a function ``harness`` defines, from a node process kept between calls.

    ``answer`` keeps nothing from one call to the next: it loads the modules in a ``vm`` context of its own, and bounds
    what it runs there with ``vm``'s ``timeout``. ``catalog`` and ``lang`` are ``run_node``'s.
    """
    process = _kept_node(_prelude(catalog, lang) + harness + _ANSWER_EACH_LINE)
    process.stdin.write(json.dumps(payload) + "\n")
    process.stdin.flush()
    reply = json.loads(process.stdout.readline())
    assert "error" not in reply, reply["error"]
    return reply["value"]


@functools.cache
def _kept_node(source: str) -> subprocess.Popen:
    process = subprocess.Popen(  # noqa: S603
        [str(NODE), "--input-type=module", "-e", source], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    atexit.register(process.communicate)
    return process
