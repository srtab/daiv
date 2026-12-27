"""The ``delegate_jobs`` tool: fan tailored sub-jobs out, to other repositories or to new sessions on this one, and end
the turn; the run executor's ``JobDelegator`` starts them and resumes the session once they have all finished.
``check_delegated_jobs`` and ``cancel_delegated_jobs`` follow and cancel them, and are deferred like any tool outside
``ALWAYS_LOADED_TOOLS``.

Bound unless a repository turns ``orchestration.enabled`` off in ``.daiv.yml``; its system prompt carries the
coordinator workflow, so no repository needs a skill for it.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from typing import TYPE_CHECKING, Annotated, Any

from langchain.agents.middleware import AgentMiddleware
from langchain.tools import ToolRuntime  # noqa: TC002
from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field

from automation.agent.context import RuntimeCtx  # noqa: TC001
from automation.agent.delegation import (
    CANCEL_DELEGATED_JOBS_TOOL_NAME,
    CHECK_DELEGATED_JOBS_TOOL_NAME,
    DELEGATE_JOBS_TOOL_NAME,
    MAX_DELEGATED_TARGETS,
    Checkout,
    DelegatedTarget,
    DelegationError,
)
from automation.agent.references import MAX_REFS_PER_SUBMISSION, RefIn
from codebase.base import RepoId  # noqa: TC001 - runtime type for the tool schema

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware import ModelRequest, ModelResponse

    from automation.agent.delegation import CancelResult, DelegationResult, JobDelegator

logger = logging.getLogger("daiv.tools")

NO_CHANGE_CONVENTION = "If there is nothing to change, reply saying so and make no changes."


class DelegateTarget(BaseModel):
    repo_id: RepoId = Field(
        description="The repository the leg works on; this repository's own for a sub-session here."
    )
    ref: str | None = Field(
        default=None,
        description=(
            "Branch the leg starts from and its merge request targets; omit for the default branch, or give your "
            "current branch to build on your work."
        ),
    )
    prompt: str = Field(
        min_length=1,
        description=(
            "Self-contained instruction for this leg. It sees only this text, not your conversation, the request or "
            f"your tool results, so include everything it needs. End with: '{NO_CHANGE_CONVENTION}'"
        ),
    )
    references: list[RefIn] = Field(
        default_factory=list,
        max_length=MAX_REFS_PER_SUBMISSION,
        description=(
            "Issues or tickets to link into the leg's merge request, e.g. the Sentry issue it fixes; relation "
            "`closes` resolves it on merge where the provider supports it."
        ),
    )
    thread_id: str | None = Field(
        default=None,
        description=(
            "A leg's session id, from a resume or from `check_delegated_jobs`, to continue that leg in its own "
            "session, on its branch and merge request, instead of starting a new one. Omit `ref`, and give the leg's "
            "`repo_id`."
        ),
    )


DELEGATE_JOBS_DESCRIPTION = f"""\
Delegate tailored sub-jobs, on this repository or on others, and return without waiting.

Each target runs as an independent job in a session of its own, sees only its `prompt`, and publishes to a new \
branch and merge request of its own. A target with a `thread_id` is a leg follow-up instead: it continues that leg \
in its own session, with its earlier conversation, and pushes to its branch and merge request. Once every started \
leg has finished, you are resumed with a summary of all of them.

- `goal`: one line naming the overall objective; it titles the batch and is never sent to a leg.
- `targets`: 1-{MAX_DELEGATED_TARGETS} entries of `{{repo_id, ref?, prompt, references?, thread_id?}}`. `ref` is \
the branch the leg starts from and its merge request targets: omit it for the default branch, or give your current \
branch to build on your work, and that leg starts once your turn ends. `references` link issues or tickets into the \
leg's merge request.

