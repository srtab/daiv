import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from git import Repo
from skills.catalog import SkillCatalog

from automation.agent.context import ExtraRepo, RuntimeCtx, WorkerClone, in_threads, set_runtime_ctx
from automation.agent.middlewares.sandbox import SandboxMiddleware
from automation.agent.references import ExternalRef
from automation.agent.workspace.sandbox import SandboxWorkspace
from automation.agent.workspace.session import SandboxSession, acquire_sandbox
from codebase.base import GitPlatform
from codebase.base import Scope as RepoScope
from codebase.clients.base import GitEgressCredential
from codebase.exceptions import CloneRefNotFoundError
from codebase.repo_config import Checkout
from core.sandbox.schemas import EgressConfigRequest, EgressSecret
from tests.unit_tests.automation.agent.conftest import make_repo_handle
from tests.unit_tests.conftest import FakeSandboxClient, sandbox_spec


async def test_set_runtime_ctx_reads_no_sandbox_environment():
    """The run's sandbox is the spec it is handed: no environment lookup, so this test needs no database."""
    spec = sandbox_spec(base_image=None)

    with _context_deps():
        async with set_runtime_ctx("repo-1", scope=RepoScope.GLOBAL, sandbox_spec=spec) as ctx:
            assert ctx.sandbox is spec


async def test_set_runtime_ctx_carries_the_runs_skills_and_id():
    skills = SkillCatalog()

    with _context_deps():
        async with set_runtime_ctx(
            "repo-1", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=None), skills=skills, run_id="run-42"
        ) as ctx:
            assert ctx.skills is skills
            assert ctx.run_id == "run-42"


def _repo_client(credential: GitEgressCredential | None = None, working_dir: str = "/tmp/repo"):  # noqa: S108
    repo_client = MagicMock()
    repo_client.current_user.username = "daiv"
    repo_client.load_repo.return_value = nullcontext(MagicMock(working_dir=working_dir))
    repo_client.get_git_egress_credential.return_value = credential
    return repo_client


def _context_deps(repo_client=None):
    """Patch ``set_runtime_ctx`` to load ``repo_client``'s repo."""
    return patch.multiple(
        "automation.agent.context",
        RepoClient=MagicMock(create_instance=MagicMock(return_value=repo_client or _repo_client())),
        RepositoryConfig=MagicMock(
            get_config=MagicMock(return_value=MagicMock(default_branch="main", checkout=Checkout()))
        ),
    )


async def test_set_runtime_ctx_opens_and_closes_transport_when_sandbox_enabled():
    fake_client = MagicMock()
    fake_client.open = AsyncMock(return_value=fake_client)
    fake_client.close = AsyncMock()
    with _context_deps(), patch("automation.agent.context.DAIVSandboxClient", return_value=fake_client):
        async with set_runtime_ctx("repo-1", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec()) as ctx:
            assert ctx.sandbox_client is fake_client
            fake_client.close.assert_not_awaited()
        fake_client.open.assert_awaited_once()
        fake_client.close.assert_awaited_once()


async def test_set_runtime_ctx_skips_transport_when_sandbox_disabled():
    with _context_deps(), patch("automation.agent.context.DAIVSandboxClient") as ctor:
        async with set_runtime_ctx("repo-1", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=None)) as ctx:
            assert ctx.sandbox_client is None
        ctor.assert_not_called()


@contextmanager
def _sandbox_run(credential: GitEgressCredential | None, working_dir: str = "/tmp/repo"):  # noqa: S108
    """Patch ``set_runtime_ctx``'s collaborators for a run over a fake sandbox transport; yield the repo client."""
    repo_client = _repo_client(credential, working_dir)
    with _context_deps(repo_client), patch("automation.agent.context.DAIVSandboxClient", FakeSandboxClient):
        yield repo_client


def _clone_on_main(path) -> Repo:
    """A real repo with one commit on ``main``, standing in for what ``load_repo`` yields."""
    repo = Repo.init(path)
    with repo.config_writer() as writer:
        writer.set_value("user", "name", "Test User")
        writer.set_value("user", "email", "test@example.com")
    (path / "README.md").write_text("x\n")
    repo.index.add(["README.md"])
    repo.index.commit("init")
    repo.git.branch("-M", "main")
    return repo


def _loading(repo: Repo):
    repo_client = _repo_client()
    repo_client.load_repo.return_value = nullcontext(repo)
    return _context_deps(repo_client)


async def test_the_handle_carries_the_client_the_run_cloned_with():
    repo_client = _repo_client()
    repo_client.git_platform = GitPlatform.GITHUB

    with _context_deps(repo_client):
        async with set_runtime_ctx("repo-1", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=None)) as ctx:
            assert ctx.repo.client is repo_client
            assert ctx.git_platform == GitPlatform.GITHUB


