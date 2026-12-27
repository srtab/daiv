from __future__ import annotations

import http.server
import logging
import os
import subprocess  # noqa: S404
import threading
import time
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock

import pytest
from plugins.reasons import Code
from plugins.sources import GitSource, PluginFetcher, SourceUnchangedError, _GitError

from core.ssrf import PublicResolver
from tests.unit_tests.plugins.git_server import HOST, git
from tests.unit_tests.plugins.helpers import refusal, refused_code

FILES = {"plugins/x/a.md": "a", "plugins/x/scripts/run.sh": "#!/bin/sh\n", "other/b.bin": b"b" * 5000}


def fetch(server, ref="", subdirectory="", **kwargs):
    return PluginFetcher(GitSource.parse(server.url(), ref, subdirectory), **kwargs).fetch()


def running_fetches(server) -> list[str]:
    """The processes still fetching from ``server``, once a killed one had time to go."""
    address = f"{HOST}:{server.port}".encode()
    deadline = time.monotonic() + 2
    while True:
        found = []
        for entry in Path("/proc").iterdir():
            with suppress(OSError):
                if entry.name.isdigit() and address in (command := (entry / "cmdline").read_bytes()):
                    found.append(command.decode())
        if not found or time.monotonic() > deadline:
            return found
        time.sleep(0.05)


class TestParse:
    @pytest.mark.parametrize(
        ("text", "url"),
        [
            ("https://github.com/owner/repo", "https://github.com/owner/repo"),
            (" https://GitHub.com:443/owner/repo.git/ ", "https://github.com/owner/repo.git"),
            ("https://git.example.com:8443/é", "https://git.example.com:8443/%C3%A9"),
            ("https://git.example.com./p", "https://git.example.com/p"),
            ("https://münchen.example/p", "https://xn--mnchen-3ya.example/p"),
        ],
    )
    def test_rebuilds_the_url_from_ascii_parts(self, text, url):
        assert GitSource.parse(text).url == url

    @pytest.mark.parametrize(
        "url",
        [
            "http://example.com/p.git",
            "git://example.com/p.git",
            "file:///srv/p.git",
            "ssh://git@example.com/p.git",
            "git@example.com:owner/p.git",
            "ext::sh -c true",
            "https:///p.git",
            "https://example.com:port/p.git",
            "https://git.example.com:8443/a b",
            "https://example.com/p.git?x=1",
            "https://-x.example.com/p.git",
            "https://0x7f.1/p.git",
            "https://127.1/p.git",
        ],
    )
    def test_refuses_a_url_that_is_not_plain_https(self, url):
        assert refused_code(GitSource.parse, url) == Code.UNSUPPORTED_SOURCE

    @pytest.mark.parametrize("url", ["https://user:pass@example.com/p.git", "https://user@example.com/p.git"])
    def test_refuses_credentials(self, url):
        reason = refusal(GitSource.parse, url)
        assert str(reason) == "Remove the user name and password."
        assert "user:" not in str(reason.as_dict())

    @pytest.mark.parametrize("ref", ["--upload-pack=x", "-x"])
    def test_refuses_a_ref_git_could_read_as_an_option(self, ref):
        assert refused_code(GitSource.parse, "https://example.com/p", ref) == Code.UNSUPPORTED_SOURCE

    @pytest.mark.parametrize("ref", ["main:refs/heads/x", "+main", "a..b", "a b", "refs/heads/*", "main^"])
    def test_a_ref_no_repository_can_hold_is_not_found(self, ref):
        assert refused_code(GitSource.parse, "https://example.com/p", ref) == Code.NOT_FOUND

    @pytest.mark.parametrize("path", ["../x", "a/../../x", "..", "a\nb"])
    def test_refuses_a_subdirectory_that_leaves_the_repository(self, path):
        assert refused_code(GitSource.parse, "https://example.com/p", "", path) == Code.UNSUPPORTED_SOURCE

    def test_names_the_source_by_host_path_and_subdirectory(self):
        source = GitSource.parse("https://github.com/owner/repo.git", "", "./plugins/x/")
        assert source.label == "github.com/owner/repo/plugins/x"
        assert source.folder_name == "x"
        assert GitSource.parse("https://github.com/owner/repo.git").folder_name == "repo"


