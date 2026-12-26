"""Where the connected git platform serves repositories, and which repository a URL names there."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Self
from urllib.parse import urlparse

from codebase.base import GitPlatform
from codebase.conf import settings


@dataclass(frozen=True)
class PlatformAddress:
    """One address of the platform: repositories are under ``path_prefix``, ``/`` unless it is served in a subpath."""

    scheme: str
    netloc: str
    path_prefix: str = "/"

    DEFAULT_PORTS: ClassVar[dict[str, int]] = {"http": 80, "https": 443}
    SSH_SCHEMES: ClassVar[tuple[str, ...]] = ("ssh", "git+ssh", "ssh+git")

    @classmethod
    def of(cls, base_url: str) -> Self:
        parsed = urlparse(base_url)
        return cls(parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], f"{parsed.path.rstrip('/')}/")

    @classmethod
    def of_repository(cls, url: str, slug: str) -> Self:
        """The address of ``url``, the page or clone URL of the repository ``slug``."""
        parsed = urlparse(url)
        path = parsed.path.removesuffix(".git")
        prefix = path.removesuffix(slug) if path.endswith(slug) else "/"
        return cls(parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], prefix)

    @property
    def host(self) -> str:
        return (urlparse(f"//{self.netloc}").hostname or "").lower()

    def url(self, repo_id: str) -> str:
        """The clone URL of ``repo_id`` at this address."""
        return f"{self.scheme}://{self.netloc}{self.path_prefix}{repo_id}.git"

    def repo_id(self, url: str, *, same_origin: bool = False) -> str | None:
        """The path of the repository ``url`` names here, or ``None`` when it is on another host, or its scheme is
        other than HTTP(S) and SSH.

        Args:
            url: An absolute or scp-style URL.
            same_origin: Whether an HTTP(S) URL must also have this address's scheme and port.
        """
        if "::" in url.partition("://")[0]:
            return None
        if "://" not in url:
            head, sep, tail = url.partition(":")
            if not sep or not head or "/" in head or head.rsplit("@", 1)[-1].lower() != self.host:
                return None
            return self._path(tail)
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if (parsed.hostname or "").lower() != self.host:
            return None
        if scheme in self.SSH_SCHEMES:
            return self._path(parsed.path)
        if scheme not in self.DEFAULT_PORTS or not parsed.path.startswith(self.path_prefix):
            return None
        if same_origin and (scheme, parsed.port or self.DEFAULT_PORTS[scheme]) != (self.scheme, self._port):
            return None
        return self._path(parsed.path[len(self.path_prefix) :])

    @property
    def _port(self) -> int | None:
        return urlparse(f"//{self.netloc}").port or self.DEFAULT_PORTS.get(self.scheme)

    @staticmethod
    def _path(path: str) -> str | None:
        repo_id = path.strip("/").removesuffix(".git").strip("/")
        return None if not repo_id or ".." in repo_id.split("/") else repo_id


@dataclass(frozen=True)
class PlatformAddresses:
    """The connected platform's addresses: ``web``, where people open it, and ``configured``, where DAIV reaches it.
    They differ when DAIV reaches the platform at an internal address."""

    web: PlatformAddress
    configured: PlatformAddress

    @classmethod
    def connected(cls) -> Self:
        """The web address is the one the platform gave for a repository in the catalog."""
        from codebase.models import RepositoryCatalog

        configured = cls._configured()
        row = (
            RepositoryCatalog.objects
            .filter(provider=settings.CLIENT.value)
            .exclude(html_url="")
            .order_by("-synced_at")
            .values_list("html_url", "slug")
            .first()
        )
        web = PlatformAddress.of_repository(*row) if row else configured
        return cls(web if web.host else configured, configured)

    @staticmethod
    def _configured() -> PlatformAddress:
        if settings.CLIENT == GitPlatform.GITLAB:
            return PlatformAddress.of(str(settings.GITLAB_URL or "https://gitlab.com"))
        address = PlatformAddress.of(str(settings.GITHUB_URL or "https://github.com"))
        netloc = address.netloc
        # GITHUB_URL may name the API: GitHub.com and GHE.com serve repositories on its host without ``api.``.
        if address.host == "api.github.com" or address.host.endswith(".ghe.com"):
            netloc = netloc.removeprefix("api.")
        return PlatformAddress(address.scheme, netloc)

    def repo_id(self, url: str) -> str | None:
        """The path of the repository ``url`` names on the platform, at either address, or ``None`` elsewhere: another
        host, or an HTTP(S) URL with another scheme or port."""
        for address in (self.web, self.configured):
            if repo_id := address.repo_id(url, same_origin=True):
                return repo_id
        return None