async def test_an_injected_client_replaces_the_configured_platform_for_the_whole_setup():
    injected = _repo_client()

    with (
        patch("automation.agent.context.RepoClient") as factory,
        patch("automation.agent.context.RepositoryConfig") as repo_config,
    ):
        repo_config.get_config.return_value = MagicMock(default_branch="main")
        async with set_runtime_ctx(
            "repo-1", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=None), repo_client=injected
        ) as ctx:
            assert ctx.repo.client is injected

    factory.create_instance.assert_not_called()
    assert repo_config.get_config.call_args.kwargs["repo_client"] is injected


async def test_the_handle_records_the_branch_the_clone_is_on(tmp_path):
    with _loading(_clone_on_main(tmp_path)):
        async with set_runtime_ctx("repo-1", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=None)) as ctx:
            assert (ctx.repo.current_ref, ctx.repo.head_detached) == ("main", False)


async def test_the_handle_records_a_tag_clone_by_its_commit(tmp_path):
    """A tag detaches HEAD, so no branch names it: the handle carries the commit and says it is detached."""
    repo = _clone_on_main(tmp_path)
    repo.create_tag("v1.0")
    repo.git.checkout("--detach", "v1.0")

    with _loading(repo):
        async with set_runtime_ctx(
            "repo-1", scope=RepoScope.GLOBAL, ref="v1.0", sandbox_spec=sandbox_spec(base_image=None)
        ) as ctx:
            assert (ctx.repo.current_ref, ctx.repo.head_detached) == (repo.head.commit.hexsha, True)
            assert ctx.repo.ref == "v1.0"


async def test_the_handle_keeps_the_ref_the_clone_was_made_on(tmp_path):
    """Recorded once: a sandbox run's git runs in the sandbox, so the worker clone's HEAD is not where the run is."""
    repo = _clone_on_main(tmp_path)

    with _loading(repo):
        async with set_runtime_ctx("repo-1", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=None)) as ctx:
            repo.git.checkout("-b", "elsewhere")
            assert ctx.repo.current_ref == "main"


@pytest.mark.parametrize(
    ("branch_confirmed", "setup_calls"),
    [pytest.param(True, ["probe"], id="branch-probed"), pytest.param(False, ["probe", "clone"], id="cloned")],
)
async def test_the_credential_source_mints_after_the_probe_or_the_clone(branch_confirmed, setup_calls):
    """The session mints through the context's credential source, which exists only once the probe (and the clone,
    when the probe could not confirm the branch) is done: the egress proxy then injects any token their self-heal
    re-minted, never the stale one it discarded."""
    calls: list[str] = []
    cm = MagicMock()
    cm.__enter__ = MagicMock(side_effect=lambda: calls.append("clone") or MagicMock(working_dir="/tmp/repo"))  # noqa: S108
    cm.__exit__ = MagicMock(return_value=False)
    credential = GitEgressCredential.for_token(host="github.com", token="tok")  # noqa: S106

    with _sandbox_run(None) as repo_client:
        repo_client.probe_branch.side_effect = lambda *_: calls.append("probe") or branch_confirmed
        repo_client.load_repo.return_value = cm
        repo_client.get_git_egress_credential.side_effect = lambda _repo: calls.append("credential") or credential
        async with set_runtime_ctx(
            "acme/repo", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(), defer_clone=True
        ) as ctx:
            assert calls == setup_calls
            assert await ctx.credential_source() == [credential]

    assert calls == [*setup_calls, "credential"]
    repo_client.get_git_egress_credential.assert_called_once_with(repo_client.get_repository.return_value)


@pytest.mark.parametrize("token", [pytest.param("tok", id="push-token"), pytest.param(None, id="token-less")])
async def test_a_network_off_sandbox_session_reaches_the_git_host_only_for_a_push_token(token, tmp_path):
    """B9, end to end: the session a run builds from its context starts a network-off env with egress only for the
    git host, and only with a token."""
    (tmp_path / "README.md").write_text("hello\n")
    credential = GitEgressCredential.for_token(host="github.com", token=token)

    with _sandbox_run(credential, working_dir=str(tmp_path)):
        async with set_runtime_ctx("acme/repo", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec()) as ctx:
            client = ctx.sandbox_client
            session = SandboxSession(client, ctx.sandbox, credential_source=ctx.credential_source)
            middleware = SandboxMiddleware(workspace=SandboxWorkspace(session))
            await acquire_sandbox(session, ctx, {})
            await middleware.abefore_agent({}, MagicMock(context=ctx))
            await session.release(resumable=True)

    assert not client.is_open
    [session] = client.sessions.values()
    egress = session.request.egress
    if token:
        [rule] = egress.policy.rules
        assert (egress.policy.default, rule.host) == ("deny", "github.com")
        assert egress.secrets == {rule.inject: EgressSecret(header=credential.header, value=credential.value)}
    else:
        assert egress is None


