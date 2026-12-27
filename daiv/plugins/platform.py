"""What a plugin's installer may fetch from the connected git platform, and the credential DAIV fetches it with.

A platform source is fetched with a token scoped to its repository when DAIV works on the repository and its installer
can view it. Any other is fetched without credentials, so that a repository the installer cannot read answers like a
missing one.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from django.utils.functional import cached_property

from git import GitCommandError

from codebase.authorization import can_view, catalogued_repo_id
from codebase.clients import RepoClient
from codebase.clients.addresses import PlatformAddresses
from codebase.clients.base import PLATFORM_ERRORS, is_not_found
from codebase.conf import settings as codebase_settings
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


class PlatformAccess(ABC):
    """What one fetch may use of DAIV's access to the connected platform."""

    @cached_property
    def addresses(self) -> PlatformAddresses:
        return PlatformAddresses.connected()

    @abstractmethod
    def repository(self, repo_id: str) -> Repository | None:
        """The repository DAIV may fetch with a token, or ``None`` when it fetches without credentials.

        Raises :class:`PluginRefusedError` when the platform does not answer.
        """

    def _look_up(self, slug: str) -> Repository | None:
        """What the platform has at ``slug`` for DAIV, following a rename.

        Raises :class:`PluginRefusedError` when the platform does not answer.
        """
        try:
            return RepoClient.create_instance().get_repository(slug)
        except PLATFORM_ERRORS as err:
            if is_not_found(err):
                return None
            raise self._no_access(slug, err) from err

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
        except (RuntimeError, *PLATFORM_ERRORS) as err:
            raise self._no_access(repository.slug, err) from err

    def _no_access(self, slug: str, err: Exception) -> PluginRefusedError:
        logger.error("Could not fetch a plugin from %s with DAIV's access to the platform", slug, exc_info=err)
        return PluginRefusedError(Code.PLATFORM_ACCESS, host=self.addresses.web.netloc)


class InstallerAccess(PlatformAccess):
    """What an install may fetch: a token for a catalogued repository its installer can view.

    Args:
        user: Who installs.
    """

    def __init__(self, user: User) -> None:
        self._user = user

    def repository(self, repo_id: str) -> Repository | None:
        slug = catalogued_repo_id(repo_id)
        if slug is None or not can_view(self._user, slug):
            return None
        repository = self._look_up(slug)
        # The platform follows a rename, and the view was checked for the old path only.
        return repository if repository is not None and repository.slug == slug else None


class RefreshAccess(PlatformAccess):
    """What a refresh may fetch an installed source with: a token for the repository recorded at the install, and
    nothing else, whoever the plugin is for.

    Args:
        url: The source's URL.
        recorded: The repository its installs recorded; ``None`` when they used no credentials.
    """

    def __init__(self, url: str, recorded: RecordedRepository | None) -> None:
        self._url = url
        self._recorded = recorded

    def repository(self, repo_id: str) -> Repository | None:
        return self.found

    @cached_property
    def found(self) -> Repository | None:
        """The repository the source leads to now, or ``None`` when DAIV can't read it.

        Raises :class:`PluginRefusedError` when the platform does not answer.
        """
        if self._recorded is None or self._recorded.platform != codebase_settings.CLIENT.value:
            return None
        if (repo_id := self.addresses.repo_id(self._url)) is None:
            return None
        try:
            return self._look_up(repo_id)
        except PluginRefusedError:
            if catalogued_repo_id(repo_id) is None:
                return None
            raise

    @property
    def is_recorded(self) -> bool:
        """Whether the source still leads to the recorded repository, renamed or not."""
        return self.found is not None and self._recorded is not None and str(self.found.pk) == self._recorded.id

    @staticmethod
    def is_viewable(slug: str, user: User | None) -> bool:
        """Whether ``user`` can view the repository ``slug``, or DAIV itself for ``None``."""
        catalogued = catalogued_repo_id(slug)
        return catalogued is not None and (user is None or can_view(user, catalogued))
