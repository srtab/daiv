from datetime import timedelta

from django.utils import timezone

import pytest
from sessions.inbox import kinds
from sessions.inbox.render import (
    CONTEXT_HEADER,
    CONTEXT_MAX_CHARS,
    MENTION_REPLY_NOTE,
    QUOTE_MAX_CHARS,
    EventText,
    RunInput,
)
from sessions.models import EventKind, EventState, InboxEvent, QuietReason, Run, SessionOrigin

from accounts.models import User
from automation.agent.synthetic import synthetic_kind, unsigned_words
from tests.unit_tests.sessions.inbox.conftest import amake_event, amake_session, ci_payload, submodule_merged_payload

_START = timezone.now() - timedelta(hours=1)


def _event(kind: str, payload: dict, *, minute: int = 0, **fields) -> InboxEvent:
    """An unsaved event; ``minute`` orders it."""
    defaults = {
        "kind": kind,
        "payload": payload,
        "wake": kind in kinds.WAKING_KINDS,
        "ref": "chore/x",
        "merge_request_iid": 9,
        "state": EventState.TAKEN,
        "created_at": _START + timedelta(minutes=minute),
    }
    return InboxEvent(**(defaults | fields))


def _comment(body: str, **fields) -> InboxEvent:
    return _event(
        EventKind.COMMENT, {"note_id": 1, "body": body, "web_url": "https://mr/9"}, author_username="alice", **fields
    )


class TestCommentsOnTheDiff:
    def test_a_mention_says_where_on_the_diff_it_was_left(self):
        mention = _event(
            EventKind.MENTION,
            {
                "note_id": 1, "body": "@daiv why?", "web_url": "https://mr/9#1", "is_diff": True,
                "location": {"path": "app/x.py", "line": 12, "old_line": False},
            },
            author_username="bob",
        )  # fmt: skip

        assert (
            RunInput([mention])
            .request()
            .startswith("bob mentioned you on line 12 of `app/x.py` in !9 (https://mr/9#1):\n> @daiv why?")
        )

    def test_a_remembered_comment_says_which_file_it_was_left_on(self):
        comment = _event(
            EventKind.COMMENT,
            {
                "note_id": 1, "body": "Shorter.", "web_url": "https://mr/9", "is_diff": True,
                "location": {"path": "CHANGELOG.md", "line": None, "old_line": False},
            },
            author_username="alice",
        )  # fmt: skip

        assert (
            '- Comment by alice on the file `CHANGELOG.md` in !9 (not addressed to you): "Shorter."'
            in RunInput([comment]).context().splitlines()
        )


