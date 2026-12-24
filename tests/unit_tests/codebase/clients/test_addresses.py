from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

import pytest

from codebase.base import GitPlatform
from codebase.clients.addresses import PlatformAddress, PlatformAddresses
from codebase.conf import settings
from codebase.models import RepositoryCatalog


def catalog(slug: str, html_url: str, **fields) -> None:
    fields = {"provider": "gitlab", "synced_at": timezone.now()} | fields
    RepositoryCatalog.objects.create(slug=slug, name=slug, default_branch="main", html_url=html_url, **fields)


@pytest.fixture
def connect(monkeypatch):
    """Connects a platform at the address its ``CODEBASE_`` URL setting names."""

    def connect(client: GitPlatform, url: str | None) -> None:
        monkeypatch.setattr(settings, "CLIENT", client)
        monkeypatch.setattr(settings, f"{client.name}_URL", url)

    return connect


class TestRepoId:
    ADDRESS = PlatformAddress.of("https://git.example.com:8443/code/")

    @pytest.mark.parametrize(
        ("url", "repo_id"),
        [
            ("https://git.example.com:8443/code/group/repo.git", "group/repo"),
            ("https://GIT.example.com:8443/code/group/repo/", "group/repo"),
            ("https://git.example.com/code/group/repo.git", None),
            ("http://git.example.com:8443/code/group/repo.git", None),
            ("https://git.example.com:8443/group/repo.git", None),
            ("ssh://git@git.example.com:2222/group/repo.git", "group/repo"),
            ("git@git.example.com:group/repo.git", "group/repo"),
            ("git@git.example.com:../repo.git", None),
        ],
    )
    def test_the_same_origin_must_match_scheme_host_and_port_but_ssh_only_the_host(self, url, repo_id):
        assert self.ADDRESS.repo_id(url, same_origin=True) == repo_id

    @pytest.mark.parametrize(
        ("url", "repo_id"),
        [("http://[2001:db8::10]/group/repo.git", "group/repo"), ("ext::http://[2001:db8::10]/group/repo.git", None)],
    )
    def test_an_ipv6_host_is_not_a_transport_helper(self, url, repo_id):
        assert PlatformAddress.of("http://[2001:db8::10]").repo_id(url, same_origin=True) == repo_id

    def test_a_default_port_is_the_same_origin_as_none(self):
        address = PlatformAddress.of("https://git.example.com")
        assert address.repo_id("https://git.example.com:443/group/repo", same_origin=True) == "group/repo"


@pytest.mark.django_db
class TestConnected:
    def test_the_web_address_is_the_catalogs_and_both_match(self, connect):
        connect(GitPlatform.GITLAB, "http://gitlab:8080")
        catalog("group/repo", "https://git.example.com/code/group/repo")
        addresses = PlatformAddresses.connected()
        assert addresses.web == PlatformAddress("https", "git.example.com", "/code/")
        assert addresses.configured == PlatformAddress("http", "gitlab:8080")
        assert addresses.repo_id("https://git.example.com/code/a/b.git") == "a/b"
        assert addresses.repo_id("http://gitlab:8080/a/b.git") == "a/b"
        assert addresses.repo_id("https://github.com/a/b.git") is None

    def test_it_is_the_last_synced_one_of_the_connected_platform(self, connect):
        connect(GitPlatform.GITLAB, "http://gitlab")
        catalog("a/old", "https://old.example.com/a/old", synced_at=timezone.now() - timedelta(days=1))
        catalog("a/new", "https://new.example.com/a/new")
        catalog("a/hub", "https://github.com/a/hub", provider="github", synced_at=timezone.now() + timedelta(days=1))
        assert PlatformAddresses.connected().web.netloc == "new.example.com"

    @pytest.mark.parametrize(
        ("client", "url", "address"),
        [
            (GitPlatform.GITLAB, None, "https://gitlab.com/a/b.git"),
            (GitPlatform.GITLAB, "https://git.example.com/code/", "https://git.example.com/code/a/b.git"),
            (GitPlatform.GITHUB, None, "https://github.com/a/b.git"),
            (GitPlatform.GITHUB, "https://api.github.com", "https://github.com/a/b.git"),
            (GitPlatform.GITHUB, "https://api.acme.ghe.com", "https://acme.ghe.com/a/b.git"),
            (GitPlatform.GITHUB, "https://github.example.com/api/v3", "https://github.example.com/a/b.git"),
        ],
    )
    def test_an_empty_catalog_leaves_the_configured_address(self, connect, client, url, address):
        connect(client, url)
        addresses = PlatformAddresses.connected()
        assert addresses.web == addresses.configured
        assert addresses.configured.url("a/b") == address
