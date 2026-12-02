# Implementation Plan: Review Commit Status

**Branch**: `006-review-commit-status` | **Date**: 2026-11-30 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `specs/006-review-commit-status/spec.md`

**Status**: Approved by the maintainer on 2026-11-30, with refinements SR1–SR3 and the principle VI exception under
Complexity Tracking.

## Summary

Show every `/code-review` on a merge request as an entry named `daiv/code-review` on the commit it reviews: a commit
status in the merge request's own pipeline on GitLab, a check run on GitHub. It is queued, then in progress, then
finished with how the review ended, and links to the run. No finished state is a failure.

A `ReviewEntry` row per review run and commit records what DAIV sent. One sync, run as a task, derives what the
platform should show from the database (the Run's status and the other reviews of the same commit) and sends it
when it differs. Accepting a review, its start (`on_context_ready`), its end (`run_ended`) and a five-minute sweep
all trigger that sync, so the entry converges whatever order they arrive in and however the run ends. On GitLab the
status is posted with an explicit `pipeline_id`, which makes GitLab answer 404 instead of creating a pipeline.

## Technical Context

**Language/Version**: Python 3.14

**Primary Dependencies**: Django 6, `django-tasks-db` and `django-crontask`, python-gitlab 8.6.0, PyGithub 2.10.0
(`Repository.create_check_run`)

**Storage**: PostgreSQL: one new model, `ReviewEntry`, and its migration

**Testing**: pytest with pytest-django; platform clients stubbed; `django_db(transaction=True)` for async writes

**Target Platform**: The DAIV web and worker processes, against GitLab (self-managed or gitlab.com) and GitHub
(github.com or Enterprise Server, through the GitHub App)

**Project Type**: Django web service

**Performance Goals**: The entry shows in progress within 30 seconds of the review starting (SC-001), which is one
task pickup and one platform request

**Constraints**:

- No platform call on the run's path (FR-011): hooks only enqueue.
- The sync runs on the `interactive` queue, so no agent run delays it (SC-001, FR-009): a worker runs one task to
  completion (`daiv/core/constants.py`).
- GitLab: never cause a pipeline to be created (FR-008), never send a failing state (FR-004).
- An entry is finished within 10 minutes of its run ending (FR-009).

**Scale/Scope**: One row and two to four platform requests per review

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Principle | Before research | After design |
|---|---|---|
| I. Secure and isolated by default | Pass: uses the platform credentials DAIV already holds. The GitHub App gains **Checks: Read & write**, the narrowest permission for a check run. | Pass. No new secret or entry point. A link to the run is shown only where the repository allows session links (R14). |
| II. Enforced architecture boundaries | Pass: platform calls go through `codebase.clients`; the lifecycle stays in `sessions`. | Pass. `codebase` gains the client method, types and setting; `sessions` gains the model, the `ReviewEntries` class and its tasks. No new import-linter exception. Behaviour lives on `ReviewEntries` (`patterns/code-organization.md`). |
| III. Platform and provider neutrality | Pass: GitLab and GitHub both get the entry. | Pass. One `set_review_check` contract, two implementations (R1–R4). |
| IV. Tests prove project behaviour | Plan: each behaviour below lists its test. | Pass, subject to the tasks: every row of the test list fails without its change. |
| V. Measured agent behaviour | Not applicable: no prompt, skill, tool description or middleware changes. | Not applicable. The one read of model text (an "already reviewed" answer, R14) only labels the entry. |
| VI. Honest failure handling | Watch: a review that did not complete must not show as a success. | Pass with one exception. Reviews that did not complete end `skipped` on GitLab and `neutral` on GitHub; neither claims success (R3, R4). On a GitLab that rejects `skipped`, the fallback `success` is the exception recorded under Complexity Tracking. A refused permission logs at ERROR once; a sweep that still cannot finish an entry ten minutes after its run ended logs at ERROR (R9). |
| VII. Documentation users can act on | Plan: docs listed below. | Pass, subject to the tasks. |

## Project Structure

### Documentation (this feature)

```text
specs/006-review-commit-status/
├── spec.md
├── plan.md                    # This file
├── research.md                # Decisions R1–R14, spec refinements SR1–SR3
├── data-model.md              # ReviewEntry, states, sharing
├── quickstart.md              # Gates and live scenarios Q1–Q11
├── contracts/review-entry.md  # Platform states, set_review_check, the setting
├── checklists/requirements.md
└── tasks.md                   # /speckit-tasks, not created here
```

### Source Code (repository root)

```text
daiv/core/constants.py                          # REVIEW_CHECK_NAME
daiv/codebase/base.py                           # ReviewCheck, ReviewCheckState
daiv/codebase/exceptions.py                     # ReviewCheckRefused
daiv/codebase/clients/base.py                   # set_review_check (abstract)
daiv/codebase/clients/gitlab/client.py          # commit status on the MR's pipeline (R1–R3)
daiv/codebase/clients/github/client.py          # check run (R4)
daiv/codebase/repo_config.py                    # pull_request_assistant.review_status (R6)
daiv/sessions/models.py                         # ReviewEntry, ReviewEntryState, ReviewOutcome
daiv/sessions/migrations/00NN_reviewentry.py
daiv/sessions/review_entries.py                 # ReviewEntries: accept, astart, sync, sweep (R7–R14)
daiv/sessions/tasks.py                          # sync_review_entries_task, sweep cron task (interactive queue)
daiv/sessions/signals.py                        # run_ended receiver (R13)
daiv/sessions/inbox/merge_request_jobs.py       # accept: job on an owned MR (R10)
daiv/sessions/merge_request_runs/service.py     # accept: job or mention on an unowned MR (R10)
daiv/sessions/merge_request_runs/starter.py     #   (creates the row in the Run's transaction)
daiv/sessions/inbox/drain.py                    # accept: mention on an owned MR, at start (R10)
daiv/sessions/merge_request_runs/tasks.py       # on_context_ready → ReviewEntries.astart (R12)
daiv/sessions/executor/tasks.py                 # on_context_ready → ReviewEntries.astart (R12)

docs/features/pull-request-assistant.md         # "Review status": what the entry shows, GitLab pipelines, the setting
docs/features/jobs-api.md                       # one line in "Review every push to a merge request"
docs/customization/repository-config.md         # the review_status row
docs/getting-started/platform-setup.md          # Checks: Read & write; existing installations must accept
CHANGELOG.md                                    # Added, under Unreleased

tests/unit_tests/codebase/clients/gitlab/test_client.py
tests/unit_tests/codebase/clients/github/test_client.py
tests/unit_tests/codebase/test_repo_config.py
tests/unit_tests/sessions/test_review_entries.py
tests/unit_tests/sessions/test_signals.py
tests/unit_tests/sessions/test_tasks.py
tests/unit_tests/sessions/inbox/test_merge_request_jobs.py
tests/unit_tests/sessions/inbox/test_drain.py
tests/unit_tests/sessions/merge_request_runs/test_service.py
tests/unit_tests/sessions/merge_request_runs/test_tasks.py
tests/unit_tests/sessions/executor/test_tasks.py
tests/unit_tests/sessions/pipeline_watch/test_service.py
```

**Structure Decision**: The feature spans the two layers it touches and adds no package. `ReviewEntries` is one
module in `sessions` because it reads Runs and is called from the inbox, the merge request runs and the executor,
all inside `sessions`.

### What each part does, and the test that proves it

| Part | Behaviour | Test (fails without it) |
|---|---|---|
| GitLab `set_review_check` | Picks the head pipeline, or the newest non-child MR pipeline on the SHA; posts with `pipeline_id`, no `ref`; maps states; returns `None` with no pipeline; 403/404 → `ReviewCheckRefused`; one retry on 409 | `gitlab/test_client.py` |
| GitHub `set_review_check` | Creates a check run with `external_id` and `details_url`, edits it by id; maps conclusions; 403 → `ReviewCheckRefused` | `github/test_client.py` |
| `review_status` setting | Defaults to true; false makes accepted rows `absent` | `test_repo_config.py`, `test_review_entries.py` |
| Accept | A `/code-review` request creates a row in the Run's transaction at each of the three places; any other request creates none | `test_merge_request_jobs.py`, `test_service.py`, `test_drain.py` |
| Start | `on_context_ready` sets `started_at` and enqueues; a run with no row enqueues nothing | `test_review_entries.py`, `merge_request_runs/test_tasks.py`, `executor/test_tasks.py` |
| Sync | Desired state table and sharing from data-model.md; sends only on change; superseded queued row on a moved head; outcome from the Run, "already reviewed" from the response | `test_review_entries.py` |
| End | `run_ended` enqueues on commit | `test_signals.py` |
| Sweep | Syncs unfinished rows of ended or deleted runs; logs ERROR for one still unfinished ten minutes after its run ended | `test_review_entries.py`, `test_tasks.py` |
| Pipeline watch | A pipeline that went failed → running → failed is not judged again | `pipeline_watch/test_service.py` |

### Delivery order

1. P1, user stories 1 and 2 together: client methods, model, sync, start, end, sweep, and the GitLab safety rules.
   On GitLab, story 1 never ships without story 2.
2. P2, user story 3: the setting.
3. P3, user story 4: the queued state at acceptance (SR2 scope).

Docs and the changelog ship with step 1 and gain the setting in step 2.

## Open points for review

- **SR1–SR3** in [research.md](research.md#spec-refinements-proposed-by-this-plan), on triggers, the queued state's
  scope and one edge case, were approved on 2026-11-30 and are applied to the spec.
- **GitLab behaviour still to confirm live** (quickstart Q3–Q5): the 404 on a mismatched `pipeline_id` and the
  pipeline returning to running are read from GitLab's current source, not observed. If either fails on the local
  GitLab, the plan returns here before implementation.

## Complexity Tracking

| Violation | Why Needed | Simpler Alternative Rejected Because |
|---|---|---|
| Principle VI: on a GitLab version without `skipped` commit statuses, a review that did not complete ends `success`, with a description that says how it ended. Owner: the maintainer. Expiry: when DAIV states a minimum GitLab version that accepts `skipped`. Remaining gap: those versions show a green check for a failed review. | Every other state fails or cancels the pipeline, or leaves the entry running, and each of those blocks merges (FR-004). | A running entry blocks the pipeline; `failed` and `canceled` block "Pipelines must succeed". |