class TestContext:
    def test_nothing_remembered_renders_nothing(self):
        assert RunInput([_event(EventKind.CI_FAILED, ci_payload())]).context() == ""

    def test_lines_are_oldest_first(self):
        merged = _event(EventKind.MR_MERGED, {"target_branch": "main", "by_username": "sfr"}, minute=2)
        comment = _comment("Looks good once CI is green.", minute=1)

        text = RunInput([comment, merged]).context()

        assert text.splitlines() == [
            CONTEXT_HEADER,
            "",
            '- Comment by alice on !9 (not addressed to you): "Looks good once CI is green."',
            "- !9 was merged into main by sfr.",
        ]

    def test_a_superseded_event_is_shown_with_its_replacement_beneath_it(self):
        failed = _event(
            EventKind.CI_FAILED, ci_payload(830724), state=EventState.SUPERSEDED, subject=kinds.Subject.ci(9)
        )
        passed = _event(
            EventKind.CI_PASSED, ci_payload(830731, status="success", jobs=()), minute=1, subject=kinds.Subject.ci(9)
        )

        lines = RunInput([failed, passed]).context().splitlines()[2:]

        assert lines == [
            "- CI on !9 (branch chore/x): pipeline 830724 FAILED on e96f1f77, jobs: build. "
            "https://gitlab.example/pipelines/830724",
            "  Superseded by pipeline 830731 on e96f1f77: PASSED.",
        ]

    def test_of_remembered_events_about_one_subject_only_the_newest_is_shown_in_its_place(self):
        older = _event(
            EventKind.CI_PASSED, ci_payload(1, status="success", jobs=()), state=EventState.SUPERSEDED, subject="ci:9"
        )
        comment = _comment("Nice.", minute=1)
        newest = _event(EventKind.CI_STOPPED, ci_payload(2, status="manual", jobs=()), minute=2, subject="ci:9")

        assert RunInput([older, comment, newest]).context().splitlines()[2:] == [
            '- Comment by alice on !9 (not addressed to you): "Nice."',
            "- CI on !9 (branch chore/x): pipeline 2 STOPPED (manual) on e96f1f77. https://gitlab.example/pipelines/2",
        ]

    def test_a_remembered_event_a_waking_one_replaced_is_dropped(self):
        passed = _event(
            EventKind.CI_PASSED, ci_payload(1, status="success", jobs=()), state=EventState.SUPERSEDED, subject="ci:9"
        )
        failed = _event(EventKind.CI_FAILED, ci_payload(2), minute=1, subject="ci:9")

        assert RunInput([passed, failed]).context() == ""

    def test_a_replaced_waking_event_keeps_its_chain_without_the_remembered_ones_between(self):
        failed = _event(EventKind.CI_FAILED, ci_payload(1), state=EventState.SUPERSEDED, subject="ci:9")
        passed = _event(
            EventKind.CI_PASSED,
            ci_payload(2, status="success", jobs=()),
            minute=1,
            state=EventState.SUPERSEDED,
            subject="ci:9",
        )
        refailed = _event(EventKind.CI_FAILED, ci_payload(3), minute=2, state=EventState.SUPERSEDED, subject="ci:9")
        newest = _event(EventKind.CI_PASSED, ci_payload(4, status="success", jobs=()), minute=3, subject="ci:9")

        assert RunInput([failed, passed, refailed, newest]).context().splitlines()[2:] == [
            "- CI on !9 (branch chore/x): pipeline 1 FAILED on e96f1f77, jobs: build. https://gitlab.example/pipelines/1",
            "  Superseded by pipeline 3 on e96f1f77: FAILED.",
            "  Superseded by pipeline 4 on e96f1f77: PASSED.",
        ]

    def test_a_foreign_publish_names_and_links_the_publishing_session(self):
        payload = {
            "thread_id": "2b0c",
            "owner_username": "bob",
            "sha": "0a1b2c3dbb",
            "title": "Bump gettext",
            "web_url": "https://daiv.example/sessions/2b0c/",
        }

        assert RunInput([_event(EventKind.FOREIGN_PUBLISH, payload)]).context().splitlines()[2:] == [
            '- bob published 0a1b2c3d to the branch chore/x from their session "Bump gettext" '
            "(https://daiv.example/sessions/2b0c/); this session still owns the merge request."
        ]

    def test_a_foreign_publish_posted_without_the_session_name_still_renders(self):
        payload = {"thread_id": "2b0c", "owner_username": "bob", "sha": "0a1b2c3dbb"}

        assert RunInput([_event(EventKind.FOREIGN_PUBLISH, payload)]).context().splitlines()[2:] == [
            "- bob published 0a1b2c3d to the branch chore/x from a session of their own; this session still owns the "
            "merge request."
        ]

    @pytest.mark.parametrize(
        ("reason", "text"),
        [
            (QuietReason.ALREADY_EXAMINED, "you already examined this commit"),
            (QuietReason.ACCOUNT_INACTIVE, "the service account is inactive"),
        ],
    )
    def test_a_quiet_ci_failure_says_why_the_agent_was_not_woken(self, reason, text):
        quiet = _event(EventKind.CI_FAILED, ci_payload(), wake=False, reason=reason)

        assert RunInput([quiet]).context().endswith(f"You were not asked to act on it: {text}.")

    def test_a_comment_quote_is_cut(self):
        text = RunInput([_comment("x" * (QUOTE_MAX_CHARS + 50))]).context()

        assert f'"{"x" * QUOTE_MAX_CHARS}…"' in text

    def test_over_the_cap_the_oldest_remembered_lines_collapse(self):
        comments = [_comment("c" * 900, minute=minute) for minute in range(12)]
        waking_chain = [
            _event(EventKind.CI_FAILED, ci_payload(1), state=EventState.SUPERSEDED, subject="ci:9", minute=20),
            _event(EventKind.CI_FAILED, ci_payload(2), subject="ci:9", minute=21),
        ]

        text = RunInput([*comments, *waking_chain]).context()

        assert len(text) <= CONTEXT_MAX_CHARS
        collapsed = int(text.splitlines()[2].removeprefix("- ").split(" ")[0])
        assert text.splitlines()[2] == f"- {collapsed} more comment events"
        assert text.count("Comment by alice") == len(comments) - collapsed
        assert "Superseded by pipeline 2" in text


