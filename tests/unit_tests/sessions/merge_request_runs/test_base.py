from sessions.executor.lock import Wait
from sessions.merge_request_runs.addressor import CommentsAddressorManager

from codebase.base import MergeRequest, User


def _manager(thread_id: str) -> CommentsAddressorManager:
    return CommentsAddressorManager(
        repo_id="owner/repo",
        merge_request=MergeRequest(
            repo_id="owner/repo",
            merge_request_id=42,
            source_branch="feature",
            target_branch="main",
            title="t",
            description="d",
            author=User(id=1, username="alice"),
        ),
        thread_id=thread_id,
    )


class TestLockPolicy:
    def test_a_run_without_a_run_row_waits_for_the_slot_under_an_id_of_its_own(self, stub_base_init):
        first, second = _manager("t-1")._lock_policy(None), _manager("t-1")._lock_policy(None)

        assert isinstance(first, Wait)
        assert first.holder_id.startswith("webhook-")
        assert first.holder_id != second.holder_id

    def test_a_run_waits_for_the_slot_under_its_run_id_so_it_can_be_stopped(self, stub_base_init):
        policy = _manager("t-1")._lock_policy("run-9")

        assert isinstance(policy, Wait)
        assert policy.holder_id == "run-9"


class TestClaimUnableNote:
    def test_only_the_first_claim_posts(self, stub_base_init):
        manager = _manager("t-1")

        assert manager._claim_unable_note() is True
        assert manager._claim_unable_note() is False
