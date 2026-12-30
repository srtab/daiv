from types import SimpleNamespace

import pytest
from sessions.executor.lock import Wait, WorkerShutdownError
from sessions.merge_request_runs.addressor import CommentsAddressorManager

from automation.agent.hooks.replies import PromptHooksNeverStartedError
from automation.agent.validators import AgentConfigurationError
from codebase.base import MergeRequest, User
from core.constants import BOT_NAME, PROMPT_HOOKS_NEVER_STARTED_MESSAGE
from tests.unit_tests.translation_stub import catalog, shipped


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


@pytest.mark.usefixtures("portuguese_default")
class TestPostsInTheInstanceDefault:
    PT = shipped("agent_sessions", "core")

    def test_cannot_run_yet(self, captured_client):
        with catalog(self.PT, code="pt"):
            _manager("t-1")._said_cannot_run_yet(AgentConfigurationError("no model"), author="alice")

        body = captured_client.create_merge_request_comment.call_args.args[2]
        assert body == self.PT["@%(author)s I can't run yet: %(reason)s"] % {"author": "alice", "reason": "no model"}

    @pytest.mark.parametrize("noun", ["issue", "merge request", "pull request"])
    def test_the_restart_note_names_what_it_was_working_on(self, stub_base_init, noun):
        with catalog(self.PT, code="pt"):
            message = _manager("t-1")._failure_message(WorkerShutdownError(), noun)

        restarted = f"%(bot_name)s was restarted while working on this {noun}, so it stopped before it finished."
        assert message == self.PT[restarted] % {"bot_name": BOT_NAME}

    def test_a_message_no_hook_could_check_is_asked_for_again(self, stub_base_init):
        with catalog(self.PT, code="pt"):
            message = _manager("t-1")._failure_message(PromptHooksNeverStartedError(), "issue")

        assert message == self.PT[PROMPT_HOOKS_NEVER_STARTED_MESSAGE]

    def test_the_question_footer(self, captured_client):
        outcome = SimpleNamespace(agent_result={"question": object()}, response_text="Which one?")

        with catalog(self.PT, code="pt"):
            comment = _manager("t-1")._question_comment(outcome, asker="bob")

        footer = self.PT["@%(asker)s, reply mentioning @%(bot_username)s with your answer."]
        assert comment == f"Which one?\n\n{footer % {'asker': 'bob', 'bot_username': 'daiv-bot'}}"
