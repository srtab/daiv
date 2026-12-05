"""``recover_draft`` is the second place a run hands a merge request to the publisher.

It exists to save the work of a run whose agent crashed, so it is exactly where a stale publish target costs the
most: the turn-end publish has already failed, and this is the last attempt. It applies the same guard
``GitMiddleware`` does — see ``automation.agent.git_state.effective_merge_request``.
"""

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

from sessions.executor.recovery import recover_draft

from automation.agent.events import repo_publish_payload
from automation.agent.git_state import RepoPublish
from automation.agent.publishers import ForkMergeRequestError
from automation.agent.workspace.sandbox import SandboxWorkspace
from automation.agent.workspace.session import SandboxSession
from codebase.base import MergeRequest, User
from codebase.repo_config import Checkout
from tests.unit_tests.conftest import FakeSandboxClient, FakeWorkspace, acquired_session, agent_settings, sandbox_spec
from tests.unit_tests.sessions.executor.conftest import publisher_through_workspace

if TYPE_CHECKING:
    from automation.agent.publishers import PublishOutcome

SETTINGS = agent_settings()

_AUTHOR = User(id=1, username="alice")

_DRAFT_MR = MergeRequest(
    repo_id="owner/repo",
    merge_request_id=7,
    source_branch="daiv/issue-10",
    target_branch="main",
    title="t",
    description="d",
    author=_AUTHOR,
    draft=True,
)


def _mr(*, source_branch: str) -> MergeRequest:
    return MergeRequest(
        repo_id="owner/repo",
        merge_request_id=449,
        source_branch=source_branch,
        target_branch="master",
        title="t",
        description="d",
        author=_AUTHOR,
    )


def _ctx(*, sandbox=None, current_ref: str = "daiv/issue-10") -> Mock:
    ctx = Mock()
    ctx.repository = Mock(slug="owner/repo")
    ctx.sandbox = sandbox
    ctx.merge_request = None
    ctx.repo.current_ref = current_ref
    ctx.repo.submodules = ()
    ctx.config.checkout = Checkout()
    ctx.extra_repos = ()
    del ctx.gitrepo
    return ctx


def _agent(values: dict) -> Mock:
    agent = Mock()
    agent.aget_state = AsyncMock(return_value=Mock(values=values))
    agent.aupdate_state = AsyncMock()
    return agent


async def _publish(*, checkpointed_mr, current_ref: str, workspace=None, session_links=None) -> Mock:
    """Recover over a checkpoint naming ``checkpointed_mr``; return the publisher class mock."""
    with patch("automation.agent.publishers.GitChangePublisher") as pub_cls:
        pub_cls.return_value.publish = AsyncMock(return_value=Mock(merge_request=None))
        await recover_draft(
            _ctx(current_ref=current_ref),
            _agent({"merge_request": checkpointed_mr, "session_id": None}),
            {},
            thread_id="t-1",
            workspace=workspace or FakeWorkspace(),
            settings=SETTINGS,
            session_links=session_links,
        )
    return pub_cls


class TestPublishTarget:
    async def test_it_drops_a_checkpointed_mr_the_workspace_is_not_on(self):
        """Re-publishing onto that branch is what already failed a moment ago — retrying it here just loses the
        work a second time. A fresh draft MR keeps it."""
        pub_cls = await _publish(checkpointed_mr=_mr(source_branch="fix/10-update-dependencies"), current_ref="master")

        kwargs = pub_cls.return_value.publish.await_args.kwargs
        assert kwargs["merge_request"] is None
        assert kwargs["as_draft"] is True

    async def test_it_keeps_the_mr_when_the_workspace_is_on_its_branch(self):
        """The ordinary crash-recovery case: the run was working on its own MR's branch, so the draft belongs on
        that MR rather than in a duplicate."""
        pub_cls = await _publish(checkpointed_mr=_mr(source_branch="fix/10"), current_ref="fix/10")

        kwargs = pub_cls.return_value.publish.await_args.kwargs
        assert kwargs["merge_request"] is not None
        assert kwargs["merge_request"].merge_request_id == 449

    async def test_it_still_recovers_when_the_checkpoint_did_not_revive(self, caplog):
        """``DAIVRedisSerializer`` hands back the raw envelope dict when a ``MergeRequest`` fails to reconstruct (a
        schema drift across a deploy). Raising here would discard the work recovery exists to save, so the dict is
        dropped, loudly, and the run still gets a fresh draft MR."""
        with caplog.at_level("ERROR"):
            pub_cls = await _publish(checkpointed_mr={"source_branch": "fix/10"}, current_ref="fix/10")

        kwargs = pub_cls.return_value.publish.await_args.kwargs
        assert kwargs["merge_request"] is None
        assert kwargs["as_draft"] is True
        assert "revived as dict" in caplog.text
        assert "draft recovery failed" not in caplog.text

    async def test_it_publishes_through_the_workspace_the_agent_worked_in(self):
        workspace = FakeWorkspace()

        pub_cls = await _publish(checkpointed_mr=None, current_ref="master", workspace=workspace)

        assert pub_cls.call_args.args[1] is workspace

    async def test_it_hands_the_publisher_the_runs_session_links(self):
        links = AsyncMock()

        pub_cls = await _publish(checkpointed_mr=None, current_ref="master", session_links=links)

        assert pub_cls.call_args.kwargs["session_links"] is links

    async def test_it_hands_the_publisher_the_settings_the_run_resolved(self):
        pub_cls = await _publish(checkpointed_mr=None, current_ref="master")

        assert pub_cls.call_args.kwargs["settings"] is SETTINGS