async def test_set_runtime_ctx_mints_nothing_for_a_disabled_sandbox():
    """A run without a sandbox has no egress to provision, so it never mints a platform token."""
    credential = GitEgressCredential.for_token(host="github.com", token="tok")  # noqa: S106
    disabled = sandbox_spec(base_image=None, egress=EgressConfigRequest())

    with _sandbox_run(credential) as repo_client:
        async with set_runtime_ctx("acme/repo", scope=RepoScope.GLOBAL, sandbox_spec=disabled) as ctx:
            assert (ctx.sandbox_client, ctx.credential_source) == (None, None)

    repo_client.get_git_egress_credential.assert_not_called()


def _gone_clone(ref: str) -> MagicMock:
    """A ``load_repo`` context whose clone fails because ``ref`` vanished from the remote."""
    clone = MagicMock()
    clone.__enter__ = MagicMock(side_effect=CloneRefNotFoundError(ref, "r/p"))
    return clone


async def test_set_runtime_ctx_falls_back_to_default_when_ref_missing():
    """With fallback enabled, a gone ref retries the clone on the default branch and records it."""
    fake_repo = MagicMock()
    fake_repo.active_branch.name = "main"
    fake_repo.head.is_detached = False
    repo_client = _repo_client()
    repo_client.load_repo.side_effect = [_gone_clone("gone"), nullcontext(fake_repo)]

    with _context_deps(repo_client):
        async with set_runtime_ctx(
            repo_id="r/p",
            scope=RepoScope.GLOBAL,
            ref="gone",
            fallback_ref_on_missing=True,
            sandbox_spec=sandbox_spec(base_image=None),
        ) as ctx:
            assert ctx.repo.ref == "main"
            assert ctx.repo.current_ref == "main"

    assert [c.kwargs["sha"] for c in repo_client.load_repo.call_args_list] == ["gone", "main"]


async def test_set_runtime_ctx_reraises_missing_ref_without_fallback():
    """Default behavior (fallback disabled) propagates CloneRefNotFoundError unchanged."""
    repo_client = _repo_client()
    repo_client.load_repo.return_value = _gone_clone("gone")

    with _context_deps(repo_client), pytest.raises(CloneRefNotFoundError):
        async with set_runtime_ctx(
            repo_id="r/p", scope=RepoScope.GLOBAL, ref="gone", sandbox_spec=sandbox_spec(base_image=None)
        ):
            pass


async def test_set_runtime_ctx_reraises_when_missing_ref_is_the_default_branch():
    """Fallback enabled but the gone ref already IS the default branch: there is nothing to fall
    back to, so the error propagates and the clone is attempted only once."""
    repo_client = _repo_client()
    repo_client.load_repo.return_value = _gone_clone("main")

    with _context_deps(repo_client), pytest.raises(CloneRefNotFoundError):
        async with set_runtime_ctx(
            repo_id="r/p",
            scope=RepoScope.GLOBAL,
            ref="main",
            fallback_ref_on_missing=True,
            sandbox_spec=sandbox_spec(base_image=None),
        ):
            pass

    assert repo_client.load_repo.call_count == 1


def test_load_repo_fallback_body_raise_does_not_trigger_fallback():
    """A CloneRefNotFoundError raised by the *yielded body* must propagate, not trigger a fallback.

    @contextmanager throws a body-raised exception back at the ``yield`` via gen.throw(). The yield
    sits outside the ``except CloneRefNotFoundError`` guarding clone acquisition, so the body error
    must NOT be swallowed into a spurious second clone (which would also raise
    "generator didn't stop"). Only clone acquisition may reach the fallback.
    """
    from automation.agent.context import _load_repo_with_optional_fallback

    fake_repo = type("Repo", (), {})()
    good_cm = MagicMock()
    good_cm.__enter__ = MagicMock(return_value=fake_repo)
    good_cm.__exit__ = MagicMock(return_value=False)

    repo_client = MagicMock()
    repository = type("R", (), {"slug": "r/p"})()
    repo_client.load_repo.return_value = good_cm

    helper = _load_repo_with_optional_fallback(repo_client, repository, "gone", "main", fallback=True)
    with pytest.raises(CloneRefNotFoundError), helper as (repo, ref):
        assert repo is fake_repo
        assert ref == "gone"
        raise CloneRefNotFoundError("gone", "r/p")

    assert repo_client.load_repo.call_count == 1
    good_cm.__exit__.assert_called_once()


async def test_set_runtime_ctx_assembles_references_for_issue_scope():
    """ctx.references carries both declared refs and the derived platform issue ref, deduped.

    Also guards against the **kwargs swallow hazard: if the explicit ``references`` parameter were
    dropped from the signature, ``declared`` would vanish into kwargs and only the derived
    gitlab-issue ref would appear — causing this assertion to fail.
    """
    from codebase.base import Issue, User

    issue = Issue(iid=42, title="Bug", author=User(id=1, username="u"))
    sentry_ref = ExternalRef(key="PROJ-123", provider="sentry", relation="closes")
    duplicate_issue_ref = ExternalRef(key="42", provider="gitlab-issue", relation="closes")
    declared = (sentry_ref, duplicate_issue_ref)

    repo_client = _repo_client()
    repo_client.git_platform = GitPlatform.GITLAB

    with _context_deps(repo_client):
        async with set_runtime_ctx(
            repo_id="r/p",
            scope=RepoScope.ISSUE,
            issue=issue,
            references=declared,
            sandbox_spec=sandbox_spec(base_image=None),
        ) as ctx:
            # The derived issue ref leads so a declared duplicate can't demote the auto-close.
            assert ctx.references == (duplicate_issue_ref, sentry_ref)