class TestFastForward:
    def _push(self) -> InboxEvent:
        payload = {"before": "e96f1f77aa", "after": "0a1b2c3dbb", "commit_count": 2, "pusher_username": "sfr"}
        return _event(EventKind.BRANCH_PUSHED, payload, subject="branch:chore/x")

    @pytest.mark.parametrize(
        ("result", "sentence"),
        [
            ("advanced", "Your working copy was fast-forwarded."),
            (
                "replaced",
                "The branch was rewritten (rebased or force-pushed), so your working copy was moved to its new head.",
            ),
            ("diverged", "Your working copy could not be fast-forwarded because you have unpublished commits."),
        ],
    )
    def test_the_branch_line_says_whether_the_working_copy_followed(self, result, sentence):
        text = RunInput([self._push()]).context(fast_forward=result, branch="chore/x")

        assert text.splitlines()[-1] == (
            f"- The branch chore/x moved: sfr pushed 2 commits (e96f1f77 → 0a1b2c3d). {sentence}"
        )

    @pytest.mark.parametrize("result", [None, "unchanged"])
    def test_nothing_is_said_when_the_working_copy_did_not_move(self, result):
        text = RunInput([self._push()]).context(fast_forward=result, branch="chore/x")

        assert text.splitlines()[-1].endswith("(e96f1f77 → 0a1b2c3d).")

    def test_a_move_with_no_push_event_gets_a_line_of_its_own(self):
        assert RunInput([]).context(fast_forward="advanced", branch="chore/x").splitlines()[2:] == [
            "- The branch chore/x moved on the remote. Your working copy was fast-forwarded."
        ]

    @pytest.mark.parametrize(
        ("result", "sentence"),
        [
            ("replaced", "Your working copy was moved to the latest commit of the default branch."),
            (
                "diverged",
                "Your working copy could not be moved to the latest commit of the default branch because you have "
                "unpublished commits.",
            ),
        ],
    )
    def test_a_move_to_the_default_branch_is_not_told_as_a_push_to_the_branch_it_left(self, result, sentence):
        push, moved = RunInput([self._push()]).context(fast_forward=result).splitlines()[-2:]

        assert push.endswith("(e96f1f77 → 0a1b2c3d).")
        assert moved == f"- {sentence}"


