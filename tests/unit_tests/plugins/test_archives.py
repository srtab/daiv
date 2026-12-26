from __future__ import annotations

import bz2
import gzip
import hashlib
import io
import logging
import lzma
import stat
import struct
import tarfile
import tracemalloc
import zipfile
from compression import zstd
from unittest.mock import patch

from django.tasks.base import Task

import pytest
from plugins.archives import ArchiveFetcher, ArchiveReader
from plugins.models import Plugin
from plugins.reasons import Code, PluginRefusedError
from plugins.services import FetchStatus, PluginService
from plugins.sources import ArchiveSource

from codebase.conf import settings as codebase_settings
from tests.unit_tests.plugins.helpers import plugin_json, refused_code, skill

PUBLIC = "93.184.215.14"
URL = "https://files.example.com/repo.tar.gz"
FILES = {name: content.encode() for name, content in (plugin_json() | {"skills/a/SKILL.md": skill()}).items()}


def entry(name: str, type_: bytes = tarfile.REGTYPE, content: bytes = b"", **fields) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.type = type_
    info.size = len(content)
    for field, value in fields.items():
        setattr(info, field, value)
    return info, content


def tar(*entries: tuple[tarfile.TarInfo, bytes], files=None) -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for info, content in (*(entry(name, content=content) for name, content in (files or {}).items()), *entries):
            archive.addfile(info, io.BytesIO(content))
    return stream.getvalue()


def zipped(files=FILES, modes=None, method: int = zipfile.ZIP_DEFLATED) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", method) as archive:
        for name, content in files.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = method
            info.external_attr = (modes or {}).get(name, stat.S_IFREG | 0o644) << 16
            archive.writestr(info, content)
    return stream.getvalue()


def patched_zip(files=FILES, *, version=None, flags=None, name=None, size=None) -> bytes:
    """A zip whose first directory record holds these values instead of its own."""
    data = bytearray(zipped(files))
    record = data.index(b"PK\x01\x02")
    for offset, layout, value in ((6, "<H", version), (8, "<H", flags), (24, "<L", size)):
        if value is not None:
            struct.pack_into(layout, data, record + offset, value)
    if name is not None:
        data[record + 46 : record + 46 + len(name)] = name
    return bytes(data)


