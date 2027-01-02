import pytest

from automation.agent.git_state import (
    RepoPublish,
    checkpointed_merge_request,
    checkpointed_repo_publishes,
    effective_merge_request,
)
from codebase.base import MergeRequestDiffStats
from tests.unit_tests.automation.agent.conftest import make_merge_request


class TestEffectiveMergeRequest:
    """The single decision behind every publish target: ``GitMiddleware`` for the turn-end publish
    and ``sessions.executor.recovery.recover_draft`` for the post-crash draft."""

    def test_prefers_the_context_mr(self):
        """MR-scope runs clone the MR's own source branch, so the context MR is authoritative even
        when the clone's recorded ref is something else (a commit-pinned clone records a SHA)."""
        context_mr = make_merge_request(merge_request_id=1, source_branch="a")
        state_mr = make_merge_request(merge_request_id=2, source_branch="b")

        assert effective_merge_request(context_mr=context_mr, state_mr=state_mr, current_ref="b") is context_mr

    def test_uses_the_state_mr_while_the_workspace_is_on_its_branch(self):
        state_mr = make_merge_request(merge_request_id=2, source_branch="feat/x")

        assert effective_merge_request(context_mr=None, state_mr=state_mr, current_ref="feat/x") is state_mr

    def test_drops_a_state_mr_whose_branch_the_workspace_is_not_on(self):
        """The whole point: pushing this run's commit onto that branch makes it a sibling of the
        branch's tip, not a descendant — a non-fast-forward that rebases into a conflict."""
        state_mr = make_merge_request(merge_request_id=2, source_branch="feat/x")

        assert effective_merge_request(context_mr=None, state_mr=state_mr, current_ref="main") is None

    def test_none_when_there_is_no_mr_at_all(self):
        assert effective_merge_request(context_mr=None, state_mr=None, current_ref="main") is None


class TestCheckpointedMergeRequest:
    """One reader for ``state["merge_request"]``, two policies: the middleware fails the run loud,
    the crash-recovery path degrades rather than discard the work it exists to save."""

    def test_it_passes_a_revived_model_through(self):
        mr = make_merge_request(merge_request_id=1, source_branch="a")

        assert checkpointed_merge_request({"merge_request": mr}, strict=True) is mr
        assert checkpointed_merge_request({}, strict=True) is None

    def test_strict_raises_on_a_value_that_did_not_revive(self, caplog):
        """``DAIVRedisSerializer`` returns the raw ``lc:2`` envelope when reconstruction fails."""
        envelope = {"lc": 2, "type": "constructor", "id": ["codebase.base", "MergeRequest"], "kwargs": {}}

        with caplog.at_level("ERROR"), pytest.raises(TypeError, match="expected MergeRequest"):
            checkpointed_merge_request({"merge_request": envelope}, strict=True)

        assert "revived as dict" in caplog.text

    def test_lenient_drops_it_loudly_instead(self, caplog):
        with caplog.at_level("ERROR"):
            assert checkpointed_merge_request({"merge_request": {"source_branch": "a"}}, strict=False) is None

        assert "revived as dict" in caplog.text


def test_checkpointed_repo_publishes_skips_unreadable_items(caplog):
    readable = RepoPublish(
        repo_id="g/mod", merge_request=make_merge_request(repo_id="g/mod"), published=True, current_ref="f"
    ).to_state()
    state = {
        "repo_publishes": [
            {"no_repo_id": True},
            "not-a-dict",
            readable,
            {"repo_id": "g/bad", "merge_request": {"unexpected": 1}},
        ]
    }

    with caplog.at_level("ERROR"):
        publishes = checkpointed_repo_publishes(state)

    assert [rp.repo_id for rp in publishes] == ["g/mod"]
    assert "repo_id=g/bad" in caplog.text
    assert checkpointed_repo_publishes({"repo_publishes": "nope"}) == []


def test_a_repo_publish_round_trips_its_diff_stats():
    stats = MergeRequestDiffStats(lines_added=12, lines_removed=3, files_changed=2)
    rp = RepoPublish(repo_id="g/mod", merge_request=None, published=True, current_ref="b", diff_stats=stats)

    assert RepoPublish.from_state(rp.to_state()).diff_stats == stats


def test_a_repo_publish_checkpointed_before_diff_stats_reads_none():
    state = {"repo_id": "g/mod", "merge_request": None, "published": False, "current_ref": ""}

    assert RepoPublish.from_state(state).diff_stats is None


def test_repo_publish_round_trips_outcome_fields():
    rp = RepoPublish(
        repo_id="srtab/daiv",
        merge_request=None,
        published=False,
        current_ref="b",
        error="x",
        error_kind="conflicts",
        conflicted_paths=("a.py", "b.py"),
        created_merge_request=True,
    )

    assert RepoPublish.from_state(rp.to_state()) == rp


def test_repo_publish_reads_a_state_without_outcome_fields():
    rp = RepoPublish.from_state({"repo_id": "srtab/daiv", "merge_request": None, "published": True, "current_ref": "b"})

    assert (rp.created_merge_request, rp.error_kind, rp.conflicted_paths) == (False, None, ())


def test_a_submodule_publish_round_trips_its_placement_and_what_it_kept_out():
    from automation.agent.workspace.git_manager import KeptOut, KeptOutSubmodule
    from codebase.clients.checkout import PublishBlock

    kept_out = KeptOut(
        lfs_paths=("a.bin",),
        submodules=(
            KeptOutSubmodule(path="vendor/x", block=PublishBlock.PERSON_NO_WRITE, changed_files=("f",), more=2),
        ),
        unreadable_paths=("pgdata/",),
    )
    publish = RepoPublish(
        repo_id="g/lib",
        merge_request=None,
        published=True,
        current_ref="daiv/fix",
        kept_out=kept_out,
        submodule_path="libs/lib",
        root_repo_id="g/app",
        parent_repo_id="g/app",
        recorded_sha="a" * 40,
    )

    assert RepoPublish.from_state(publish.to_state()) == publish


def test_a_state_from_before_submodules_loads_with_empty_placement():
    publish = RepoPublish.from_state({"repo_id": "g/mod", "merge_request": None, "published": False})

    assert (publish.kept_out, publish.submodule_path, publish.root_repo_id) == (None, "", "")
    assert (publish.parent_repo_id, publish.recorded_sha) == ("", "")