async def test_the_handle_records_how_long_the_clone_took():
    with _context_deps(), patch("automation.agent.context.monotonic", side_effect=[100.0, 102.5]):
        async with set_runtime_ctx("repo-1", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=None)) as ctx:
            assert ctx.repo.clone_seconds == 2.5


async def test_a_fallback_clone_is_timed_across_both_attempts():
    """The clock starts before the first attempt, so the vanished ref's failed clone (3s) counts toward
    ``clone_seconds`` alongside the fallback's (1s): 4s, not the fallback's 1s alone.
    """
    clock = [100.0]

    def _gone_after_3s():
        clock[0] += 3.0
        raise CloneRefNotFoundError("gone", "r/p")

    def _cloned_after_1s():
        clock[0] += 1.0
        return MagicMock()

    gone = MagicMock()
    gone.__enter__ = MagicMock(side_effect=_gone_after_3s)
    fallback = MagicMock()
    fallback.__enter__ = MagicMock(side_effect=_cloned_after_1s)
    repo_client = _repo_client()
    repo_client.load_repo.side_effect = [gone, fallback]

    with _context_deps(repo_client), patch("automation.agent.context.monotonic", side_effect=lambda: clock[0]):
        async with set_runtime_ctx(
            "repo-1",
            scope=RepoScope.GLOBAL,
            ref="gone",
            fallback_ref_on_missing=True,
            sandbox_spec=sandbox_spec(base_image=None),
        ) as ctx:
            assert (ctx.repo.ref, ctx.repo.clone_seconds) == ("main", 4.0)

    assert repo_client.load_repo.call_count == 2


@pytest.mark.parametrize(
    ("scope", "replies_on_platform", "is_public"),
    [
        (RepoScope.ISSUE, False, True),
        (RepoScope.MERGE_REQUEST, False, True),
        (RepoScope.GLOBAL, True, True),
        (RepoScope.GLOBAL, False, False),
    ],
)
def test_a_reply_is_public_when_it_is_posted_on_the_platform(scope, replies_on_platform, is_public):
    ctx = RuntimeCtx(
        bot_username="daiv", repos=(make_repo_handle("g/app"),), scope=scope, replies_on_platform=replies_on_platform
    )

    assert ctx.has_public_reply is is_public


def test_runtime_ctx_accepts_exactly_one_repo():
    handle = make_repo_handle("acme/api")
    ctx = RuntimeCtx(bot_username="daiv", repos=(handle,))
    assert ctx.repo is handle
    assert ctx.repository is handle.repository
    assert ctx.gitrepo is handle.gitrepo
    assert ctx.config is handle.config


def test_runtime_ctx_requires_a_repository():
    with pytest.raises(ValueError, match="at least one repository"):
        RuntimeCtx(bot_username="daiv", repos=())


def test_repo_is_main_and_extra_repos_are_the_rest():
    main, mod = make_repo_handle("g/app"), make_repo_handle("g/mod")
    ctx = RuntimeCtx(bot_username="daiv", repos=(main, mod))
    assert ctx.repo is main
    assert ctx.extra_repos == (mod,)


class TestDownloadingDeferredLfs:
    @staticmethod
    def _handle(slug, report, client):
        from dataclasses import replace

        return replace(make_repo_handle(slug), client=client, checkout=report)

    async def test_only_the_deferred_reports_are_downloaded_and_replaced(self):
        from codebase.clients.checkout import CheckoutOptions, CheckoutReport, LfsFile

        deferred = CheckoutReport(CheckoutOptions(lfs=True, defer_lfs_download=True))
        downloaded = CheckoutReport(CheckoutOptions(lfs=True), lfs_files=(LfsFile("a.bin", 1),))
        client = Mock(download_lfs=Mock(return_value=downloaded))
        main = self._handle("g/app", deferred, client)
        mod = self._handle("g/mod", CheckoutReport(CheckoutOptions(lfs=True)), client)

        seeded = await RuntimeCtx(bot_username="daiv", repos=(main, mod)).adownload_deferred_lfs()

        assert seeded.repo.checkout is downloaded
        assert seeded.extra_repos[0].checkout is mod.checkout
        client.download_lfs.assert_called_once_with(main.gitrepo, main.repository, deferred)

    async def test_a_context_that_deferred_nothing_comes_back_as_it_is(self):
        from codebase.clients.checkout import CheckoutReport

        client = Mock()
        ctx = RuntimeCtx(bot_username="daiv", repos=(self._handle("g/app", CheckoutReport.EMPTY, client),))

        assert await ctx.adownload_deferred_lfs() is ctx
        client.download_lfs.assert_not_called()

    async def test_a_download_that_raises_keeps_the_planned_report(self, caplog):
        from codebase.clients.checkout import CheckoutOptions, CheckoutReport

        deferred = CheckoutReport(CheckoutOptions(lfs=True, defer_lfs_download=True))
        client = Mock(download_lfs=Mock(side_effect=RuntimeError("boom")))
        ctx = RuntimeCtx(bot_username="daiv", repos=(self._handle("g/app", deferred, client),))

        seeded = await ctx.adownload_deferred_lfs()

        assert seeded.repo.checkout is deferred
        assert "Could not download the LFS content of g/app" in caplog.text