class TestMergeRequestFromAFork:
    async def test_a_run_on_a_fork_recovers_nothing(self):
        ctx = _ctx(current_ref="main")
        ctx.merge_request = _mr(source_branch="main").model_copy(update={"from_fork": True})

        with patch("automation.agent.publishers.GitChangePublisher") as pub_cls:
            published = await recover_draft(
                ctx,
                _agent({"merge_request": None, "session_id": None}),
                {},
                thread_id="t-1",
                workspace=FakeWorkspace(),
                settings=SETTINGS,
                session_links=None,
            )

        assert published is None
        pub_cls.assert_not_called()

    async def test_a_checkpointed_merge_request_from_a_fork_on_the_checkout_recovers_nothing(self, caplog):
        fork_mr = _mr(source_branch="main").model_copy(update={"from_fork": True})

        with (
            patch("automation.agent.publishers.apublish_submodules", new=AsyncMock(return_value=([], {}))) as subs,
            patch("automation.agent.publishers.GitChangePublisher") as pub_cls,
            caplog.at_level("INFO", logger="daiv.sessions"),
        ):
            published = await recover_draft(
                _ctx(current_ref="main"),
                _agent({"merge_request": fork_mr, "session_id": None}),
                {},
                thread_id="t-1",
                workspace=FakeWorkspace(),
                settings=SETTINGS,
                session_links=None,
            )

        assert published is None
        subs.assert_not_awaited()
        pub_cls.assert_not_called()
        assert "its merge request comes from a fork" in caplog.text
        assert "draft recovery failed" not in caplog.text

    async def test_a_publish_refused_for_a_fork_is_a_refusal_not_a_failure(self, caplog):
        fork_mr = _mr(source_branch="main").model_copy(update={"from_fork": True})

        with (
            patch("automation.agent.publishers.GitChangePublisher") as pub_cls,
            caplog.at_level("INFO", logger="daiv.sessions"),
        ):
            pub_cls.return_value.publish = AsyncMock(side_effect=ForkMergeRequestError(fork_mr))
            published = await recover_draft(
                _ctx(current_ref="main"),
                _agent({"merge_request": None, "session_id": None}),
                {},
                thread_id="t-1",
                workspace=FakeWorkspace(),
                settings=SETTINGS,
                session_links=None,
            )

        assert published is None
        assert "no draft recovered for thread_id=t-1" in caplog.text
        assert "draft recovery failed" not in caplog.text


