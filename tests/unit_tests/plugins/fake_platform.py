"""A platform client over the test git server: it mints a known token for one repository at a time."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils import timezone

from allauth.socialaccount.models import SocialAccount
from gitlab.exceptions import GitlabGetError

from codebase.base import GitPlatform, RepoAccessLevel, Repository
from codebase.clients.base import GitAuthEnv
from codebase.models import RepositoryAccess, RepositoryCatalog
from tests.unit_tests.plugins.git_server import PLATFORM_HOST

if TYPE_CHECKING:
    from tests.unit_tests.plugins.git_server import GitServer
    from tests.unit_tests.plugins.git_server import Repository as ServedRepository

TOKEN = "glpat-scoped-s3cret"  # noqa: S105


class FakePlatform:
    """``mints`` holds each repository a token was asked for, with ``scoped_only``. ``mint_error`` fails the mint,
    ``lookup_error`` the repository's lookup, and ``renamed`` maps an old path to the one the platform answers with."""

    def __init__(self, server: GitServer, platform: GitPlatform) -> None:
        self.server = server
        self.platform = platform
        self.token = TOKEN
        self.mints: list[tuple[str, bool]] = []
        self.mint_error: Exception | None = None
        self.lookup_error: Exception | None = None
        self.renamed: dict[str, str] = {}
        self._ids: dict[str, int] = {}

    def url(self, slug: str) -> str:
        return self.server.url(slug, PLATFORM_HOST)

    def private_repository(self, slug: str, *, catalogued: bool = True) -> ServedRepository:
        served = self.server.repository(slug)
        self.server.tokens[slug] = TOKEN
        self._ids[slug] = 700 + len(self._ids)
        if catalogued:
            self.catalog(slug)
        return served

    def catalog(self, slug: str, web: str = "") -> None:
        RepositoryCatalog.objects.create(
            provider=self.platform.value,
            slug=slug,
            name=slug,
            default_branch="main",
            html_url=f"{web or self.url(slug).removesuffix(f'/{slug}.git')}/{slug}",
            synced_at=timezone.now(),
        )

    def grant(self, user, slug: str) -> None:
        """Link ``user`` to the platform and let their account read ``slug``."""
        account, _ = SocialAccount.objects.get_or_create(
            user=user, provider=self.platform.value, defaults={"uid": str(user.pk)}
        )
        RepositoryAccess.objects.create(
            provider=self.platform.value,
            uid=account.uid,
            username="u",
            repo_id=slug,
            access_level=RepoAccessLevel.READ,
            synced_at=timezone.now(),
        )

    def get_repository(self, slug: str) -> Repository:
        if self.lookup_error:
            raise self.lookup_error
        slug = self.renamed.get(slug, slug)
        if slug not in self._ids:
            raise GitlabGetError("404 Project Not Found", response_code=404)
        return Repository(
            pk=self._ids[slug],
            slug=slug,
            name=slug,
            clone_url=self.url(slug),
            html_url=self.url(slug).removesuffix(".git"),
            default_branch="main",
            git_platform=self.platform,
        )

    def with_git_auth(self, repository, operation, *, scoped_only=False):
        self.mints.append((repository.slug, scoped_only))
        if self.mint_error:
            raise self.mint_error
        return operation(GitAuthEnv.for_token(repository.clone_url, self.token))