Returns JSON: `{{"batch_id", "started": [{{repo_id, ref, thread_id, session_url, starts_after_this_turn, \
leg_follow_up}}], "failed": [{{repo_id, ref, error, still_runs, thread_id}}]}}`. A failed leg with `still_runs` \
started but cannot be followed: it may still open a merge request, so never redo its work."""

CHECK_DELEGATED_JOBS_DESCRIPTION = f"""\
Report where the sub-jobs you delegated with `{DELEGATE_JOBS_TOOL_NAME}` stand: each leg's status, session, branch, \
merge request and reply.

- `batch_id`: the batch `{DELEGATE_JOBS_TOOL_NAME}` returned; omit it for this session's latest batches.

Returns JSON: `{{"batches": [{{batch_id, finished, legs: [{{repo_id, ref, thread_id, session_url, status, branch, \
merge_request_url, reply, leg_follow_up}}]}}]}}`. A leg's `status` is `queued`, `running`, `stopping` (cancelled, \
but still running), `succeeded`, `failed`, `cancelled`, `started, but DAIV lost track of it`, which may still open a \
merge request, or `not run: its merge request was merged` or `not run: its merge request was closed`, a leg \
follow-up that stopped at its start. A leg that served several batches appears under each, once per run. `reply` \
is up to 4,000 characters when you name a `batch_id` and 1,000 for the latest batches; a reply cut short ends by \
saying so and naming the leg's session.

Check when the user asks how the work is going, or when you need a finished leg's result before the batch resumes \
you. Never call it to wait for legs: you are resumed once every leg of a batch has finished."""

CANCEL_DELEGATED_JOBS_DESCRIPTION = f"""\
Cancel sub-jobs you delegated with `{DELEGATE_JOBS_TOOL_NAME}` that have not finished: a queued leg never starts, \
and a running one is `stopping` until it stops, within seconds.

- `batch_id`: the batch `{DELEGATE_JOBS_TOOL_NAME}` returned.
- `thread_ids`: the `thread_id` of each leg to cancel; omit them to cancel every unfinished leg of the batch. It may \
name a leg follow-up of the batch: a waiting one never starts, and a running one stops as a leg does.

Cancel only when the user asks you to, or when the work a leg does is no longer wanted. A running leg may push to \
its branch or open a merge request before it stops, even if its `merge_request_url` stays empty: give the user its \
`session_url` when you report.

Returns JSON: `{{"batch_id", "finished", "cancelled": [thread_id], "legs": [...], "note"}}`, with `legs` as \
`{CHECK_DELEGATED_JOBS_TOOL_NAME}` reports them; the note says whether the batch still resumes you."""

DELEGATE_JOBS_SYSTEM_PROMPT = f"""\
## Delegating sub-jobs (`{DELEGATE_JOBS_TOOL_NAME}`)

`{DELEGATE_JOBS_TOOL_NAME}` starts independent jobs (legs), on this repository or on others, and resumes you once \
they have all finished. Each leg runs in a session of its own, with a fresh clone, its own context and budget and \
its repository's configuration, and publishes to a new branch and merge request of its own.

Pick the tool by the size and the destination of the work:
- `task` (subagents): focused or parallel work that fits in this turn and this workspace.
- `{DELEGATE_JOBS_TOOL_NAME}` on this repository: work too big for this turn, or a separate change that deserves a \
merge request of its own, such as one fix per finding of a triage.
- `{DELEGATE_JOBS_TOOL_NAME}` on other repositories: work that belongs there.

Delegate what the request calls for. For a problem you came across on the way, propose the fix first and delegate \
it once the user agrees.

A leg's `ref` decides where its merge request lands. Omit it for the default branch, for a change that stands on its \
own. Give your current branch, even the default one, to build on your work: that leg starts once your turn ends, \
from the branch this turn publishes to, and when you are resumed you can merge its branch into yours or leave its \
merge request for review.

A leg follow-up (a target with `thread_id`) never names `ref`: it works on the leg's own branch, or opens one when \
the leg has none. Follow up only a leg that has finished; one still working is refused, and you are resumed when it \
finishes.

1. Decide what each leg must do. Any routing rules for this setup live in AGENTS.md.
2. Call `{DELEGATE_JOBS_TOOL_NAME}` once, with a prompt tailored to each leg. A leg sees only its prompt, so put \
everything it needs in it, and end it with: "{NO_CHANGE_CONVENTION}" Link the issue or ticket a leg works on with its \
`references`.
3. If `started` is not empty, state your plan and end your turn. Do not poll or wait: you are resumed automatically, \
with each leg's status, branch, merge request and reply, once they have all finished.
4. If `started` is empty, no resume will come: deal with the failures in this turn. Never redo the work of a \
failed leg with `still_runs`; it runs anyway.
5. When resumed, check the outcome and report it where the request came from. When a leg's own work is incomplete \
or wrong, follow it up with its `thread_id`. It continues in its session and pushes to its merge request, and you get \
one merge request per leg, not two. Delegate a new leg for work that stands apart from every leg's. You are resumed \
again either way.

`{CHECK_DELEGATED_JOBS_TOOL_NAME}` reports where your batches stand, when the user asks or you need a finished leg's \
result before the resume; never call it to wait for them. `{CANCEL_DELEGATED_JOBS_TOOL_NAME}` stops legs that have \
not finished, when the user asks or the work is no longer wanted; a batch whose every leg you cancelled resumes \
nothing."""

