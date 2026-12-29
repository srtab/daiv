"""Serving files DAIV didn't write: the type each is told to be, and the headers that keep it out of DAIV's origin.

Every policy sandboxes the response into an origin of its own, and ``nosniff`` holds the browser to the type the file
extension gives. ``ARTIFACT_HEADERS`` lets a report the agent wrote run its scripts there; ``InertFileResponse``
lets a file run nothing and load nothing.
"""

from __future__ import annotations

import mimetypes
from pathlib import PurePosixPath

from django.http import HttpResponse
from django.utils.http import content_disposition_header

DEFAULT_CONTENT_TYPE = "application/octet-stream"
IMAGE_CONTENT_TYPES = frozenset({"image/svg+xml", "image/png", "image/jpeg", "image/gif", "image/webp"})

_CONTENT_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".xml": "application/xml",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}

ARTIFACT_SANDBOX = "allow-scripts allow-popups"
_SHARED_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "private, no-store",
}
# connect-src 'none' stops fetch/XHR/WebSocket, but https: scripts, styles and fonts still load, so a report can
# reach third-party hosts.
ARTIFACT_HEADERS = {
    "Content-Security-Policy": (
        f"sandbox {ARTIFACT_SANDBOX}; default-src 'none'; script-src 'unsafe-inline' https:; "
        "style-src 'unsafe-inline' https:; img-src data: blob:; font-src data: https:; "
        "media-src data: blob:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
    ),
    **_SHARED_HEADERS,
}
INERT_FILE_HEADERS = {
    "Content-Security-Policy": (
        "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'; "
        "frame-ancestors 'self'"
    ),
    **_SHARED_HEADERS,
}


def guess_content_type(filename: str) -> str:
    ext = PurePosixPath(filename).suffix.lower()
    if ext in _CONTENT_TYPES:
        return _CONTENT_TYPES[ext]
    guessed, encoding = mimetypes.guess_type(filename)
    # ``report.html.gz`` guesses ``text/html`` with a gzip encoding; its bytes are gzip, not HTML.
    return DEFAULT_CONTENT_TYPE if encoding or not guessed else guessed


class InertFileResponse(HttpResponse):
    """File ``path`` as it is, with ``INERT_FILE_HEADERS``: an image inline, any other as a download."""

    def __init__(self, content: bytes, path: str) -> None:
        content_type = guess_content_type(path)
        disposition = content_disposition_header(
            as_attachment=content_type not in IMAGE_CONTENT_TYPES, filename=PurePosixPath(path).name
        )
        super().__init__(
            content,
            content_type=f"{content_type}; charset=utf-8" if content_type.startswith("text/") else content_type,
            headers={**INERT_FILE_HEADERS, "Content-Disposition": disposition},
        )