class TestRequest:
    def test_a_ci_only_run_gets_the_fix_prompt(self):
        text = RunInput([_event(EventKind.CI_FAILED, ci_payload(jobs=("lint", "tests")))]).request()

        assert text.startswith("CI failed on this merge request. Failed jobs: lint, tests. Pipeline: https://")
        assert "explain why instead of guessing" in text

    def test_sections_follow_precedence(self):
        events = [
            _event(EventKind.CI_FAILED, ci_payload(), minute=0),
            _event(EventKind.DELEGATION_FINISHED, {"batch_id": "b", "summary": "Both jobs finished."}, minute=1),
            _event(EventKind.FOLLOW_UP_JOB, {"prompt": "Bump the version", "trigger_type": "api_job"}, minute=2),
            _event(EventKind.MENTION, {"note_id": 1, "body": "@daiv why?", "web_url": "https://mr/9#1"}, minute=3,
                   author_username="bob"),
            _event(EventKind.CHAT_MESSAGE, {"text": "Also add a test", "agui_message_id": "m"}, minute=4),
        ]  # fmt: skip

        sections = RunInput(events).request().split("\n\n")

        assert sections[0] == "Also add a test"
        assert sections[1] == "bob mentioned you on !9 (https://mr/9#1):\n> @daiv why?"
        assert sections[2] == MENTION_REPLY_NOTE
        assert sections[3] == "Bump the version"
        assert sections[4] == "Both jobs finished."
        assert sections[5].startswith("CI failed on this merge request.")

    def test_several_chat_messages_carry_their_times(self):
        first = _event(EventKind.CHAT_MESSAGE, {"text": "one", "agui_message_id": "a"}, minute=0)
        second = _event(EventKind.CHAT_MESSAGE, {"text": "two", "agui_message_id": "b"}, minute=1)

        assert RunInput([first, second]).request() == (
            f"[{first.created_at:%H:%M}] one\n\n[{second.created_at:%H:%M}] two"
        )

    def test_a_mention_quote_is_cut(self):
        mention = _event(EventKind.MENTION, {"note_id": 1, "body": "m" * 2000, "web_url": "u"}, author_username="bob")

        assert f"> {'m' * QUOTE_MAX_CHARS}…" in RunInput([mention]).request()

    def test_remembered_and_superseded_events_are_not_requests(self):
        superseded = _event(EventKind.CI_FAILED, ci_payload(1), state=EventState.SUPERSEDED)
        quiet = _event(EventKind.CI_FAILED, ci_payload(2), wake=False)
        chat = _event(EventKind.CHAT_MESSAGE, {"text": "hi", "agui_message_id": "a"})

        assert RunInput([superseded, quiet, chat]).request() == "hi"

    def test_a_leg_follow_up_is_its_prompt(self):
        follow_up = _event(EventKind.LEG_FOLLOW_UP, {"prompt": "Make the failing test pass", "batch_id": "b"})
        quiet = _event(EventKind.CI_FAILED, ci_payload(2), wake=False)

        assert RunInput([quiet, follow_up]).request() == "Make the failing test pass"

    def test_a_merge_request_job_is_its_prompt_from_its_requester_answered_on_the_merge_request(self):
        payload = {"prompt": "/code-review", "trigger_type": "api_job"}
        job = _event(EventKind.MERGE_REQUEST_JOB, payload, author_username="pusher")

        assert RunInput([job]).request() == (
            "/code-review\n\npusher sent this as a job on !9. Reply as you would on the merge request; your final "
            "message is posted there."
        )
        assert EventText(job).summary() == "/code-review"

    def test_a_merge_request_job_never_names_its_sender_by_their_daiv_username(self):
        payload = {"prompt": "/code-review", "trigger_type": "api_job"}
        job = _event(EventKind.MERGE_REQUEST_JOB, payload, author_username="", author=User(username="alex"))

        assert RunInput([job]).request().startswith("/code-review\n\nThis was sent as a job on !9.")


class TestRequests:
    def test_are_each_waking_event_in_its_senders_words_in_precedence_order(self):
        events = [
            _event(EventKind.CI_FAILED, ci_payload(), minute=0),
            _event(EventKind.FOLLOW_UP_JOB, {"prompt": "Bump it"}, minute=1),
            _event(EventKind.MERGE_REQUEST_JOB, {"prompt": "/code-review", "trigger_type": "api_job"}, minute=2),
            _event(EventKind.MENTION, {"note_id": 1, "body": "@daiv /plan", "web_url": "u"}, minute=3),
            _event(EventKind.CHAT_MESSAGE, {"text": "one"}, minute=4),
            _event(EventKind.CHAT_MESSAGE, {"text": "two"}, minute=5),
            _event(EventKind.CHAT_MESSAGE, {"text": "gone"}, minute=6, state=EventState.SUPERSEDED),
            _comment("just talking"),
        ]

        requests = RunInput(events).requests

        assert requests[:3] == ("one", "two", "@daiv /plan")
        assert sorted(requests[3:]) == ["", "/code-review", "Bump it"]


