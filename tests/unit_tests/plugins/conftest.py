from __future__ import annotations

import tempfile

from django.core.cache import cache
from django.core.files.storage import default_storage

import pytest
from plugins.archives import ArchiveFetcher
from plugins.conf import settings
from plugins.sources import PluginFetcher

from accounts.models import Role
from codebase.conf import settings as codebase_settings
from core.ssrf import PublicResolver
from tests.unit_tests.plugins.fake_platform import FakePlatform
from tests.unit_tests.plugins.git_server import PLATFORM_HOST, GitServer
from tests.unit_tests.plugins.helpers import SKILL, Team, entry, skill
from tests.unit_tests.skills.conftest import other_user

__all__ = ["other_user"]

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
def repository(git_server):
    return git_server.repository("owner/repo")


@pytest.fixture
def git_platform(platform, git_server, monkeypatch):
    """The connected platform, GitLab and GitHub in turn, serving ``git_server``'s repositories at a loopback name
    that only git's own lookup resolves."""
    monkeypatch.setattr(codebase_settings, f"{platform.name}_URL", f"https://{PLATFORM_HOST}:{git_server.port}")
    fake = FakePlatform(git_server, platform)
    monkeypatch.setattr("plugins.platform.RepoClient.create_instance", lambda: fake)
    return fake


@pytest.fixture
def fetches(monkeypatch):
    """The sources of the plugins fetched so far."""
    seen = []
    for fetcher in (PluginFetcher, ArchiveFetcher):

        def counted(self, _fetch=fetcher.fetch):
            seen.append(self.source)
            return _fetch(self)

        monkeypatch.setattr(fetcher, "fetch", counted)
    return seen


@pytest.fixture
def during_fetch(monkeypatch):
    """Runs an action once ``fetcher`` has fetched, before anything is stored."""

    def on_fetch(fetcher, action) -> None:
        fetch = fetcher.fetch

        def fetched(self):
            result = fetch(self)
            action()
            return result

        monkeypatch.setattr(fetcher, "fetch", fetched)

    return on_fetch


@pytest.fixture
def team(admin_user, git_server):
    team = Team(admin_user, git_server.repository("team/marketplace"), git_server.url("team/marketplace"))
    team.publish(entry(), text="Old")
    return team


@pytest.fixture
def formatter(team):
    """The plugin ``formatter``, a folder of the marketplace's repository."""
    team.add()
    return team.install()


@pytest.fixture
def tool(git_server):
    """The repository ``owner/tool``, with an entry's source for it."""
    repository = git_server.repository("owner/tool")
    repository.commit({SKILL: skill("Old")})
    return repository


@pytest.fixture
def tool_url(git_server):
    return {"source": "url", "url": git_server.url("owner/tool")}


@pytest.fixture
def marta(member_user):
    member_user.name = "Marta"
    member_user.save()
    return member_user


@pytest.fixture
def second_admin(django_user_model):
    return django_user_model.objects.create_user(username="admin2", email="admin2@test.com", role=Role.ADMIN)


@pytest.fixture
def limits(monkeypatch):
    """Sets ``PLUGINS_`` settings for one test."""

    def set_limits(**values: int) -> None:
        for name, value in values.items():
            monkeypatch.setattr(settings, name, value)

    return set_limits


@pytest.fixture(autouse=True)
def _clean_stores():
    """The cache and the in-memory storage outlive a test's transaction, and other apps' tests store plugins too."""

    def clean() -> None:
        cache.clear()
        if default_storage.exists("plugins"):
            for name in default_storage.listdir("plugins")[1]:
                default_storage.delete(f"plugins/{name}")

    clean()
    yield
    clean()