def test_fetched_submodules_name_every_checked_out_submodule_by_its_root_in_order():
    from dataclasses import replace

    from automation.agent.context import SubmoduleRole

    def sub(path, repo_id):
        return replace(make_repo_handle(repo_id), submodule=SubmoduleRole(path, "", "sha", "main"))

    main = replace(make_repo_handle("g/app"), submodules=(sub("libs/z", "g/z"), sub("libs/a", "g/a")))
    mod = replace(make_repo_handle("g/mod"), submodules=(sub("vendor/x", "g/x"),))

    assert RuntimeCtx(bot_username="daiv", repos=(main, mod)).fetched_submodules == (
        "g/app:libs/a=g/a",
        "g/app:libs/z=g/z",
        "g/mod:vendor/x=g/x",
    )
    assert RuntimeCtx(bot_username="daiv", repos=(make_repo_handle("acme/api"),)).fetched_submodules == ()


def _multi_repo_client(*, gone: set[str] = frozenset()):
    """A client whose ``load_repo`` yields a fake clone per repository slug, or a vanished-ref failure."""
    repo_client = _repo_client()
    repo_client.get_repository.side_effect = lambda repo_id: Mock(slug=repo_id)
    loaded = []

    def load_repo(repository, sha):
        loaded.append((repository.slug, sha))
        if (repository.slug, sha) in gone:
            return _gone_clone(sha)
        clone = MagicMock()
        clone.head.is_detached = False
        clone.active_branch.name = sha
        return nullcontext(clone)

    repo_client.load_repo.side_effect = load_repo
    return repo_client, loaded


def _per_repo_config():
    return patch.multiple(
        "automation.agent.context",
        RepositoryConfig=MagicMock(
            get_config=MagicMock(side_effect=lambda repo_id, **_: MagicMock(repo_id=repo_id, default_branch="main"))
        ),
    )


async def test_set_runtime_ctx_clones_extra_repos_beside_main():
    repo_client, loaded = _multi_repo_client()

    with _context_deps(repo_client), _per_repo_config():
        async with set_runtime_ctx(
            "g/app",
            scope=RepoScope.GLOBAL,
            sandbox_spec=sandbox_spec(base_image=None),
            extra_repos=[ExtraRepo("g/mod", "dev"), ExtraRepo("g/lib")],
        ) as ctx:
            assert [h.repo_id for h in ctx.repos] == ["g/app", "g/mod", "g/lib"]
            assert [h.ref for h in ctx.extra_repos] == ["dev", "main"]
            assert [h.config.repo_id for h in ctx.repos] == ["g/app", "g/mod", "g/lib"]
            assert all(h.client is repo_client for h in ctx.repos)

    assert sorted(loaded) == [("g/app", "main"), ("g/lib", "main"), ("g/mod", "dev")]


async def test_extra_repo_missing_branch_falls_back_to_default():
    repo_client, loaded = _multi_repo_client(gone={("g/mod", "gone")})

    with _context_deps(repo_client), _per_repo_config():
        async with set_runtime_ctx(
            "g/app",
            scope=RepoScope.GLOBAL,
            sandbox_spec=sandbox_spec(base_image=None),
            fallback_ref_on_missing=True,
            extra_repos=[ExtraRepo("g/mod", "gone")],
        ) as ctx:
            assert ctx.extra_repos[0].ref == "main"

    assert loaded == [("g/app", "main"), ("g/mod", "gone"), ("g/mod", "main")]


async def test_extra_repo_missing_branch_raises_without_fallback():
    repo_client, _ = _multi_repo_client(gone={("g/mod", "gone")})

    with _context_deps(repo_client), _per_repo_config(), pytest.raises(CloneRefNotFoundError):
        async with set_runtime_ctx(
            "g/app",
            scope=RepoScope.GLOBAL,
            sandbox_spec=sandbox_spec(base_image=None),
            extra_repos=[ExtraRepo("g/mod", "gone")],
        ):
            pass


async def test_main_repo_missing_branch_still_raises_with_extra_repos():
    repo_client, _ = _multi_repo_client(gone={("g/app", "gone")})

    with _context_deps(repo_client), _per_repo_config(), pytest.raises(CloneRefNotFoundError):
        async with set_runtime_ctx(
            "g/app",
            scope=RepoScope.GLOBAL,
            ref="gone",
            sandbox_spec=sandbox_spec(base_image=None),
            extra_repos=[ExtraRepo("g/mod")],
        ):
            pass


