import logging
from unittest.mock import patch

import pytest

from core import archives
from core.archives import DigestArchive

pytestmark = pytest.mark.django_db


class _Archive(DigestArchive):
    FOLDER = "test-archives"
    KIND = "test"
    held: set[str] = set()

    @classmethod
    def is_held(cls, digest: str) -> bool:
        return digest in cls.held


@pytest.fixture
def archive():
    archive = _Archive(b"content")
    archive.store()
    yield archive
    _Archive.held.clear()
    _Archive.delete_unused(archive.digest)


def test_an_archive_stays_while_a_row_holds_it(archive):
    _Archive.held.add(archive.digest)
    _Archive.delete_unused(archive.digest)
    assert _Archive.load(archive.digest).content == b"content"

    _Archive.held.clear()
    _Archive.delete_unused(archive.digest)
    with pytest.raises(FileNotFoundError):
        _Archive.load(archive.digest)


def test_a_failed_deletion_is_logged(archive, caplog):
    with (
        caplog.at_level(logging.ERROR, logger="daiv.core"),
        patch.object(archives.default_storage, "delete", side_effect=OSError("read-only")),
    ):
        _Archive.delete_unused(archive.digest)

    assert f"Could not delete the test archive {archive.digest}" in caplog.text
