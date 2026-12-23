"""What a plugin's installer may fetch from the connected git platform, and the credential DAIV fetches it with.

A platform source is fetched with a token scoped to its repository when DAIV works on the repository and its installer
can view it. Any other is fetched without credentials, so that a repository the installer cannot read answers like a
missing one.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from django.utils.functional import cached_property

from git import GitCommandError

from codebase.authorization import can_view, catalogued_repo_id
from codebase.clients import RepoClient
from codebase.clients.addresses import PlatformAddresses
from codebase.clients.base import PLATFORM_ERRORS, is_not_found
from codebase.exceptions import CloneCredentialUnavailableError
from codebase.models import PlatformType
from codebase.utils import is_git_auth_error_text
from plugins.reasons import Code, PluginRefusedError

if TYPE_CHECKING:
    from collections.abc import Callable

    from accounts.models import User
    from codebase.base import Repository
    from codebase.clients.base import GitAuthEnv

logger = logging.getLogger("daiv.plugins")


@dataclass(frozen=True)
class RecordedRepository:
    """The platform repository a plugin was fetched from with DAIV's access. Its id tells a renamed repository from
    another one at the same path."""

    platform: str
    id: str
    path: str

    @classmethod
    def of(cls, repository: Repository) -> RecordedRepository:
        return cls(repository.git_platform.value, str(repository.pk), repository.slug)

    @property
    def platform_label(self) -> str:
        return str(PlatformType(self.platform).label)

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


class _OperationFailedError(Exception):
    """Carries a failure of the worker itself past the handling of the platform's."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


class PlatformAccess:
    """One installer's access to the connected platform.

    Args:
        user: Who installs.
    """

    def __init__(self, user: User) -> None:
        self._user = user

    @cached_property
    def addresses(self) -> PlatformAddresses:
        return PlatformAddresses.connected()

    def repository(self, repo_id: str) -> Repository | None:
        """The repository DAIV may fetch with a token for the installer, or ``None`` when it fetches without
        credentials: it is outside the catalog, the installer cannot view it, or it is gone.

        Raises :class:`PluginRefusedError` when the platform does not answer.
        """
        slug = catalogued_repo_id(repo_id)
        if slug is None or not can_view(self._user, slug):
            return None
        try:
            repository = RepoClient.create_instance().get_repository(slug)
        except PLATFORM_ERRORS as err:
            if is_not_found(err):
                return None
            raise self._no_access(slug, err) from err
        # The platform follows a rename, and the view was checked for the old path only.
        return repository if repository.slug == slug else None

    def with_token[T](self, repository: Repository, operation: Callable[[GitAuthEnv | None], T]) -> T:
        """Run ``operation`` with a token for ``repository`` alone.

        Raises :class:`PluginRefusedError` when DAIV cannot mint one, or the platform keeps refusing it.
        """

        def guarded(auth: GitAuthEnv | None) -> T:
            try:
                return operation(auth)
            except (OSError, RuntimeError) as err:
                raise _OperationFailedError(err) from err

        try:
            return RepoClient.create_instance().with_git_auth(repository, guarded, scoped_only=True)
        except _OperationFailedError as failed:
            raise failed.error from None
        except GitCommandError as err:
            if not is_git_auth_error_text(str(err)):
                raise
            raise self._no_access(repository.slug, err) from err
        except (CloneCredentialUnavailableError, RuntimeError, *PLATFORM_ERRORS) as err:
            raise self._no_access(repository.slug, err) from err

    def _no_access(self, slug: str, err: Exception) -> PluginRefusedError:
        logger.error("Could not fetch a plugin from %s with DAIV's access to the platform", slug, exc_info=err)
        return PluginRefusedError(Code.PLATFORM_ACCESS, host=self.addresses.web.netloc)
