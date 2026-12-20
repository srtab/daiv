"""Run a JS module under node and read back what it did.

Several suites assert on behaviour a source-string grep cannot see. They differ in the
harness they run and the payload they feed it, not in how node is invoked, so the
invocation lives here. Booting a *particular* module is a layer up: the two chat suites
share ``chat/chat_stream_driver.py``.

Every ``vm`` context a harness creates first runs the real JavaScript catalog of ``lang`` and
``core/js/date-formats.js``, as ``base.html`` loads them before any script, so modules call
Django's own ``gettext``, ``ngettext``, ``pgettext``, ``interpolate`` and ``get_format``. Its
translations are dropped, so a test does not depend on compiled catalogs: ``catalog`` holds the
ones a test needs, such as a stand-in ``pt`` translation, a string mapping to a string and a
plural msgid to its forms.
"""

from __future__ import annotations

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


@functools.cache
def catalog_source(lang: str = "en") -> str:
    """The script ``base.html`` loads for ``lang``, as the catalog view renders it."""
    from core.views import JavaScriptCatalogView

    with translation.override(lang):
        response = JavaScriptCatalogView.as_view()(RequestFactory().get("/"), lang=lang, version="dev")
    return response.content.decode()


def run_node(harness: str, payload: dict, *, catalog: dict | None = None, lang: str = "en") -> Any:
    """Run ``harness`` as an ES module with ``payload`` on stdin, parsing its stdout as JSON.

    ``catalog`` holds the translations, and ``lang`` the catalog whose formats, every context the harness creates has.
    """
    prelude = (
        _PRELUDE
        .replace("__CATALOG_SOURCE__", json.dumps(catalog_source(lang)))
        .replace("__DATE_FORMATS_SOURCE__", json.dumps(DATE_FORMATS_JS.read_text()))
        .replace("__CATALOG_EXTRA__", json.dumps(catalog or {}))
    )
    proc = subprocess.run(  # noqa: S603
        [str(NODE), "--input-type=module", "-e", prelude + harness],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)
