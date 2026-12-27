"""A real git server over TLS on the loopback, and the repositories it serves."""

from __future__ import annotations

import base64
import datetime
import http.server
import os
import shutil
import ssl
import subprocess  # noqa: S404
import threading
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

HOST = "git.example.com"
PLATFORM_HOST = "localhost"
GIT = shutil.which("git") or "git"
GIT_ENV = {
    "PATH": os.environ["PATH"],
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "A",
    "GIT_AUTHOR_EMAIL": "a@example.com",
    "GIT_COMMITTER_NAME": "A",
    "GIT_COMMITTER_EMAIL": "a@example.com",
}


def git(cwd: Path, *args: str, stdin: bytes | None = None) -> str:
    result = subprocess.run([GIT, *args], cwd=cwd, env=GIT_ENV, input=stdin, capture_output=True, check=True)  # noqa: S603
    return result.stdout.decode().strip()


class Repository:
    """A repository the server serves, with a worktree to commit from."""

    def __init__(self, root: Path, name: str) -> None:
        self.name = name
        self.bare = root / f"{name}.git"
        self.worktree = root.parent / f"{name}-worktree"
        git(root, "init", "--quiet", "--bare", "--initial-branch=main", str(self.bare))
        self.set_filter(allowed=True)
        self.worktree.mkdir(parents=True)
        git(self.worktree, "init", "--quiet", "--initial-branch=main")
        git(self.worktree, "remote", "add", "origin", str(self.bare))

    def set_filter(self, *, allowed: bool, trees: bool = True) -> None:
        """Whether it honours the filters a client asks for, or ignores them; without ``trees`` it refuses one that
        omits trees."""
        git(self.bare, "config", "uploadpack.allowFilter", str(allowed).lower())
        git(self.bare, "config", "uploadpackfilter.tree.allow", str(trees).lower())

    def commit(
        self,
        files: Mapping[str, str | bytes],
        *,
        links: Mapping[str, str] | None = None,
        executable: tuple[str, ...] = (),
        branch: str = "main",
    ) -> str:
        for path, content in files.items():
            target = self.worktree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode() if isinstance(content, str) else content)
            target.chmod(0o755 if path in executable else 0o644)
        for path, link in (links or {}).items():
            target = self.worktree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(link)
        git(self.worktree, "add", "--all", "--force")
        return self._push(branch)

    def commit_entries(self, *entries: str) -> str:
        """Commit raw ``mode oid<TAB>path`` index entries, such as a submodule's."""
        git(self.worktree, "update-index", "--add", "--index-info", stdin=("\n".join(entries) + "\n").encode())
        return self._push("main")

    def _push(self, branch: str) -> str:
        git(self.worktree, "commit", "--quiet", "--allow-empty", "-m", "c")
        git(self.worktree, "push", "--quiet", "--force", "origin", f"HEAD:{branch}")
        return git(self.worktree, "rev-parse", "HEAD")

    def commit_tree(self, tree: str) -> str:
        """Point ``main`` at a commit of ``tree``, an object already in the bare repository."""
        commit = git(self.bare, "commit-tree", tree, "-m", "c")
        git(self.bare, "update-ref", "refs/heads/main", commit)
        return commit

    def tag(self, name: str) -> None:
        git(self.worktree, "tag", "--annotate", "-m", name, name)
        git(self.worktree, "push", "--quiet", "origin", name)

    def replace_history(self, files: Mapping[str, str | bytes]) -> str:
        """Commit ``files`` as a history of its own, and drop every commit the server held."""
        git(self.worktree, "checkout", "--quiet", "--orphan", "replacement")
        commit = self.commit(files)
        git(self.bare, "gc", "--quiet", "--prune=now")
        return commit


class GitServer:
    """Serves ``root`` through ``git http-backend``.

    ``requests`` holds each request's path and headers, and ``sent`` counts the bytes git answered. ``redirect_to``
    answers every request with a 301, or only one for a path without ``.git`` when ``redirect_bare`` is set, as GitLab
    does. ``tokens`` holds the token each private repository asks for. ``stall`` holds each answer until the server
    stops.
    """

    def __init__(self, folder: Path) -> None:
        self.root = folder / "served"
        self.root.mkdir()
        self.ca_file = folder / "ca.pem"
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.sent = 0
        self.tokens: dict[str, str] = {}
        self.redirect_to = ""
        self.redirect_bare = False
        self.stall = False
        self.stalled = threading.Event()
        self._stop = threading.Event()
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._httpd.daemon_threads = True
        self._httpd.socket = self._tls_context(folder).wrap_socket(self._httpd.socket, server_side=True)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, args=(0.01,), daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join()

    def repository(self, name: str = "p") -> Repository:
        return Repository(self.root, name)

    def url(self, name: str = "p", host: str = HOST) -> str:
        return f"https://{host}:{self.port}/{name}.git"

    def _tls_context(self, folder: Path) -> ssl.SSLContext:
        key = ec.generate_private_key(ec.SECP384R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
        now = datetime.datetime.now(datetime.UTC)
        certificate = (
            x509
            .CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(HOST), x509.DNSName(PLATFORM_HOST)]), critical=False
            )
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA384())
        )
        self.ca_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_file = folder / "key.pem"
        key_file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(self.ca_file, key_file)
        return context

    def _handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self) -> None:
                server.requests.append((self.path, dict(self.headers)))
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if server.redirect_to and not (server.redirect_bare and ".git/" in self.path):
                    self.send_response(301)
                    self.send_header("Location", server.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not self._is_allowed():
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="GitLab"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if server.stall:
                    server.stalled.set()
                    server._stop.wait(60)
                    return
                self._backend(body)

            do_GET = do_POST = _answer  # noqa: N815

            def _is_allowed(self) -> bool:
                token = server.tokens.get(self.path.lstrip("/").partition(".git")[0])
                credential = base64.b64encode(f"oauth2:{token}".encode()).decode()
                return token is None or self.headers.get("Authorization") == f"Basic {credential}"

            def _backend(self, body: bytes) -> None:
                parts = urlsplit(self.path)
                env = GIT_ENV | {
                    "GIT_PROJECT_ROOT": str(server.root),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "PATH_INFO": parts.path,
                    "QUERY_STRING": parts.query,
                    "REQUEST_METHOD": self.command,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(body)),
                    "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                    "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                }
                output = subprocess.run([GIT, "http-backend"], input=body, env=env, capture_output=True).stdout  # noqa: S603
                head, _, content = output.partition(b"\r\n\r\n")
                server.sent += len(content)
                headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n") if line)
                self.send_response(int(headers.pop("Status", "200").split()[0]))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *args) -> None:
                pass

        return Handler
