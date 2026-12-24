from __future__ import annotations

import tempfile

from django.core.cache import cache
from django.core.files.storage import default_storage

import pytest
from plugins.conf import settings

from core.ssrf import PublicResolver
from tests.unit_tests.plugins.git_server import GitServer

PROXY_VARIABLES = ("http_proxy", "https_proxy", "no_proxy", "all_proxy")


@pytest.fixture
def work_root(tmp_path, monkeypatch):
    """Where fetches make their work folders; a test finds here what one left behind."""
    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


@pytest.fixture
def git_server(tmp_path, work_root, monkeypatch):
    """A git server the fetcher reaches as a vetted public host."""
    server = GitServer(tmp_path)
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("GIT_SSL_CAINFO", str(server.ca_file))
    monkeypatch.setattr(PublicResolver, "resolve", classmethod(lambda cls, host, timeout=None: ["127.0.0.1"]))
    yield server
    server.close()


@pytest.fixture
def limits(monkeypatch):
    """Sets ``PLUGINS_`` settings for one test."""

    def set_limits(**values: int) -> None:
        for name, value in values.items():
            monkeypatch.setattr(settings, name, value)

    return set_limits


@pytest.fixture(autouse=True)
def _clean_stores():
    """The cache and the in-memory storage outlive a test's transaction."""
    yield
    cache.clear()
    if default_storage.exists("plugins"):
        for name in default_storage.listdir("plugins")[1]:
            default_storage.delete(f"plugins/{name}")