class TestReader:
    @pytest.mark.parametrize(
        "archive",
        [
            tar(files=FILES),
            gzip.compress(tar(files=FILES)),
            bz2.compress(tar(files=FILES)),
            lzma.compress(tar(files=FILES)),
            zstd.compress(tar(files=FILES)),
            zipped(),
        ],
        ids=["tar", "gz", "bz2", "xz", "zst", "zip"],
    )
    def test_reads_a_tar_compressed_or_not_and_a_zip(self, archive):
        root, files = ArchiveReader(archive).read()
        assert root == ""
        assert {path: file.content for path, file in files.items()} == FILES

    def test_a_single_top_folder_is_the_root_and_anything_beside_it_makes_the_archive_the_root(self):
        wrapped = {f"repo-main/{name}": content for name, content in FILES.items()}
        assert ArchiveReader(tar(files=wrapped)).read() == ("repo-main", ArchiveReader(tar(files=FILES)).read()[1])
        root, files = ArchiveReader(tar(entry("empty", tarfile.DIRTYPE), files=wrapped)).read()
        assert root == ""
        assert set(files) == set(wrapped)

    @pytest.mark.parametrize(
        ("path", "root"),
        [
            ("skills/a/SKILL.md", ""),
            ("skills/commands/SKILL.md", ""),
            ("commands/a.md", ""),
            (".claude-plugin/plugin.json", ""),
            ("skills/skills/a/SKILL.md", "skills"),
            ("commands/.claude-plugin/plugin.json", "commands"),
        ],
    )
    def test_a_folder_plugins_keep_at_their_root_is_not_the_root(self, path, root):
        found, files = ArchiveReader(tar(files={path: b""})).read()
        assert (found, set(files)) == (root, {path.removeprefix(f"{root}/") if root else path})

    @pytest.mark.parametrize("padding", [b"", bytes(8)])
    @pytest.mark.parametrize("cut", [1024, 1536])
    def test_reads_every_stream_of_an_xz(self, cut, padding):
        data = tar(files=FILES)
        archive = lzma.compress(data[:cut]) + padding + lzma.compress(data[cut:]) + padding
        assert {path: file.content for path, file in ArchiveReader(archive).read()[1].items()} == FILES

    def test_a_tar_of_a_folders_content_starts_its_paths_with_a_dot(self):
        dotted = tar(entry("./", tarfile.DIRTYPE), files={f"./{name}": content for name, content in FILES.items()})
        root, files = ArchiveReader(dotted).read()
        assert (root, set(files)) == ("", set(FILES))

    @pytest.mark.parametrize("make", ["tar", "zip"])
    def test_keeps_who_may_run_a_file_and_stores_a_link_as_what_it_leads_to(self, make):
        if make == "tar":
            archive = tar(
                entry("p/a", content=b"a", mode=0o755),
                entry("p/b/link", tarfile.SYMTYPE, linkname="../a"),
                entry("p/hard", tarfile.LNKTYPE, linkname="p/a"),
            )
        else:
            files = {"p/a": b"a", "p/b/link": b"../a", "p/hard": b"a"}
            executable = stat.S_IFREG | 0o755
            archive = zipped(files, {"p/a": executable, "p/b/link": stat.S_IFLNK | 0o777, "p/hard": executable})
        _, files = ArchiveReader(archive).read()
        assert {path: (file.content, file.executable) for path, file in files.items()} == {
            "a": (b"a", True),
            "b/link": (b"a", True),
            "hard": (b"a", True),
        }

    @pytest.mark.parametrize(
        "archive",
        [
            tar(entry("../x")),
            tar(entry("p/../../x")),
            tar(entry("/etc/x")),
            tar(entry("/etc", tarfile.DIRTYPE)),
            tar(entry("p/link", tarfile.SYMTYPE, linkname="/etc/passwd")),
            tar(entry("p/link", tarfile.SYMTYPE, linkname="../../x")),
            tar(entry("p/link", tarfile.SYMTYPE, linkname="../q"), entry("p/a")),
            tar(entry("p/hard", tarfile.LNKTYPE, linkname="/etc/passwd")),
            tar(entry("p/null", tarfile.CHRTYPE)),
            tar(entry("p/pipe", tarfile.FIFOTYPE)),
            tar(entry("p/a"), entry("p/a")),
            tar(entry("p/a"), entry("p/a/b")),
            tar(entry("p/.git/config")),
            zipped({"../x": b""}),
            zipped({"/etc/x": b""}),
            zipped({"link": b"/etc/passwd"}, {"link": stat.S_IFLNK | 0o777}),
            zipped({"null": b""}, {"null": stat.S_IFCHR | 0o644}),
        ],
    )
    def test_refuses_what_leads_outside_or_is_no_file(self, archive):
        assert refused_code(ArchiveReader(archive).read) == Code.UNSAFE_FILES

    @pytest.mark.parametrize(
        "data",
        [
            b"<!DOCTYPE html><p>Sign in</p>",
            b"<p>" * 1000,
            b"",
            gzip.compress(b"<p>" * 1000),
            gzip.compress(tar(files=FILES))[:-20],
            lzma.compress(tar(files=FILES))[:200],
            lzma.compress(tar(files=FILES)) + b"trailing",
            zipped()[:-30],
            zipped(method=zipfile.ZIP_LZMA),
            zipped(method=zipfile.ZIP_BZIP2),
            zipped(method=zipfile.ZIP_ZSTANDARD),
            patched_zip(version=99),
            patched_zip(flags=0x20),
            patched_zip({"\u00e9": b""}, name=b"\xff\xff"),
            tar(entry("a", pax_headers={"GNU.sparse.map": "a,b"})),
        ],
    )
    def test_refuses_anything_else(self, data):
        assert refused_code(ArchiveReader(data).read) == Code.UNSUPPORTED_SOURCE

    @pytest.mark.parametrize("make", [lambda files: tar(files=files), zipped], ids=["tar", "zip"])
    def test_refuses_too_many_or_too_large_files(self, limits, make):
        limits(MAX_BYTES=1000, MAX_FILES=3)
        assert len(ArchiveReader(make({"a": b"x" * 1000, "b": b"", "c": b""})).read()[1]) == 3
        assert refused_code(ArchiveReader(make({"a": b"x" * 600, "b": b"x" * 600})).read) == Code.TOO_LARGE
        assert refused_code(ArchiveReader(make(dict.fromkeys("abcd", b""))).read) == Code.TOO_LARGE

    @pytest.mark.parametrize("module", [gzip, bz2, lzma, zstd])
    def test_stops_unpacking_a_small_file_that_grows_without_end(self, limits, module):
        limits(MAX_BYTES=1000, MAX_FILES=3)
        assert refused_code(ArchiveReader(module.compress(bytes(50_000_000))).read) == Code.TOO_LARGE

    def test_the_streams_of_an_xz_share_one_limit(self, limits):
        limits(MAX_BYTES=1000, MAX_FILES=3)
        assert refused_code(ArchiveReader(lzma.compress(bytes(10_000)) * 2).read) == Code.TOO_LARGE

    def test_unpacks_no_more_of_a_zip_entry_than_it_declares(self):
        archive = patched_zip({"a": bytes(50_000_000)}, size=10)
        tracemalloc.start()
        try:
            assert refused_code(ArchiveReader(archive).read) == Code.UNSUPPORTED_SOURCE
            assert tracemalloc.get_traced_memory()[1] < 5_000_000
        finally:
            tracemalloc.stop()

    @pytest.mark.parametrize("make", [lambda files: tar(files=files), zipped], ids=["tar", "zip"])
    def test_stops_between_entries_when_the_fetch_must_end(self, make):
        def cancelled():
            raise PluginRefusedError(Code.CANCELLED)

        assert refused_code(ArchiveReader(make(FILES), check=cancelled).read) == Code.CANCELLED


