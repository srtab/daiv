"""The migrated test database: built once for every worker and run, and put back after each transactional test.

Applying DAIV's migrations takes tens of seconds, and Django's own reset after a ``transaction=True`` test, a flush
that creates every permission again, takes many times longer than copying the migrated database back.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import platform
import sqlite3
from contextlib import closing, contextmanager
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.apps import apps
from django.core.management.commands.migrate import Command as Migrate
from django.core.management.sql import emit_post_migrate_signal
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils.version import get_version

from core import encryption

if TYPE_CHECKING:
    from collections.abc import Generator

    from django.db.migrations.state import StateApps

#: Branches with other migrations each keep their file.
KEPT_FILES = 5
#: Migrations seed rows from the environment: a developer's own API keys must not reach the file.
ENVIRONMENT = {"ANTHROPIC_API_KEY": "anthropic-api-key", "OPENAI_API_KEY": "openai-api-key"}
LOCKED = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def migrate_to(*targets: tuple[str, str]) -> StateApps:
    """Migrate the database forwards or back to ``targets`` and return the models as of then."""
    return MigrationExecutor(connection).migrate(list(targets)).apps


def migrate_to_latest(*app_labels: str) -> None:
    executor = MigrationExecutor(connection)
    executor.migrate([leaf for label in app_labels for leaf in executor.loader.graph.leaf_nodes(label)])


class MigratedDatabase:
    """What ``migrate`` leaves in an empty database, kept in ``folder`` under a digest of the migrations."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._pristine = sqlite3.connect(":memory:", check_same_thread=False)

    @contextmanager
    def loaded_by_migrate(self) -> Generator[None]:
        """``migrate`` on an empty database loads the file, which the first worker to need it makes."""
        migrate = Migrate.handle

        def handle(command: Migrate, *args, **options) -> None:
            if connection.introspection.table_names():
                migrate(command, *args, **options)
                return
            with (self._folder / "lock").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if self._file.exists():
                    self._load()
                else:
                    with (
                        patch.dict(os.environ, ENVIRONMENT, clear=True),
                        patch("django.core.management.commands.migrate.emit_post_migrate_signal"),
                    ):
                        migrate(command, *args, **options)
                    self._save()
            # Its handlers write rows from the current code, which the digest does not cover.
            emit_post_migrate_signal(verbosity=0, interactive=False, db=connection.alias)

        with patch.object(Migrate, "handle", handle):
            yield

    def keep(self) -> None:
        connection.ensure_connection()
        connection.connection.backup(self._pristine)

    @contextmanager
    def restored_after_transactional_tests(self) -> Generator[None]:
        """Each ``transaction=True`` test leaves the database as ``keep`` found it, seeded rows included."""
        with patch.object(TransactionTestCase, "_fixture_teardown", lambda _case: self._restore()):
            yield

    def migrate_from_empty(self, *targets: tuple[str, str]) -> StateApps:
        """Empty the database, apply ``targets`` and what they depend on, and return the models as of then.

        Much faster than migrating the whole database back: only what ``targets`` need is applied.
        """
        with closing(sqlite3.connect(":memory:")) as empty:
            empty.backup(connection.connection)
        return migrate_to(*targets)

    def _restore(self) -> None:
        attempts = 0

        def give_up_when_locked(status: int, _remaining: int, _total: int) -> None:
            nonlocal attempts
            attempts += 1
            if status in LOCKED and attempts > 40:
                raise sqlite3.OperationalError("A thread the test left behind holds a transaction open")

        connection.ensure_connection()
        self._pristine.backup(connection.connection, progress=give_up_when_locked, sleep=0.05)

    def _load(self) -> None:
        connection.ensure_connection()
        with closing(sqlite3.connect(self._file)) as saved:
            saved.backup(connection.connection)

    def _save(self) -> None:
        unfinished = self._file.with_suffix(".tmp")
        unfinished.unlink(missing_ok=True)
        with closing(sqlite3.connect(unfinished)) as saved:
            connection.connection.backup(saved)
        unfinished.replace(self._file)
        by_age = sorted(self._folder.glob("*.sqlite3"), key=lambda path: path.stat().st_mtime, reverse=True)
        for old in by_age[KEPT_FILES:]:
            old.unlink()

    @cached_property
    def _file(self) -> Path:
        digest = hashlib.sha256(f"{platform.python_version()} {get_version()} {sqlite3.sqlite_version}".encode())
        # Migrations encrypt the API keys they seed.
        digest.update(encryption.get_encryption_key())
        folders = [Path(app.path) / "migrations" for app in apps.get_app_configs()]
        migrations = sorted(path for folder in folders for path in folder.glob("*.py"))
        for path in [Path(__file__), Path(encryption.__file__), *migrations]:
            digest.update(f"{path.name}\0".encode() + path.read_bytes())
        return self._folder / f"{digest.hexdigest()[:32]}.sqlite3"