_NOTHING_STARTED_NOTE = "No sub-job is running and no resume will come: deal with the failures in this turn."
_UNTRACKED_NOTE = (
    "No resume will come. A leg with `still_runs` runs anyway and may open a merge request: never redo its work. "
    "Deal with the other failures in this turn."
)
_INTERNAL_FAILURE = (
    "The call failed on DAIV's side (not a problem with the request). Do not retry; report it in your final response."
)
_NO_BATCHES_NOTE = "This session has delegated no sub-jobs."
_NAMED_LEGS_DONE_NOTE = "Nothing was cancelled: the legs you named had already finished or been cancelled."
_BATCH_DONE_NOTE = "Nothing was cancelled: every leg of this batch had already finished or been cancelled."
_NO_RESUME_NOTE = (
    "Every leg of this batch is cancelled or stopping: no resume will come for it, unless a stopping leg finishes "
    "before it stops."
)
_RESUMED_AFTER_THE_REST_NOTE = "You are resumed once the legs still queued, running or stopping have finished."
_RESUMED_AFTER_THIS_TURN_NOTE = "The batch has finished: you are resumed with its summary once this turn ends."


class DelegateJobsMiddleware(AgentMiddleware):
    """Adds ``delegate_jobs``, ``check_delegated_jobs`` and ``cancel_delegated_jobs``, which hand their calls to
    ``delegator``, and the coordinator workflow prompt."""

    def __init__(self, *, delegator: JobDelegator) -> None:
        self._delegator = delegator
        self.tools = [self._build_delegate_tool(), self._build_check_tool(), self._build_cancel_tool()]

    def _build_delegate_tool(self) -> BaseTool:
        @tool(DELEGATE_JOBS_TOOL_NAME, description=DELEGATE_JOBS_DESCRIPTION)
        async def delegate_jobs_tool(
            goal: str,
            targets: list[DelegateTarget],
            # Not `ToolRuntime[RuntimeCtx]`: pydantic would walk all of `RuntimeCtx` on every agent build.
            runtime: ToolRuntime[Any],
        ) -> str:
            """Start one independent job per target and return the batch it made."""
            return await _guarded(DELEGATE_JOBS_TOOL_NAME, self._adelegate(goal, targets, runtime))

        return delegate_jobs_tool

    def _build_check_tool(self) -> BaseTool:
        @tool(CHECK_DELEGATED_JOBS_TOOL_NAME, description=CHECK_DELEGATED_JOBS_DESCRIPTION)
        async def check_delegated_jobs_tool(
            batch_id: Annotated[str, "The batch to report; omit it for this session's latest batches."] = "",
        ) -> str:
            """Report the legs of the batches this session delegated."""
            return await _guarded(CHECK_DELEGATED_JOBS_TOOL_NAME, self._acheck(batch_id.strip()))

        return check_delegated_jobs_tool

    def _build_cancel_tool(self) -> BaseTool:
        @tool(CANCEL_DELEGATED_JOBS_TOOL_NAME, description=CANCEL_DELEGATED_JOBS_DESCRIPTION)
        async def cancel_delegated_jobs_tool(
            batch_id: Annotated[str, f"The batch `{DELEGATE_JOBS_TOOL_NAME}` returned."],
            thread_ids: Annotated[
                list[str] | None, "The legs to cancel, by `thread_id`; omit them to cancel every unfinished leg."
            ] = None,
        ) -> str:
            """Cancel the unfinished legs of a batch this session delegated."""
            return await _guarded(CANCEL_DELEGATED_JOBS_TOOL_NAME, self._acancel(batch_id.strip(), thread_ids or []))

        return cancel_delegated_jobs_tool

    async def _adelegate(self, goal: str, targets: list[DelegateTarget], runtime: ToolRuntime[RuntimeCtx]) -> str:
        repo = runtime.context.repo
        result = await self._delegator.adelegate(
            checkout=Checkout(repo_id=repo.repo_id, ref=repo.ref),
            goal=goal.strip(),
            targets=[
                DelegatedTarget(
                    repo_id=t.repo_id,
                    ref=(t.ref or "").strip(),
                    prompt=t.prompt.strip(),
                    references=tuple(t.references),
                    thread_id=(t.thread_id or "").strip(),
                )
                for t in targets
            ],
        )
        return delegation_payload(result)

    async def _acheck(self, batch_id: str) -> str:
        batches = await self._delegator.astatus(batch_id=batch_id or None)
        payload: dict[str, object] = {"batches": [asdict(batch) for batch in batches]}
        if not batches:
            payload["note"] = _NO_BATCHES_NOTE
        return json.dumps(payload, ensure_ascii=False)

    async def _acancel(self, batch_id: str, thread_ids: list[str]) -> str:
        named = [thread_id.strip() for thread_id in thread_ids if thread_id.strip()]
        result = await self._delegator.acancel(batch_id=batch_id, thread_ids=named)
        note = _cancel_note(result, named=bool(named))
        payload = {**asdict(result.batch), "cancelled": result.cancelled, "note": note}
        return json.dumps(payload, ensure_ascii=False)

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        system_prompt = f"{request.system_prompt}\n\n" if request.system_prompt else ""
        return await handler(request.override(system_prompt=system_prompt + DELEGATE_JOBS_SYSTEM_PROMPT))


def delegation_payload(result: DelegationResult) -> str:
    """What the ``delegate_jobs`` tool answers for ``result``."""
    payload = asdict(result)
    if not result.started:
        payload["note"] = _UNTRACKED_NOTE if any(leg.still_runs for leg in result.failed) else _NOTHING_STARTED_NOTE
    return json.dumps(payload, ensure_ascii=False)


async def _guarded(tool_name: str, call: Awaitable[str]) -> str:
    """``call``'s answer, or the reason a refused call gives; an unexpected failure is logged and reported as DAIV's."""
    try:
        return await call
    except DelegationError as exc:
        return json.dumps({"error": str(exc)})
    except Exception:
        logger.exception("%s: unexpected failure", tool_name)
        return json.dumps({"error": _INTERNAL_FAILURE})


def _cancel_note(result: CancelResult, *, named: bool) -> str:
    if not result.cancelled:
        return _NAMED_LEGS_DONE_NOTE if named else _BATCH_DONE_NOTE
    if not result.resumes:
        return _NO_RESUME_NOTE
    if not result.batch.finished:
        return _RESUMED_AFTER_THE_REST_NOTE
    return _RESUMED_AFTER_THIS_TURN_NOTE
