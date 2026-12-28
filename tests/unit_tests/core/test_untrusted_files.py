import pytest

from core.untrusted_files import ARTIFACT_HEADERS, INERT_FILE_HEADERS, guess_content_type


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("report.html", "text/html"),
        ("REPORT.HTM", "text/html"),
        ("findings.md", "text/markdown"),
        ("notes.markdown", "text/markdown"),
        ("data.csv", "text/csv"),
        ("data.json", "application/json"),
        ("chart.svg", "image/svg+xml"),
        ("chart.png", "image/png"),
        ("out.log", "text/plain"),
        ("archive.tar.gz", "application/octet-stream"),
        ("report.html.gz", "application/octet-stream"),
        ("chart.svgz", "application/octet-stream"),
        ("mystery.bin", "application/octet-stream"),
        ("noext", "application/octet-stream"),
    ],
)
def test_guess_content_type(filename, expected):
    assert guess_content_type(filename) == expected


def test_an_artifact_may_run_its_scripts_and_an_inert_file_may_run_and_load_nothing():
    """Word for word: any other word here opens something."""
    shared = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
    shared["Cache-Control"] = "private, no-store"

    assert (
        shared
        | {
            "Content-Security-Policy": (
                "sandbox allow-scripts allow-popups; default-src 'none'; script-src 'unsafe-inline' https:; "
                "style-src 'unsafe-inline' https:; img-src data: blob:; font-src data: https:; media-src data: blob:; "
                "connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
            )
        }
        == ARTIFACT_HEADERS
    )
    assert (
        shared
        | {
            "Content-Security-Policy": (
                "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; "
                "base-uri 'none'; frame-ancestors 'self'"
            )
        }
        == INERT_FILE_HEADERS
    )