class TestRefs:
    def test_each_kind_of_ref_gives_the_commit_it_names(self, git_server):
        repository = git_server.repository()
        first = repository.commit(FILES)
        repository.tag("v1")
        second = repository.commit({"plugins/x/a.md": "changed"}, branch="next")
        assert fetch(git_server).commit == first
        assert fetch(git_server, "next").commit == second
        assert fetch(git_server, "v1").commit == first
        assert fetch(git_server, second).commit == second
        assert fetch(git_server, second).files["plugins/x/a.md"].content == b"changed"

    @pytest.mark.parametrize("filtered", [True, False])
    def test_a_subdirectory_is_the_plugin_root(self, git_server, filtered):
        repository = git_server.repository()
        repository.commit(FILES, executable=("plugins/x/scripts/run.sh",))
        repository.set_filter(allowed=filtered)
        files = fetch(git_server, "", "plugins/x").files
        assert {path: (file.content, file.executable) for path, file in files.items()} == {
            "a.md": (b"a", False),
            "scripts/run.sh": (b"#!/bin/sh\n", True),
        }

    def test_an_unknown_subdirectory_holds_no_plugin(self, git_server):
        git_server.repository().commit(FILES)
        for path in ("plugins/nope", "plugins/x/a.md"):
            reason = refusal(fetch, git_server, "", path)
            assert str(reason) == f"Its plugin.json isn’t valid: no plugin found at {path}."

    def test_an_unknown_ref_or_repository_is_not_found(self, git_server, caplog):
        git_server.repository().commit(FILES)
        assert refused_code(fetch, git_server, "nope") == Code.NOT_FOUND
        missing = PluginFetcher(GitSource.parse(git_server.url("missing")))
        assert refused_code(missing.fetch) == Code.NOT_FOUND
        assert {record.levelno for record in caplog.records if record.name == "daiv.plugins"} == {logging.WARNING}


class TestKnownCommit:
    SERVERS = pytest.mark.parametrize(
        "filters", [{"allowed": True}, {"allowed": False}, {"allowed": True, "trees": False}]
    )

    @pytest.fixture
    def repository(self, git_server):
        """One whose trees are far larger than its commit: random names don't compress."""
        repository = git_server.repository()
        repository.commit({f"plugins/x/{os.urandom(32).hex()}": "same" for _ in range(300)})
        repository.tag("v1")
        return repository

    @pytest.mark.parametrize("ref", ["", "main", "v1"])
    def test_costs_only_the_commit(self, git_server, repository, ref):
        known = fetch(git_server, ref).commit
        git_server.sent = 0

        with pytest.raises(SourceUnchangedError):
            fetch(git_server, ref, known_commit=known)

        assert git_server.sent < 2000

    @SERVERS
    def test_is_recognized_whatever_the_server_filters(self, git_server, repository, filters):
        repository.set_filter(**filters)
        with pytest.raises(SourceUnchangedError):
            fetch(git_server, known_commit=fetch(git_server).commit)

    @SERVERS
    @pytest.mark.parametrize("subdirectory", ["", "plugins/x"])
    def test_another_one_is_fetched_whole_and_once(self, git_server, repository, filters, subdirectory):
        known = fetch(git_server).commit
        repository.commit({"plugins/x/a.md": "new"})
        repository.set_filter(**filters)
        git_server.sent = 0
        expected = fetch(git_server, "", subdirectory)
        sent, git_server.sent = git_server.sent, 0

        assert fetch(git_server, "", subdirectory, known_commit=known) == expected
        assert git_server.sent < sent + 2000

    def test_is_asked_for_at_the_url_a_redirect_leads_to(self, git_server, repository):
        known = fetch(git_server).commit
        git_server.redirect_to, git_server.redirect_bare = f"https://{HOST}:{git_server.port}/elsewhere", True
        source = GitSource.parse(git_server.url().removesuffix(".git"))
        git_server.sent = 0

        with pytest.raises(SourceUnchangedError):
            PluginFetcher(source, known_commit=known).fetch()
        assert git_server.sent < 2000

        repository.commit({"plugins/x/a.md": "new"})
        assert PluginFetcher(source, known_commit=known).fetch().files["plugins/x/a.md"].content == b"new"