class TestSandboxMode:
    @staticmethod
    async def _recover(session: SandboxSession, *, publisher) -> tuple[PublishOutcome | None, Mock]:
        agent = _agent({"merge_request": None, "session_id": session.session_id})
        with patch("automation.agent.publishers.GitChangePublisher", publisher):
            published = await recover_draft(
                _ctx(sandbox=sandbox_spec()),
                agent,
                {},
                thread_id="t-1",
                workspace=SandboxWorkspace(session),
                settings=SETTINGS,
                session_links=None,
            )
        return published, agent

    async def test_it_publishes_a_draft_through_the_live_session(self):
        """B7: recovery publishes through the run's live session, without reopening or closing it."""
        client = FakeSandboxClient.opened()
        session_id = client.add_running_session("sess-1")
        created: list = []

        published, agent = await self._recover(
            acquired_session(client, session_id), publisher=publisher_through_workspace(created, publishes=_DRAFT_MR)
        )

        assert published is not None and published.merge_request == _DRAFT_MR
        assert created[0].target == (None, True)
        assert client.calls_to("run_commands") == [(session_id, ("git push origin HEAD",))]
        assert client.method_names() == ["run_commands"]
        agent.aupdate_state.assert_awaited_once_with(config={}, values={"merge_request": _DRAFT_MR})

    async def test_a_failed_publish_reports_no_draft(self, caplog):
        """B7: a publish that raises is logged and reported as no draft, never re-raised."""
        client = FakeSandboxClient.opened()
        session_id = client.add_running_session("sess-1")
        publisher = Mock()
        publisher.return_value.publish = AsyncMock(side_effect=RuntimeError("push rejected"))

        with caplog.at_level("ERROR", logger="daiv.sessions"):
            published, agent = await self._recover(acquired_session(client, session_id), publisher=publisher)

        assert published is None
        agent.aupdate_state.assert_not_awaited()
        assert "draft recovery failed after an agent error for thread_id=t-1" in caplog.text

    async def test_a_run_that_acquired_no_session_recovers_nothing(self):
        """A turn that skipped the sandbox, or failed to acquire it, left no work in one: recovery reads nothing,
        publishes nothing and never calls the sandbox."""
        client = FakeSandboxClient.opened()
        agent = _agent({"merge_request": None})

        with patch("automation.agent.publishers.GitChangePublisher") as publisher:
            published = await recover_draft(
                _ctx(sandbox=sandbox_spec()),
                agent,
                {},
                thread_id="t-1",
                workspace=SandboxWorkspace(SandboxSession(client, sandbox_spec())),
                settings=SETTINGS,
                session_links=None,
            )

        assert published is None
        agent.aget_state.assert_not_awaited()
        publisher.assert_not_called()
        assert client.calls == []


_SIBLING_DRAFT = RepoPublish(
    repo_id="g/mod",
    merge_request=MergeRequest(
        repo_id="g/mod",
        merge_request_id=3,
        source_branch="daiv/fix-x",
        target_branch="main",
        title="t",
        description="d",
        author=_AUTHOR,
        draft=True,
    ),
    published=True,
    current_ref="daiv/fix-x",
)


class TestExtraRepos:
    @staticmethod
    async def _recover(
        *, main_publish, sibling_publishes, workspace=None, session_links=None, on_publish=None
    ) -> tuple[Any, Mock]:
        """Recover a two-repository run whose main publish has ``main_publish`` as its ``side_effect``."""
        ctx = _ctx()
        ctx.extra_repos = (Mock(),)
        agent = _agent({"merge_request": None})
        with (
            patch("automation.agent.publishers.GitChangePublisher") as pub_cls,
            patch("automation.agent.publishers.apublish_extra_repos", sibling_publishes),
        ):
            pub_cls.return_value.publish = AsyncMock(side_effect=main_publish)
            draft = await recover_draft(
                ctx,
                agent,
                {},
                thread_id="t-1",
                workspace=workspace or FakeWorkspace(),
                settings=SETTINGS,
                session_links=session_links,
                on_publish=on_publish,
            )
        return draft, agent

    async def test_recover_draft_publishes_sibling_drafts(self):
        workspace, links = FakeWorkspace(), AsyncMock()
        sibling_publishes = AsyncMock(return_value=[_SIBLING_DRAFT])

        draft, agent = await self._recover(
            main_publish=[Mock(merge_request=None)],
            sibling_publishes=sibling_publishes,
            workspace=workspace,
            session_links=links,
        )

        assert draft is None
        sibling_publishes.assert_awaited_once()
        assert sibling_publishes.await_args.args[1] is workspace
        assert sibling_publishes.await_args.kwargs == {"settings": SETTINGS, "session_links": links, "recovering": True}
        agent.aupdate_state.assert_awaited_once_with(config={}, values={"repo_publishes": [_SIBLING_DRAFT.to_state()]})

    async def test_recovered_sibling_drafts_are_handed_on_as_publish_results(self):
        on_publish = Mock()

        await self._recover(
            main_publish=[Mock(merge_request=None)],
            sibling_publishes=AsyncMock(return_value=[_SIBLING_DRAFT]),
            on_publish=on_publish,
        )

        on_publish.assert_called_once_with(repo_publish_payload(_SIBLING_DRAFT))

    async def test_a_failed_main_recovery_still_recovers_the_siblings(self, caplog):
        with caplog.at_level("ERROR", logger="daiv.sessions"):
            draft, agent = await self._recover(
                main_publish=RuntimeError("push rejected"), sibling_publishes=AsyncMock(return_value=[_SIBLING_DRAFT])
            )

        assert draft is None
        assert "draft recovery failed after an agent error for thread_id=t-1" in caplog.text
        agent.aupdate_state.assert_awaited_once_with(config={}, values={"repo_publishes": [_SIBLING_DRAFT.to_state()]})

    async def test_a_failed_sibling_recovery_keeps_the_main_draft(self, caplog):
        main = Mock(merge_request=_DRAFT_MR, protected_branch_fallback_source=None)
        with caplog.at_level("ERROR", logger="daiv.sessions"):
            draft, agent = await self._recover(
                main_publish=[main], sibling_publishes=AsyncMock(side_effect=RuntimeError("sandbox gone"))
            )

        assert draft is main
        agent.aupdate_state.assert_awaited_once_with(config={}, values={"merge_request": _DRAFT_MR})
        assert "sandbox gone" in caplog.text

    async def test_nothing_landed_anywhere_reports_no_draft(self):
        failed = RepoPublish(repo_id="g/mod", merge_request=None, published=False, current_ref="main", error="boom")

        draft, agent = await self._recover(
            main_publish=[Mock(merge_request=None)], sibling_publishes=AsyncMock(return_value=[failed])
        )

        assert draft is None
        agent.aupdate_state.assert_awaited_once_with(config={}, values={"repo_publishes": [failed.to_state()]})


