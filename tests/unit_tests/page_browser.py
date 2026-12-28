"""Show rendered pages to a real Chrome at phone width, and read back what does not fit.

Chrome opens one harness page, which loads each page in a phone-sized frame, measures it and posts what it found. That
needs nothing but a Chrome on the ``PATH``, so there is no driver to install or to keep in step with it. Chrome reaches
no other host: the caller hands over the files a page takes from one, so a page shows the same wherever this runs.
"""

from __future__ import annotations

import json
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
OFFLINE = "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"
CONTENT_TYPES = {
    ".css": "text/css",
    ".js": "text/javascript",
    ".json": "application/json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
}
WATCH_ERRORS = (
    b"<head><script>window.scriptErrors = [];"
    b"addEventListener('error', ({ message, target }) => {"
    b" if (message) scriptErrors.push(`raises ${message}`);"
    b" else if (target.tagName === 'SCRIPT') scriptErrors.push(`could not load ${target.getAttribute('src')}`);"
    b"}, true);"
    b"addEventListener('unhandledrejection', (event) => scriptErrors.push(`raises ${event.reason}`));</script>"
)


def measure(
    pages: dict[str, bytes], files: dict[str, bytes] | None = None, *, width: int, height: int = 740, frames: int = 6
) -> dict[str, list[str]]:
    """What is wrong with each of ``pages``, HTML by name, in a window ``width`` pixels wide.

    ``files`` are the ones a page loads that are no static file, by path, or by ``https`` URL from another host.
    """
    assert CHROME is not None
    server = _PageServer(pages, files or {}, {"width": width, "height": height, "frames": frames})
    with server, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        flags = ["--headless=new", "--no-sandbox", "--no-first-run", "--disable-gpu", OFFLINE]
        chrome = subprocess.Popen(  # noqa: S603
            [
                CHROME,
                *flags,
                f"--user-data-dir={profile}",
                "--window-size=1600,900",
                f"http://127.0.0.1:{server.server_port}/",
            ],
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
    def __init__(self, pages: dict[str, bytes], files: dict[str, bytes], options: dict[str, int]):
        super().__init__(("127.0.0.1", 0), _Handler)
        local = {url: url.removeprefix("https:/") for url in files}
        self.files = {local[url]: body for url, body in files.items()}
        self.pages = {}
        for number, html in enumerate(pages.values()):
            for url, path in local.items():
                html = html.replace(f'"{url}"'.encode(), f'"{path}"'.encode())
            self.pages[f"/pages/{number}"] = html.replace(b"<head>", WATCH_ERRORS, 1)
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
        found = finders.find(path.removeprefix("/static/")) if path.startswith("/static/") else None
        body = Path(found).read_bytes() if found else self.server.files.get(path)
        if body is None:
            return self.send_error(404)
        # The other paths are views that answer with a script.
        return self._answer(body, CONTENT_TYPES.get(Path(path).suffix, "text/javascript"))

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