class TestNothingRuns:
    def test_repository_and_worker_programs_stay_unused(self, git_server, tmp_path, monkeypatch):
        marker = tmp_path / "ran"
        program = tmp_path / "program"
        program.write_text(f'#!/bin/sh\necho "$0 $@" >> {marker}\n')
        program.chmod(0o755)
        home = tmp_path / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            f"[core]\n\tfsmonitor = {program}\n\thooksPath = {tmp_path}/hooks\n[alias]\n\tfetch = !{program}\n"
            f'[credential]\n\thelper = !{program}\n[filter "evil"]\n\tsmudge = {program}\n\tclean = {program}\n'
            f'[init]\n\ttemplateDir = {tmp_path}/template\n[url "https://127.0.0.1:1/"]\n\tinsteadOf = https://{HOST}\n'
        )
        for folder in ("hooks", "template/hooks"):
            (tmp_path / folder).mkdir(parents=True)
            for hook in ("reference-transaction", "post-checkout", "pre-auto-gc"):
                (tmp_path / folder / hook).symlink_to(program)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
        monkeypatch.setenv("GIT_TEMPLATE_DIR", str(tmp_path / "template"))
        monkeypatch.setenv("GIT_ASKPASS", str(program))
        monkeypatch.setenv("GIT_SSH_COMMAND", str(program))
        pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 12\n"
        files = {
            ".gitattributes": "*.txt filter=evil\n*.bin filter=lfs diff=lfs merge=lfs -text\n",
            "a.txt": "a\r\n",
            "big.bin": pointer,
            ".githooks/post-checkout": f"#!/bin/sh\ntouch {marker}\n",
        }
        git_server.repository().commit(files, executable=(".githooks/post-checkout",))
        fetched = fetch(git_server)
        assert {path: file.content.decode() for path, file in fetched.files.items()} == files
        assert not marker.exists()

    def test_gets_none_of_the_worker_environment(self, git_server, tmp_path, monkeypatch):
        """The worker's environment holds DAIV's secrets."""
        git_server.repository().commit(FILES)
        monkeypatch.setenv("DAIV_SECRET", "s")
        seen = []
        popen = subprocess.Popen

        def record(*args, **kwargs):
            seen.append(kwargs["env"])
            return popen(*args, **kwargs)

        monkeypatch.setattr("plugins.sources.subprocess.Popen", record)
        fetch(git_server)
        assert seen
        assert all("DAIV_SECRET" not in env for env in seen)


class TestConnection:
    def test_sends_no_credential(self, git_server, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        (home / ".netrc").write_text(f"machine {HOST} login someone password secret\n")
        monkeypatch.setenv("HOME", str(home))
        git_server.repository().commit(FILES)
        fetch(git_server)
        assert git_server.requests
        assert not any(name.lower() == "authorization" for _, headers in git_server.requests for name in headers)

    def test_connects_only_to_the_address_it_vetted_once(self, git_server, monkeypatch):
        """The test host has no address of its own, so only the vetted one leads git to the server."""
        git_server.repository().commit(FILES)
        resolve = Mock(side_effect=[["127.0.0.1"], ["10.0.0.1"]])
        monkeypatch.setattr(PublicResolver, "resolve", resolve)
        assert fetch(git_server).files
        assert resolve.call_count == 1

    @pytest.mark.parametrize("answers", [["10.0.0.1"], [["93.184.215.14", "10.0.0.1"]], []])
    def test_a_host_without_a_public_address_is_not_found_before_git_runs(
        self, fake_dns, allow_internal_networks, monkeypatch, answers
    ):
        allow_internal_networks()
        if answers:
            fake_dns.add(HOST, *answers)
        monkeypatch.setattr("plugins.sources.subprocess.Popen", Mock(side_effect=AssertionError))
        assert refused_code(PluginFetcher(GitSource.parse(f"https://{HOST}/p.git")).fetch) == Code.NOT_FOUND

    def test_does_not_follow_a_redirect(self, git_server):
        git_server.repository().commit(FILES)
        git_server.redirect_to = f"https://{HOST}:{git_server.port}/elsewhere"
        assert refused_code(fetch, git_server) == Code.NOT_FOUND
        assert len(git_server.requests) == 1

    def test_a_url_redirected_for_its_missing_suffix_is_fetched_with_it(self, git_server):
        git_server.repository().commit(FILES)
        git_server.redirect_to = f"https://{HOST}:{git_server.port}/elsewhere"
        git_server.redirect_bare = True
        source = GitSource.parse(git_server.url().removesuffix(".git"))
        assert PluginFetcher(source).fetch().files["plugins/x/a.md"].content == b"a"
        assert not any("elsewhere" in path for path, _ in git_server.requests)

    def test_a_redirected_url_without_a_path_is_not_tried_at_another_host(self, monkeypatch):
        fetched = Mock(side_effect=_GitError("The requested URL returned error: 301"))
        monkeypatch.setattr(PluginFetcher, "_fetch_filtered", fetched)
        monkeypatch.setattr(PublicResolver, "resolve", Mock(return_value=["93.184.215.14"]))
        assert refused_code(PluginFetcher(GitSource.parse(f"https://{HOST}")).fetch) == Code.NOT_FOUND
        assert fetched.call_count == 1

    def test_vets_the_host_before_using_a_proxy(self, git_server, monkeypatch):
        reached = []

        class Proxy(http.server.BaseHTTPRequestHandler):
            def do_CONNECT(self):
                reached.append(self.path)
                self.send_error(502)

            def log_message(self, *args):
                pass

        proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=proxy.serve_forever, args=(0.01,), daemon=True).start()
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.server_address[1]}")
        try:
            vetted = []
            monkeypatch.setattr(
                PublicResolver,
                "resolve",
                classmethod(lambda cls, host, timeout=None: (vetted.append((host, list(reached))), ["127.0.0.1"])[1]),
            )
            assert refused_code(fetch, git_server) == Code.NOT_FOUND
        finally:
            proxy.shutdown()
            proxy.server_close()
        assert vetted == [(HOST, [])]
        assert reached == [f"{HOST}:{git_server.port}"]