class TestSubmoduleDrafts:
    @staticmethod
    def _sub(**kwargs) -> RepoPublish:
        return RepoPublish(
            repo_id="g/lib",
            merge_request=None,
            published=True,
            current_ref="",
            pushed_sha="lib-sha",
            submodule_path="libs/lib",
            root_repo_id="owner/repo",
            parent_repo_id="owner/repo",
            **kwargs,
        )

    async def _recover(self, *, main_publish):
        order: list[str] = []
        agent = _agent({"merge_request": None})

        async def submodules(ctx, workspace, handle, *, recovering, **_):
            order.append(f"submodules recovering={recovering}")
            return [self._sub()], {"libs/lib": "lib-sha"}

        async def publish(**kwargs):
            order.append(f"main {dict(kwargs['scope'].record)} draft={kwargs['as_draft']}")
            if isinstance(main_publish, Exception):
                raise main_publish
            return main_publish

        with (
            patch("automation.agent.publishers.apublish_submodules", side_effect=submodules),
            patch("automation.agent.publishers.GitChangePublisher") as pub_cls,
        ):
            pub_cls.return_value.publish = AsyncMock(side_effect=publish)
            await recover_draft(
                _ctx(), agent, {}, thread_id="t-1", workspace=FakeWorkspace(), settings=SETTINGS, session_links=None
            )
        return order, agent

    async def test_submodules_recover_first_and_the_main_draft_records_them(self):
        order, agent = await self._recover(
            main_publish=Mock(
                merge_request=_DRAFT_MR, protected_branch_fallback_source=None, recorded={"libs/lib": "lib-sha"}
            )
        )

        assert order == ["submodules recovering=True", "main {'libs/lib': 'lib-sha'} draft=True"]
        call = next(c for c in agent.aupdate_state.await_args_list if "repo_publishes" in c.kwargs["values"])
        (publish,) = [RepoPublish.from_state(p) for p in call.kwargs["values"]["repo_publishes"]]
        assert publish.recorded_sha == "lib-sha"

    async def test_a_main_draft_that_left_the_branchs_pointer_leaves_its_submodule_unrecorded(self):
        _, agent = await self._recover(
            main_publish=Mock(merge_request=_DRAFT_MR, protected_branch_fallback_source=None, recorded={})
        )

        call = next(c for c in agent.aupdate_state.await_args_list if "repo_publishes" in c.kwargs["values"])
        (publish,) = [RepoPublish.from_state(p) for p in call.kwargs["values"]["repo_publishes"]]
        assert publish.recorded_sha == ""

    async def test_a_failed_main_draft_leaves_its_submodules_unrecorded(self, caplog):
        with caplog.at_level("ERROR", logger="daiv.sessions"):
            _, agent = await self._recover(main_publish=RuntimeError("push rejected"))

        call = next(c for c in agent.aupdate_state.await_args_list if "repo_publishes" in c.kwargs["values"])
        (publish,) = [RepoPublish.from_state(p) for p in call.kwargs["values"]["repo_publishes"]]
        assert publish.recorded_sha == ""