class TestEventText:
    def test_a_finished_delegation_says_how_many_jobs_succeeded(self):
        payload = {"batch_id": "b", "summary": "…", "succeeded": 2, "total": 3}

        assert EventText(_event(EventKind.DELEGATION_FINISHED, payload)).summary() == "2 of 3 succeeded"

    def test_a_leg_follow_up_is_summarised_by_its_prompt(self):
        payload = {"prompt": "Make the failing test pass", "batch_id": "b"}

        assert EventText(_event(EventKind.LEG_FOLLOW_UP, payload)).summary() == "Make the failing test pass"

    def test_a_foreign_publish_names_the_publishing_session_and_leaves_its_link_to_the_row(self):
        payload = {
            "thread_id": "2b0c",
            "owner_username": "bob",
            "sha": "0a1b2c3dbb",
            "title": "Bump gettext",
            "web_url": "https://daiv.example/sessions/2b0c/",
        }

        assert EventText(_event(EventKind.FOREIGN_PUBLISH, payload)).summary() == (
            'bob published 0a1b2c3d to the branch chore/x from their session "Bump gettext"; this session still owns '
            "the merge request."
        )


@pytest.mark.django_db(transaction=True)
class TestRenderInput:
    async def test_the_context_is_a_hidden_synthetic_message_before_the_request(self):
        session = await amake_session()
        run = await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.CHAT, repo_id=session.repo_id, message_id="msg-7"
        )
        await amake_event(session, EventKind.CHAT_MESSAGE, run=run, state=EventState.TAKEN)
        await amake_event(session, EventKind.MR_MERGED, run=run, state=EventState.TAKEN, merge_request_iid=9)

        rendered = (await RunInput.aof_run(run)).render(run)

        assert synthetic_kind(rendered.context) == "inbox"
        assert "!9 was merged into main" in rendered.context.content
        assert rendered.request.id == "msg-7"
        assert rendered.messages == (rendered.context, rendered.request)

    async def test_a_leg_follow_up_is_the_request_after_the_remembered_events(self):
        session = await amake_session()
        run = await Run.objects.acreate(session=session, trigger_type=SessionOrigin.DELEGATED_JOB, repo_id="r")
        await amake_event(
            session,
            EventKind.BRANCH_PUSHED,
            run=run,
            state=EventState.TAKEN,
            payload={"before": "a" * 8, "after": "b" * 8, "commit_count": 1, "pusher_username": "bob"},
        )
        await amake_event(
            session,
            EventKind.LEG_FOLLOW_UP,
            run=run,
            state=EventState.TAKEN,
            payload={"prompt": "Make the failing test pass", "batch_id": "b"},
        )

        input_ = await RunInput.aof_run(run)
        rendered = input_.render(run)

        assert input_.request() == "Make the failing test pass"
        assert rendered.request.content == "Make the failing test pass"
        assert "bob pushed 1 commit" in rendered.context.content
        assert rendered.messages == (rendered.context, rendered.request)

    async def test_no_context_is_sent_when_there_is_nothing_to_report(self):
        session = await amake_session()
        run = await Run.objects.acreate(session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id="r")
        await amake_event(session, EventKind.CI_FAILED, run=run, state=EventState.TAKEN)

        rendered = (await RunInput.aof_run(run)).render(run)

        assert rendered.context is None
        assert rendered.messages == (rendered.request,)