async def test_every_clone_is_released_when_a_later_extra_repo_fails():
    released = []

    @contextmanager
    def clone(name):
        try:
            yield MagicMock(**{"head.is_detached": False, "active_branch.name": "main"})
        finally:
            released.append(name)

    repo_client = _repo_client()
    repo_client.get_repository.side_effect = lambda repo_id: Mock(slug=repo_id)

    def load_repo(repository, sha):
        if repository.slug == "g/bad":
            return _gone_clone(sha)
        return clone(repository.slug)

    repo_client.load_repo.side_effect = load_repo

    with _context_deps(repo_client), _per_repo_config(), pytest.raises(CloneRefNotFoundError):
        async with set_runtime_ctx(
            "g/app",
            scope=RepoScope.GLOBAL,
            sandbox_spec=sandbox_spec(base_image=None),
            extra_repos=[ExtraRepo("g/mod"), ExtraRepo("g/bad", "main")],
        ):
            pass

    assert sorted(released) == ["g/app", "g/mod"]


def test_runtime_ctx_normalises_list_to_tuple():
    """``__post_init__`` coerces non-tuple iterables so the frozen dataclass stays hashable."""
    handle = make_repo_handle("acme/api")
    ctx = RuntimeCtx(bot_username="daiv", repos=[handle])  # type: ignore[arg-type]
    assert isinstance(ctx.repos, tuple)
    assert ctx.repos == (handle,)


def test_runtime_ctx_defaults_to_no_references():
    ctx = RuntimeCtx(bot_username="bot", repos=(make_repo_handle("acme/api"),))
    assert ctx.references == ()


def test_runtime_ctx_normalises_references_to_a_tuple():
    ref = ExternalRef(key="PROJ-1", provider="jira")
    ctx = RuntimeCtx(bot_username="daiv", repos=(make_repo_handle("acme/api"),), references=[ref])  # type: ignore[arg-type]
    assert isinstance(ctx.references, tuple)
    assert ctx.references == (ref,)


async def test_credential_source_mints_every_repo_main_first():
    repo_client, _ = _multi_repo_client()
    creds = {
        "g/app": GitEgressCredential.for_token(host="g", token="a", path="/g/app.git"),  # noqa: S106
        "g/mod": GitEgressCredential.for_token(host="g", token="m", path="/g/mod.git"),  # noqa: S106
        "g/none": None,
    }
    repo_client.get_git_egress_credential.side_effect = lambda repository: creds[repository.slug]

    with (
        _context_deps(repo_client),
        _per_repo_config(),
        patch("automation.agent.context.DAIVSandboxClient", FakeSandboxClient),
    ):
        async with set_runtime_ctx(
            "g/app",
            scope=RepoScope.GLOBAL,
            sandbox_spec=sandbox_spec(),
            extra_repos=[ExtraRepo("g/mod"), ExtraRepo("g/none")],
        ) as ctx:
            assert await ctx.credential_source() == [creds["g/app"], creds["g/mod"], None]


def _configs(checkouts):
    from codebase.repo_config import Checkout

    return patch.multiple(
        "automation.agent.context",
        RepositoryConfig=MagicMock(
            get_config=MagicMock(
                side_effect=lambda repo_id, **_: MagicMock(
                    repo_id=repo_id, default_branch="main", checkout=checkouts.get(repo_id, Checkout())
                )
            )
        ),
    )