@pytest.fixture
def host(fake_dns, fake_network, allow_internal_networks):
    """Serves archives at public hosts; ``respond`` queues each connection's answer."""
    allow_internal_networks()
    fake_dns.add("files.example.com", PUBLIC)
    fake_dns.add("cdn.example.com", PUBLIC)
    fake_dns.add("internal.example.com", "10.0.0.1")
    return fake_network


def source(data: bytes, url: str = URL) -> ArchiveSource:
    return ArchiveSource.parse(url, hashlib.sha256(data).hexdigest())


class TestFetch:
    DATA = gzip.compress(tar(files=FILES), mtime=0)

    def test_gives_the_files_under_the_digest(self, host):
        host.respond(body=self.DATA)
        fetched = ArchiveFetcher(source(self.DATA)).fetch()
        assert set(fetched.files) == set(FILES)
        assert (fetched.commit, fetched.folder_name) == (source(self.DATA).sha256, "repo")
        assert fetched.repository is None

    def test_a_wrapping_folder_names_the_plugin(self, host):
        data = tar(files={f"repo-main/{name}": content for name, content in FILES.items()})
        host.respond(body=data)
        assert ArchiveFetcher(source(data)).fetch().folder_name == "repo-main"

    def test_another_digest_is_refused_before_anything_is_unpacked(self, host, monkeypatch):
        monkeypatch.setattr(ArchiveReader, "read", lambda reader: pytest.fail("unpacked"))
        host.respond(body=self.DATA)
        assert refused_code(ArchiveFetcher(source(b"other")).fetch) == Code.DIGEST_MISMATCH

    def test_vets_each_redirects_host_and_sends_no_credential(self, host, fake_dns, tmp_path, monkeypatch):
        (tmp_path / ".netrc").write_text("default login someone password secret\n")
        monkeypatch.setenv("HOME", str(tmp_path))
        host.respond(302, {"Location": "https://cdn.example.com/x?sig=1", "Set-Cookie": "a=b; Domain=example.com"})
        host.respond(body=self.DATA)
        assert ArchiveFetcher(source(self.DATA)).fetch().files
        assert fake_dns.lookups == ["files.example.com", "cdn.example.com"]
        for connection in host.connections:
            assert connection.host == PUBLIC
            assert connection.header("Authorization") is None
            assert connection.header("Cookie") is None

    @pytest.mark.parametrize(
        "location",
        [
            "https://internal.example.com/x",
            "https://10.0.0.1/x",
            "http://cdn.example.com/x",
            "https://user:pw@cdn.example.com/x",
        ],
    )
    def test_does_not_follow_a_redirect_elsewhere(self, host, location):
        host.respond(302, {"Location": location})
        assert refused_code(ArchiveFetcher(source(self.DATA)).fetch) == Code.NOT_FOUND
        assert len(host.connections) == 1

    def test_ends_a_redirect_loop(self, host):
        for _ in range(20):
            host.respond(302, {"Location": URL})
        assert refused_code(ArchiveFetcher(source(self.DATA)).fetch) == Code.NOT_FOUND
        assert len(host.connections) == ArchiveFetcher.MAX_REDIRECTS + 1

    def test_an_internal_host_is_not_found(self, host):
        url = "https://internal.example.com/x.zip"
        assert refused_code(ArchiveFetcher(source(self.DATA, url)).fetch) == Code.NOT_FOUND
        assert host.connections == []

    def test_a_refusing_server_is_not_found_and_logged_without_the_query(self, host, caplog):
        host.respond(403, body=self.DATA)
        assert refused_code(ArchiveFetcher(source(self.DATA, f"{URL}?sig=s3cret")).fetch) == Code.NOT_FOUND
        [record] = [record for record in caplog.records if record.name == "daiv.plugins"]
        assert record.levelno == logging.WARNING
        assert "files.example.com/repo.tar.gz" in record.getMessage()
        assert "s3cret" not in record.getMessage()

    def test_ends_the_download_at_the_size_cap(self, host, limits):
        limits(MAX_BYTES=100, MAX_FILES=1)
        host.respond(body=b"x" * (ArchiveReader.max_bytes() + 1))
        assert refused_code(ArchiveFetcher(source(b"")).fetch) == Code.TOO_LARGE

    def test_a_plain_tar_may_be_larger_than_its_files(self, host, limits):
        size = sum(map(len, FILES.values()))
        limits(MAX_BYTES=size, MAX_FILES=len(FILES))
        data = tar(files=FILES)
        assert len(data) > size
        host.respond(body=data)
        assert set(ArchiveFetcher(source(data)).fetch().files) == set(FILES)

    def test_a_cancel_ends_a_download_that_hangs(self, host):
        host.black_hole(PUBLIC)
        assert refused_code(ArchiveFetcher(source(b""), cancelled=lambda: True).fetch) == Code.CANCELLED