class TestSiblingRepository:
    """An event about another repository of a multi-repository session names it; one about the session's own does
    not."""

    def test_a_ci_failure_on_it_asks_for_a_fix_naming_the_merge_request_and_its_repository(self):
        request = RunInput([_event(EventKind.CI_FAILED, ci_payload(), repo_id="group/lib")]).request()

        assert request.startswith("CI failed on the merge request group/lib!9. Failed jobs: build.")

    def test_its_mention_names_its_merge_request_with_the_repository(self):
        mention = _event(
            EventKind.MENTION, {"note_id": 1, "body": "why?", "web_url": "https://mr/9"}, repo_id="group/lib",
            author_username="alice",
        )  # fmt: skip

        assert "alice mentioned you on group/lib!9 (https://mr/9)" in RunInput([mention]).request()

    def test_its_remembered_events_name_the_repository_beside_the_merge_request_and_branch(self):
        passed = _event(EventKind.CI_PASSED, ci_payload(status="success", jobs=()), repo_id="group/lib", ref="daiv/lib")
        pushed = _event(
            EventKind.BRANCH_PUSHED,
            {"before": "a" * 8, "after": "b" * 8, "commit_count": 1, "pusher_username": "bob"},
            repo_id="group/lib", ref="daiv/lib", minute=1,
        )  # fmt: skip

        assert EventText(passed).describe().startswith("CI on group/lib!9 (branch daiv/lib): pipeline")
        assert EventText(pushed).describe().startswith("The branch daiv/lib of group/lib moved: bob pushed 1 commit")

    def test_results_of_the_same_iid_in_two_repositories_each_keep_their_line(self):
        main = _event(EventKind.CI_PASSED, ci_payload(1, status="success", jobs=()), wake=False, subject="ci:9")
        sibling = _event(
            EventKind.CI_PASSED, ci_payload(2, status="success", jobs=()), wake=False, subject="ci:9",
            repo_id="group/lib", minute=1,
        )  # fmt: skip

        context = RunInput([main, sibling]).context()

        assert "- CI on !9 (branch chore/x): pipeline 1 PASSED" in context
        assert "- CI on group/lib!9 (branch chore/x): pipeline 2 PASSED" in context


class TestSubmoduleMerged:
    def _event(self, **fields) -> InboxEvent:
        return _event(
            EventKind.SUBMODULE_MERGED,
            submodule_merged_payload(merged_sha="1a2b3c4d5e6f"),
            repo_id="group/core",
            merge_request_iid=12,
            **fields,
        )

    def test_a_run_it_alone_woke_gets_daivs_prompt_from_its_payload(self):
        assert RunInput([self._event()]).request() == (
            "The merge request `group/core!12` for the submodule `libs/core` was merged as commit `1a2b3c4`, which "
            "doesn't contain the commit this repository records. The harness records `1a2b3c4` for `libs/core` when "
            "your turn ends, if this branch still records DAIV's commit, and reports the outcome itself. Change "
            "nothing else; reply in one sentence that the submodule's merge request was merged."
        )

    def test_it_reads_on_the_session_page_as_the_merge(self):
        assert (
            EventText(self._event()).summary() == "group/core!12 for the submodule `libs/core` was merged as 1a2b3c4."
        )

    def test_it_comes_after_a_ci_fix(self):
        ci = _event(EventKind.CI_FAILED, ci_payload(), minute=1)

        sections = RunInput([self._event(), ci]).request().split("\n\n")

        assert sections[0].startswith("CI failed on this merge request.")
        assert sections[-1].startswith("The merge request `group/core!12` for the submodule")


class TestUnsigned:
    def test_the_request_carries_the_words_of_each_event_without_a_sender(self):
        events = [
            _event(EventKind.MENTION, {"note_id": 1, "body": "@daiv fix it", "web_url": "u"}, author_username="bob"),
            _event(EventKind.MERGE_REQUEST_JOB, {"prompt": "/code-review"}, minute=1, author_username="pusher"),
            _event(EventKind.CHAT_MESSAGE, {"text": "one"}, minute=2),
            _event(EventKind.CHAT_MESSAGE, {"text": "two"}, minute=3),
            _comment("just talking"),
        ]

        request = RunInput(events).render(Run(ref="main")).request

        assert unsigned_words(request) == "one\n\ntwo\n\n@daiv fix it\n\n/code-review"
        assert "bob" in request.content

    def test_a_request_daiv_words_carries_nothing_more(self):
        request = RunInput([_event(EventKind.CI_FAILED, ci_payload())]).render(Run(ref="main")).request

        assert request.additional_kwargs == {}
        assert unsigned_words(request).startswith("CI failed on this merge request.")