class TestCaps:
    @pytest.mark.parametrize("filtered", [True, False])
    def test_refuses_a_plugin_over_the_size_cap(self, git_server, limits, work_root, filtered):
        repository = git_server.repository()
        repository.commit({"a.bin": b"\0" * 300_000, "b.bin": b"\1" * 300_000})
        repository.set_filter(allowed=filtered)
        limits(MAX_BYTES=500_000)
        reason = refusal(fetch, git_server)
        assert reason.code == Code.TOO_LARGE
        assert reason.params == {"size": 500_000, "files": 2000}
        assert list(work_root.iterdir()) == []

    def test_ends_the_fetch_once_too_much_arrives(self, git_server, limits, monkeypatch, work_root):
        """Random bytes don't compress, so what arrives passes the bound before git is done with it."""
        git_server.repository().commit({"a.bin": os.urandom(3_000_000)})
        limits(MAX_BYTES=1_000_000)
        monkeypatch.setattr(PluginFetcher, "OVERHEAD_BYTES", 100_000)
        read = []
        monkeypatch.setattr(PluginFetcher, "_sizes", lambda self, git, oids: read.append(oids) or {})
        assert refused_code(fetch, git_server) == Code.TOO_LARGE
        assert read == []
        assert list(work_root.iterdir()) == []

    def test_a_subdirectory_is_not_charged_for_the_rest_of_the_repository(self, git_server, limits):
        repository = git_server.repository()
        repository.commit({"plugins/x/a.md": "a", "big.bin": os.urandom(3_000_000)})
        limits(MAX_BYTES=1_000_000)
        assert set(fetch(git_server, "", "plugins/x").files) == {"a.md"}

    def test_refuses_a_plugin_over_the_file_cap(self, git_server, limits):
        git_server.repository().commit({f"f{number}": "same" for number in range(11)})
        limits(MAX_FILES=11)
        assert len(fetch(git_server).files) == 11
        limits(MAX_FILES=10)
        assert refused_code(fetch, git_server) == Code.TOO_LARGE

    def test_refuses_a_small_repository_whose_trees_repeat_without_end(self, git_server):
        """Ten trees of ten entries each list 10^10 files."""
        repository = git_server.repository()
        entry = f"100644 blob {git(repository.bare, 'hash-object', '-w', '--stdin', stdin=b'x')}"
        for _ in range(10):
            listing = "".join(f"{entry}\t{number}\n" for number in range(10))
            entry = f"040000 tree {git(repository.bare, 'mktree', stdin=listing.encode())}"
        repository.commit_tree(entry.split(" ")[2])
        assert refused_code(fetch, git_server) == Code.TOO_LARGE

    def test_counts_every_copy_a_link_makes(self, git_server, limits):
        """Each folder links twice to the next, so the last one's file would be stored 2^20 times."""
        links = {f"d{number}/{name}": f"../d{number + 1}" for number in range(20) for name in "ab"}
        git_server.repository().commit({"d20/f": "x"}, links=links)
        assert refused_code(fetch, git_server) == Code.TOO_LARGE

    def test_ends_a_stalled_fetch_and_all_its_processes(self, git_server, limits, work_root):
        git_server.repository().commit(FILES)
        git_server.stall = True
        limits(FETCH_TIMEOUT_SECONDS=1)
        started = time.monotonic()
        reason = refusal(fetch, git_server)
        assert time.monotonic() - started < 10
        assert str(reason) == ("The fetch took longer than 1 second. Try again, or ask an admin to raise the limit.")
        assert running_fetches(git_server) == []
        assert list(work_root.iterdir()) == []

    def test_a_cancel_ends_git(self, git_server, work_root):
        git_server.repository().commit(FILES)
        git_server.stall = True
        assert refused_code(fetch, git_server, cancelled=git_server.stalled.is_set) == Code.CANCELLED
        assert running_fetches(git_server) == []
        assert list(work_root.iterdir()) == []

    def test_a_worker_that_shuts_down_ends_the_fetch(self, git_server, worker_shutdown):
        git_server.repository().commit(FILES)
        worker_shutdown.request()
        assert refused_code(fetch, git_server) == Code.INTERRUPTED