@pytest.mark.django_db
class TestInstall:
    DATA = zipped()

    def test_installs_what_the_review_showed_under_its_digest(self, host, member_user):
        service = PluginService(member_user)
        archive = source(self.DATA)
        host.respond(body=self.DATA)
        reviewed = service.start_review(archive).read()
        assert reviewed["status"] == FetchStatus.REVIEWED
        host.respond(body=self.DATA)
        assert service.start_install(reviewed["token"]).read()["status"] == FetchStatus.INSTALLED
        plugin = Plugin.objects.get()
        assert plugin.source == archive
        assert plugin.repository is None
        assert str(plugin.active_version) == archive.sha256[:12]

    def test_a_signed_urls_query_is_used_but_reaches_no_row(self, host, member_user):
        service = PluginService(member_user)
        with patch.object(Task, "enqueue", autospec=True, side_effect=Task.enqueue) as enqueued:
            host.respond(body=self.DATA)
            reviewed = service.start_review(source(self.DATA, f"{URL}?sig=s1gned")).read()
            host.respond(body=self.DATA)
            assert service.start_install(reviewed["token"]).read()["status"] == FetchStatus.INSTALLED
        assert all(b"?sig=s1gned" in connection.sent for connection in host.connections)
        assert enqueued.call_count == 2
        assert "s1gned" not in repr(enqueued.call_args_list)
        assert Plugin.objects.get().source == source(self.DATA)

    def test_the_platforms_host_is_fetched_as_any_other(self, host, member_user, monkeypatch, fake_dns):
        monkeypatch.setattr(codebase_settings, "GITLAB_URL", "https://internal.example.com")
        fetch = PluginService(member_user).start_review(source(self.DATA, "https://internal.example.com/p.zip"))
        assert fetch.read()["reason"]["code"] == Code.NOT_FOUND
        monkeypatch.setattr(codebase_settings, "GITLAB_URL", "https://files.example.com")
        host.respond(body=self.DATA)
        assert PluginService(member_user).start_review(source(self.DATA)).read()["status"] == FetchStatus.REVIEWED
        assert host.connections[-1].header("Authorization") is None