class TestCompletingTheCheckout:
    async def test_every_clone_is_completed_with_its_own_settings_in_a_worker_thread(self, monkeypatch):
        import threading

        from codebase.clients.checkout import DENY_ALL, CheckoutReport
        from codebase.repo_config import Checkout
        from tests.unit_tests.submodule_repos import Access

        monkeypatch.setattr("automation.agent.context.codebase_settings.LFS_MAX_CLONE_BYTES", 123)
        repo_client, _ = _multi_repo_client()
        calls = []

        def complete(repo, repository, options, access, *, parent_base_branch):
            calls.append((repository.slug, options, access, threading.current_thread(), parent_base_branch))
            return CheckoutReport(options)

        repo_client.complete_checkout.side_effect = complete
        access = Access()
        checkouts = {"g/app": Checkout(submodules=True), "g/mod": Checkout(lfs=True)}

        with _context_deps(repo_client), _configs(checkouts):
            async with set_runtime_ctx(
                "g/app",
                scope=RepoScope.GLOBAL,
                ref="feat",
                sandbox_spec=sandbox_spec(base_image=None),
                extra_repos=[ExtraRepo("g/mod")],
                access=access,
            ) as ctx:
                loop_thread = threading.current_thread()
                assert ctx.repo.checkout.options.submodules and not ctx.repo.checkout.options.lfs
                assert ctx.extra_repos[0].checkout.options.lfs
                assert (ctx.repo.workspace_path, ctx.extra_repos[0].workspace_path) == (
                    "/workspace/repo",
                    "/workspace/repos/g/mod",
                )

        assert sorted((slug, o.submodules, o.lfs, o.lfs_max_bytes) for slug, o, *_ in calls) == [
            ("g/app", True, False, 123),
            ("g/mod", False, True, 123),
        ]
        assert all(call[2] is access and call[3] is not loop_thread for call in calls)
        assert {slug: base for slug, _, _, _, base in calls} == {"g/app": "feat", "g/mod": "main"}

        calls.clear()
        with _context_deps(repo_client), _configs(checkouts):
            async with set_runtime_ctx("g/app", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=None)):
                pass
        assert calls[0][2] is DENY_ALL

    @pytest.mark.parametrize(
        ("base_image", "deferred"), [(None, False), ("python:3.14", True)], ids=["disk", "sandbox"]
    )
    async def test_a_sandbox_run_defers_the_lfs_download_to_the_seed(self, base_image, deferred):
        from codebase.clients.checkout import CheckoutReport

        repo_client, _ = _multi_repo_client()
        repo_client.complete_checkout.side_effect = lambda repo, repository, options, *a, **k: CheckoutReport(options)

        with (
            _context_deps(repo_client),
            _configs({"g/app": Checkout(lfs=True)}),
            patch("automation.agent.context.DAIVSandboxClient", FakeSandboxClient),
        ):
            async with set_runtime_ctx(
                "g/app", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=base_image)
            ) as ctx:
                assert ctx.repo.checkout.options.defer_lfs_download is deferred

    async def test_a_checkout_that_raises_leaves_the_clone_with_an_empty_report(self, caplog):
        from codebase.clients.checkout import CheckoutReport

        repo_client, _ = _multi_repo_client()
        repo_client.complete_checkout.side_effect = RuntimeError("boom")

        with (
            _context_deps(repo_client),
            _configs({"g/app": Checkout(submodules=True)}),
            caplog.at_level("ERROR", logger="daiv.agent"),
        ):
            async with set_runtime_ctx(
                "g/app", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(base_image=None)
            ) as ctx:
                assert ctx.repo.checkout is CheckoutReport.EMPTY
                assert ctx.repo.submodules == ()

        assert "Could not complete the checkout of g/app" in caplog.text
        assert any(record.exc_info for record in caplog.records)


class TestSubmoduleHandles:
    @staticmethod
    def _sub(path, repo_id, *, parent="", block=None, branch="", pinned="", note=""):
        from codebase.clients.checkout import SubmoduleCheckout

        repository = Mock(slug=repo_id)
        return SubmoduleCheckout(
            path=path,
            parent_path=parent,
            url=f"../{repo_id}.git",
            repo_id=repo_id,
            repository=repository,
            commit=f"{path}-sha",
            publish_block=block,
            target_branch="main",
            branch=branch,
            pinned=pinned,
            note=note,
        )

    async def _ctx(self, reports):
        from codebase.clients.checkout import CheckoutOptions, CheckoutReport

        repo_client, _ = _multi_repo_client()
        repo_client.complete_checkout.side_effect = lambda repo, repository, *a, **k: CheckoutReport(
            CheckoutOptions(submodules=True), submodules=tuple(reports.get(repository.slug, ()))
        )
        checkouts = {"g/app": Checkout(submodules=True), "g/mod": Checkout(submodules=True)}
        with _context_deps(repo_client), _configs(checkouts), patch("automation.agent.context.Repo") as repo_cls:
            async with set_runtime_ctx(
                "g/app",
                scope=RepoScope.GLOBAL,
                sandbox_spec=sandbox_spec(base_image=None),
                extra_repos=[ExtraRepo("g/mod")],
            ) as ctx:
                return ctx, repo_cls

    async def test_each_checked_out_submodule_becomes_a_handle_of_its_root(self):
        from codebase.clients.checkout import SubmoduleNote

        reports = {
            "g/app": [
                self._sub("libs/lib", "g/lib", branch="daiv/fix", note=SubmoduleNote.BRANCH_MOVED_ON),
                self._sub("libs/lib/vendor/inner", "g/inner", parent="libs/lib", pinned="f" * 40),
            ],
            "g/mod": [self._sub("vendor/x", "g/x")],
        }

        ctx, repo_cls = await self._ctx(reports)

        lib, inner = ctx.repo.submodules
        assert [h.repo_id for h in ctx.repos] == ["g/app", "g/mod"]
        assert (lib.workspace_path, inner.workspace_path) == (
            "/workspace/repo/libs/lib",
            "/workspace/repo/libs/lib/vendor/inner",
        )
        assert ctx.extra_repos[0].submodules[0].workspace_path == "/workspace/repos/g/mod/vendor/x"
        assert (lib.current_ref, lib.head_detached, inner.current_ref, inner.head_detached) == (
            "daiv/fix",
            False,
            "libs/lib/vendor/inner-sha",
            True,
        )
        assert lib.config.repo_id == "g/lib"
        assert (lib.submodule.recorded_commit, lib.submodule.target_branch, lib.submodule.note) == (
            "libs/lib-sha",
            "main",
            SubmoduleNote.BRANCH_MOVED_ON,
        )
        assert (inner.submodule.parent_path, inner.submodule.pinned) == ("libs/lib", "f" * 40)
        assert lib.submodules == (inner,)
        assert ctx.repo.direct_submodules == (lib,)
        assert lib.child_path(inner) == "vendor/inner"
        assert repo_cls.call_count == 3

    async def test_verdicts_are_settled_across_the_session(self):
        from codebase.clients.checkout import PublishBlock

        reports = {
            "g/app": [
                self._sub("libs/lib", "g/lib"),
                self._sub("libs/mod", "g/mod"),
                self._sub("libs/ui", "g/ui", block=PublishBlock.PERSON_NO_WRITE),
                self._sub("libs/ui/deep", "g/deep", parent="libs/ui"),
            ],
            "g/mod": [self._sub("vendor/lib", "g/lib"), self._sub("vendor/deep", "g/deep")],
        }

        ctx, _ = await self._ctx(reports)

        roles = {h.submodule.path: h.submodule for h in ctx.repo.submodules}
        assert roles["libs/lib"].publish_block is None
        assert (roles["libs/mod"].publish_block, roles["libs/mod"].published_from) == (
            PublishBlock.PUBLISHED_ELSEWHERE,
            "/workspace/repos/g/mod",
        )
        assert roles["libs/ui"].publish_block is PublishBlock.PERSON_NO_WRITE
        assert roles["libs/ui/deep"].publish_block is PublishBlock.PARENT_NOT_PUBLISHED
        extra = {h.submodule.path: h.submodule for h in ctx.extra_repos[0].submodules}
        assert (extra["vendor/lib"].publish_block, extra["vendor/lib"].published_from) == (
            PublishBlock.PUBLISHED_ELSEWHERE,
            "/workspace/repo/libs/lib",
        )
        assert extra["vendor/deep"].publish_block is None


