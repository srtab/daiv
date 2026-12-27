"""Show rendered pages to a real Chrome at phone width, and read back what does not fit.

Chrome opens one harness page, which loads each page in a phone-sized frame, measures it and posts what it found. That
needs nothing but a Chrome on the ``PATH``, so there is no driver to install or to keep in step with it.
"""

from __future__ import annotations

import json
import mimetypes
import shutil
import subprocess  # noqa: S404
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from django.contrib.staticfiles import finders

CHROME = next(filter(None, map(shutil.which, ("google-chrome", "chromium", "chrome"))), None)
HARNESS = (Path(__file__).parent / "page_harness.html").read_text(encoding="utf-8")
TIMEOUT_SECONDS = 240
WATCH_ERRORS = (
    b"<head><script>window.scriptErrors = [];"
    b"addEventListener('error', (event) => event.message && scriptErrors.push(event.message));"
    b"addEventListener('unhandledrejection', (event) => scriptErrors.push(String(event.reason)));</script>"
)


def measure(
    pages: dict[str, bytes], scripts: dict[str, bytes] | None = None, *, width: int, height: int = 740, frames: int = 6
) -> dict[str, list[str]]:
    """What is wrong with each of ``pages``, HTML by name, in a window ``width`` pixels wide.

    ``scripts`` are the ones a page loads that are no static file, by path.
    """
    assert CHROME is not None
    server = _PageServer(pages, scripts or {}, {"width": width, "height": height, "frames": frames})
    with server, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        flags = ["--headless=new", "--no-sandbox", "--no-first-run", "--disable-gpu", f"--user-data-dir={profile}"]
        chrome = subprocess.Popen(  # noqa: S603
            [CHROME, *flags, "--window-size=1600,900", f"http://127.0.0.1:{server.server_port}/"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert server.finished.wait(TIMEOUT_SECONDS), "Chrome did not finish measuring"
        finally:
            chrome.terminate()
            chrome.wait()
            server.shutdown()
    return server.results


class _PageServer(ThreadingHTTPServer):
    def __init__(self, pages: dict[str, bytes], scripts: dict[str, bytes], options: dict[str, int]):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.scripts = scripts
        self.pages = {
            f"/pages/{number}": html.replace(b"<head>", WATCH_ERRORS, 1) for number, html in enumerate(pages.values())
        }
        self.paths = dict(zip(self.pages, pages, strict=True))
        self.harness = HARNESS.replace("__WORK__", json.dumps(options | {"pages": list(self.pages)})).encode()
        self.finished = threading.Event()
        self.results: dict[str, list[str]] = {}


class _Handler(BaseHTTPRequestHandler):
    server: _PageServer

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/":
            return self._answer(self.server.harness, "text/html")
        if path in self.server.pages:
            return self._answer(self.server.pages[path], "text/html")
        if path in self.server.scripts:
            return self._answer(self.server.scripts[path], "text/javascript")
        found = finders.find(path.removeprefix("/static/")) if path.startswith("/static/") else None
        if found is None:
            return self.send_error(404)
        return self._answer(Path(found).read_bytes(), mimetypes.guess_type(path)[0] or "application/octet-stream")

    def do_POST(self):
        results = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.results = {self.server.paths[path]: found for path, found in results.items()}
        self._answer(b"", "text/plain")
        self.server.finished.set()

    def _answer(self, body: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        pass
