from __future__ import annotations

import io
import tarfile

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

from plugins.sources import PluginFile
from plugins.storage import PluginArchive

FILES = {"b.sh": PluginFile(b"run", executable=True), "a.md": PluginFile("é".encode(), executable=False)}


def test_the_same_files_make_the_same_archive_in_any_order():
    assert PluginArchive.build(FILES).content == PluginArchive.build(dict(reversed(FILES.items()))).content
    changed = FILES | {"b.sh": PluginFile(b"run", executable=False)}
    assert PluginArchive.build(changed).digest != PluginArchive.build(FILES).digest


def test_keeps_contents_and_modes():
    with tarfile.open(fileobj=io.BytesIO(PluginArchive.build(FILES).content)) as tar:
        assert [(member.name, member.mode, tar.extractfile(member).read()) for member in tar] == [
            ("a.md", 0o644, "é".encode()),
            ("b.sh", 0o755, b"run"),
        ]


def test_stores_one_archive_per_content():
    archive = PluginArchive.build(FILES)
    archive.store()
    archive.store()
    assert default_storage.listdir("plugins")[1] == [archive.digest]
    assert default_storage.open(archive.key(archive.digest)).read() == archive.content


def test_replaces_an_archive_whose_write_was_cut_short():
    archive = PluginArchive.build(FILES)
    default_storage.save(archive.key(archive.digest), ContentFile(archive.content[:100]))
    archive.store()
    assert default_storage.open(archive.key(archive.digest)).read() == archive.content