async def test_a_sandbox_run_clones_a_confirmed_branch_only_once_something_reads_it():
    with _sandbox_run(None) as repo_client:
        repo_client.probe_branch.return_value = True
        async with set_runtime_ctx(
            "acme/repo", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(), defer_clone=True
        ) as ctx:
            assert (ctx.repo.ref, ctx.repo.current_ref, ctx.repo.head_detached) == ("main", "main", False)
            assert ctx.repo.clone_seconds is None
            repo_client.load_repo.assert_not_called()

            assert ctx.gitrepo is ctx.gitrepo
            assert ctx.repo.clone_seconds is not None

    repo_client.probe_branch.assert_called_once_with(repo_client.get_repository.return_value, "main")
    repo_client.load_repo.assert_called_once_with(repo_client.get_repository.return_value, sha="main")


async def test_a_sandbox_run_clones_a_repository_that_completes_its_checkout_up_front():
    with _sandbox_run(None) as repo_client, _configs({"acme/repo": Checkout(submodules=True)}):
        repo_client.probe_branch.return_value = True
        async with set_runtime_ctx("acme/repo", scope=RepoScope.GLOBAL, sandbox_spec=sandbox_spec(), defer_clone=True):
            repo_client.load_repo.assert_called_once()
            repo_client.complete_checkout.assert_called_once()

    repo_client.probe_branch.assert_not_called()


@pytest.mark.parametrize(
    ("spec", "defer_clone"),
    [
        pytest.param(sandbox_spec(base_image=None), True, id="disk-run"),
        pytest.param(sandbox_spec(), False, id="no-warm-container"),
    ],
)
async def test_a_run_that_cannot_reuse_a_warm_container_clones_without_probing(spec, defer_clone):
    with _sandbox_run(None) as repo_client:
        async with set_runtime_ctx("acme/repo", scope=RepoScope.GLOBAL, sandbox_spec=spec, defer_clone=defer_clone):
            repo_client.load_repo.assert_called_once()

    repo_client.probe_branch.assert_not_called()


async def test_in_threads_returns_only_once_every_call_finished_even_when_cancelled():
    release = threading.Event()
    finished = []

    def slow():
        release.wait(5)
        finished.append("slow")

    task = asyncio.ensure_future(in_threads(slow))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == ["slow"]


async def test_in_threads_raises_the_first_failure_after_every_call_finished():
    finished = []

    def fails():
        raise ValueError("first")

    def slow():
        time.sleep(0.05)
        finished.append("slow")
        return "ok"

    with pytest.raises(ValueError, match="first"):
        await in_threads(fails, slow)
    assert finished == ["slow"]


def test_a_deferred_checkout_read_from_two_threads_clones_once():
    started = threading.Event()
    clones = []

    def take():
        clones.append(threading.current_thread().name)
        started.set()
        time.sleep(0.05)
        return Mock()

    clone = WorkerClone(take)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(lambda: clone.repo)
        started.wait()
        second = pool.submit(lambda: clone.repo)

    assert first.result() is second.result()
    assert len(clones) == 1