class TestLinks:
    def test_a_link_inside_the_root_is_stored_as_what_it_leads_to(self, git_server):
        git_server.repository().commit(
            {"p/docs/a.md": "a", "p/docs/run.sh": "r"},
            links={"p/file": "docs/a.md", "p/folder": "docs", "p/docs/up": "../docs/run.sh", "p/chain": "folder/up"},
            executable=("p/docs/run.sh",),
        )
        files = fetch(git_server, "", "p").files
        assert {path: (file.content, file.executable) for path, file in files.items()} == {
            "docs/a.md": (b"a", False),
            "docs/run.sh": (b"r", True),
            "docs/up": (b"r", True),
            "file": (b"a", False),
            "folder/a.md": (b"a", False),
            "folder/run.sh": (b"r", True),
            "folder/up": (b"r", True),
            "chain": (b"r", True),
        }

    @pytest.mark.parametrize(
        "links",
        [
            {"p/x": "../outside"},
            {"p/x": "/etc/passwd"},
            {"p/x": "docs/../../outside"},
            {"p/x": "missing"},
            {"p/x": "."},
            {"p/docs/x": ".."},
            {"p/x": "y", "p/y": "x"},
            {"p/x": "docs/a.md/b"},
        ],
    )
    def test_refuses_a_link_that_leaves_the_root_or_leads_nowhere(self, git_server, links):
        git_server.repository().commit({"p/docs/a.md": "a", "outside": "secret"}, links=links)
        assert refused_code(fetch, git_server, "", "p") == Code.UNSAFE_FILES

    def test_refuses_a_submodule_only_inside_the_plugin(self, git_server):
        repository = git_server.repository()
        commit = repository.commit(FILES)
        repository.commit_entries(f"160000 {commit}\tplugins/y/sub")
        assert fetch(git_server, "", "plugins/x").files
        assert refused_code(fetch, git_server, "", "plugins/y") == Code.UNSAFE_FILES

    @pytest.mark.parametrize("name", ["..", ".git", ".GIT", "."])
    def test_refuses_a_path_that_git_itself_would_not_check_out(self, git_server, name):
        repository = git_server.repository()
        blob = bytes.fromhex(git(repository.bare, "hash-object", "-w", "--stdin", stdin=b"x"))
        tree = b"100644 " + name.encode() + b"\0" + blob
        repository.commit_tree(
            git(repository.bare, "hash-object", "-w", "-t", "tree", "--literally", "--stdin", stdin=tree)
        )
        assert refused_code(fetch, git_server) == Code.UNSAFE_FILES


def test_the_same_commit_gives_the_same_files(git_server):
    git_server.repository().commit(FILES)
    assert fetch(git_server) == fetch(git_server)
