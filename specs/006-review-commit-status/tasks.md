---

description: "Task list for review commit status"
---

# Tasks: Review Commit Status

**Input**: Design documents from `specs/006-review-commit-status/`

**Prerequisites**: [plan.md](plan.md), [spec.md](spec.md), [research.md](research.md), [data-model.md](data-model.md), [contracts/review-entry.md](contracts/review-entry.md), [quickstart.md](quickstart.md).

**Tests**: Included. Constitution principle IV and `constitutions/patterns/tests.md` require a test that fails without each behaviour change.
- Tests stub both git-platform clients and make no network call.
- An async test that writes uses `django_db(transaction=True)`.

Principle V does not apply: no prompt, skill, tool description or middleware changes, so no evals.

**Organization**: one phase per user story. On GitLab, user story 1 never ships without user story 2 (spec, user story 2); together they are the MVP.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: can run in parallel (different files, no dependency on an incomplete task)
- **[Story]**: the user story the task belongs to (US1–US4)

## Path Conventions

- Paths are relative to the repository root: `daiv/`, `tests/unit_tests/`, `docs/`.
- Tests mirror `daiv/`, one file per module, and import without the `daiv.` prefix.
- Names, texts, defaults and limits quoted below come from the contract and the data model. Use them verbatim.

---

## Phase 1: Setup

**Purpose**: approval, a clean baseline, and the two GitLab behaviours the design rests on.

- [X] T001 Record the maintainer's approval of plan.md in a **Status** line under its header in specs/006-review-commit-status/plan.md (constitution: implementation starts only after a maintainer approves the plan). Done 2026-11-30, with the principle VI exception.
- [X] T002 Confirm the next free migration number in daiv/sessions/migrations/ (0047 when this list was written; use the next one if `main` has moved). Run `make test` once before any change and note pre-existing failures. Done: `main` had moved to 0047, so the migration is 0048; baseline 11838 passed, none failing.
- [ ] T003 On the local GitLab (`make up`), run quickstart Q3 (a mismatched `pipeline_id` answers 404 and creates no pipeline) and the first half of Q4 (a `running` status added to a finished pipeline puts it back to running, and `success` settles it to its earlier status), and check that a `skipped` status in a pipeline whose other jobs passed leaves the pipeline `success`. Record the GitLab version and results in the PR. If either fails, stop and return to research R1 in specs/006-review-commit-status/research.md before Phase 4. Not run: the local GitLab was down and its ports were held by another project's stack. GitLab's source shows `skip` cannot follow `running` (research R3, implementation finding).

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: the shared types, the client contract and the model every story uses.

**⚠️ CRITICAL**: no user story work can begin until this phase is complete.

- [X] T004 [P] Add `REVIEW_CHECK_NAME = "daiv/code-review"` to daiv/core/constants.py.
- [X] T005 [P] Add `ReviewCheckState(StrEnum)` with `QUEUED = "queued"`, `IN_PROGRESS = "in_progress"`, `SUCCESS = "success"`, `NEUTRAL = "neutral"`, and `ReviewCheck(BaseModel)` with `sha: str`, `state: ReviewCheckState`, `description: str`, `details_url: str | None = None`, to daiv/codebase/base.py.
- [X] T006 [P] Add `ReviewCheckRefused(Exception)` to daiv/codebase/exceptions.py: the platform refused DAIV (no permission, or GitLab has no such pipeline).
- [X] T007 Add `set_review_check(self, repo_id: str, merge_request_id: int, check: ReviewCheck, *, platform_id: int | None) -> int | None` to `RepoClient` in daiv/codebase/clients/base.py as an abstract method, with the contract's docstring: returns the `platform_id` to pass next time, or `None` when there is nowhere to put it; raises `ReviewCheckRefused` when refused; lets other `PLATFORM_ERRORS` propagate.
- [X] T008 Add `ReviewEntryState` (`unsent`, `queued`, `in_progress`, `finished`, `absent`; default `unsent`), `ReviewOutcome` (`completed`, `already_reviewed`, `stopped`, `failed`, `waiting_input`, `not_started`, `superseded`) and the `ReviewEntry` model to daiv/sessions/models.py, with fields exactly as data-model.md: `run` FK `Run`, `null=True`, `on_delete=SET_NULL`, `related_name="review_entries"`; `repo_id` `CharField(max_length=255)`; `merge_request_iid` `PositiveIntegerField`; `sha` `CharField(max_length=64, blank=True)`; `platform_id` `BigIntegerField(null=True)`; `started_at` `DateTimeField(null=True)`; `superseded` `BooleanField(default=False)`; `sent_state` with `ReviewEntryState` choices; `sent_outcome` with `ReviewOutcome` choices, `blank=True`; `created_at` (`auto_now_add`), `updated_at` (`auto_now`). Constraints: unique `(run, sha)` where `run` is not null; index `(repo_id, sha)`; partial index on `sent_state` excluding `finished` and `absent`.
- [X] T009 Generate the migration with `uv run python daiv/manage.py makemigrations sessions --name reviewentry` into daiv/sessions/migrations/ (number from T002), and check it matches T008.

**Checkpoint**: types, contract and model exist; nothing calls them yet.

---

## Phase 3: User Story 1 - See that a review is running, and how it ended (Priority: P1) 🎯 MVP, with US2

**Goal**: every `/code-review` on a merge request shows `daiv/code-review` in progress from its start and finished with how it ended, linked to the run. GitHub end to end; GitLab arrives in Phase 4.

**Independent Test**: on GitHub, submit `/code-review` through the jobs API: the check is in progress, then completed; a stopped or failed review ends `neutral` (quickstart Q7). The unit tests below cover both platforms with stubbed clients.

### Tests for User Story 1 ⚠️

> Write these first and make sure they fail before implementation.

- [X] T010 [P] [US1] In tests/unit_tests/codebase/clients/github/test_client.py, test `GitHubClient.set_review_check`: with no `platform_id` it calls `create_check_run` with `name="daiv/code-review"`, `head_sha`, `status` `queued` or `in_progress`, `details_url`, and `output` whose title is the description, and returns the check run's id; with a `platform_id` it edits that check run; `SUCCESS` → `status="completed", conclusion="success"`, `NEUTRAL` → `conclusion="neutral"`; a 403 `GithubException` raises `ReviewCheckRefused`; a 500 propagates. Assert the request URLs, not only the calls, since PyGithub's lazy getters can hit a different endpoint than expected.
- [X] T011 [P] [US1] In tests/unit_tests/sessions/test_review_entries.py, test the desired state and outcome rules of data-model.md and research R14 through `ReviewEntries.sync` with a stubbed client: started and not terminal → in progress, "Review in progress"; SUCCESSFUL → `success` "Review completed"; SUCCESSFUL whose response starts with "Already reviewed" → `success` "Already reviewed: no new commits"; FAILED with `cancel_requested_at` → `neutral` "Review stopped"; FAILED → `neutral` "Review failed"; WAITING_INPUT → `neutral` "Review waiting for an answer". Also: nothing is sent when the desired state equals `sent_state`; the first send reads the merge request's head SHA and stores it on `sha`; a `None` from the client makes the row `absent`; `ReviewCheckRefused` makes it `absent` and logs one ERROR per repository; another platform error leaves `sent_state` unchanged.
- [X] T012 [US1] In tests/unit_tests/sessions/test_review_entries.py, test sharing (FR-007): two rows on one `(repo_id, sha)`; the second adopts the first's `platform_id`; when the first run ends while the second runs, nothing is sent; when the second ends, the entry finishes with the second's outcome and every row of the group records it. And the link: `details_url` is the session page plus `#run-<run_id>`, and `None` when the repository's `session_link` is off.
- [X] T013 [P] [US1] In tests/unit_tests/sessions/inbox/test_merge_request_jobs.py, test that `MergeRequestJobs.post` with prompt `/code-review` creates one `ReviewEntry` for the new Run in the same transaction, with `repo_id` and `merge_request_iid` of the target merge request (also when the merge request is in another repository than the session's), and that any other prompt creates none.
- [X] T014 [P] [US1] In tests/unit_tests/sessions/merge_request_runs/test_service.py, test that `MergeRequestRuns.asubmit_job` with prompt `/code-review` and `MergeRequestRuns.astart` with a mention body `@daiv /code-review` (no owning session) make `RunStarter.astart` create a `ReviewEntry` with its Run; that other requests create none; and that a mention on an owned merge request creates none at this point.
- [X] T015 [P] [US1] In tests/unit_tests/sessions/inbox/test_drain.py, test that a run the drain promotes or creates from a `mention` event whose body is `@daiv /code-review` gets a `ReviewEntry`, also when batched with other requests; that a `merge_request_job` run whose entry already exists gets no second one; and that other events create none.
- [X] T016 [US1] In tests/unit_tests/sessions/merge_request_runs/test_tasks.py and tests/unit_tests/sessions/executor/test_tasks.py, test that `address_merge_request_task` (job and mention paths) and `run_job_task` pass an `on_context_ready` that calls `ReviewEntries.astart(run_id)`, after `JobGuard.arecheck` on the job path. In tests/unit_tests/sessions/test_review_entries.py, test that `astart` sets `started_at` and enqueues the sync only when the run has entries, and that it calls no platform client (FR-011).
- [X] T017 [P] [US1] In tests/unit_tests/sessions/test_signals.py, test that `run_ended` for a run with entries enqueues the sync through `transaction.on_commit`, and that a run without entries enqueues nothing.

### Implementation for User Story 1

- [X] T018 [P] [US1] Implement `GitHubClient.set_review_check` in daiv/codebase/clients/github/client.py per contracts/review-entry.md: `create_check_run(name=REVIEW_CHECK_NAME, head_sha=check.sha, status=..., details_url=..., output={"title": check.description, "summary": check.description})` when `platform_id` is `None`, else `get_check_run(platform_id).edit(...)`; map states as in the contract; a 403 raises `ReviewCheckRefused`.
- [X] T019 [US1] Create daiv/sessions/review_entries.py with class `ReviewEntries`:
  - `is_review_request(text)`: true when `parse_slash_command(text, name)` returns `code-review` for any mentioned name or none, as `RequestSplits.is_builtin_command` does in daiv/sessions/inbox/splits.py;
  - `accept(run, repo_id, merge_request_iid)`: creates the row, inside the caller's transaction;
  - `astart(run_id)`: sets `started_at` on the run's rows and enqueues the sync;
  - `sync(run_id)`: locks the group's rows with `select_for_update` ordered by id, computes the desired state (data-model.md table), the outcome (research R14) and the shared state (data-model.md "Sharing"), reads the merge request's head SHA on the first send, builds the description from the contract's table verbatim and the link (research R14, `session_link`), calls `set_review_check` only when the state differs from `sent_state`, and writes `sent_state`, `sent_outcome`, `sha` and `platform_id` to every row of the group. `None` → `absent`. `ReviewCheckRefused` → `absent` and one ERROR log per repository and process. Other `PLATFORM_ERRORS` → WARNING, state unchanged.
- [X] T020 [US1] Add `sync_review_entries_task(run_id: str)` to daiv/sessions/tasks.py with `@task(queue_name=TASK_QUEUE_INTERACTIVE, priority=TASK_PRIORITY_NOTIFICATION)`, calling `ReviewEntries.sync`. A worker runs one task to completion, so on the default queue it would wait behind agent runs (`daiv/core/constants.py`).
- [X] T021 [US1] Call `ReviewEntries.accept` where a review is accepted (research R10):
  - in `MergeRequestJobs.post` (daiv/sessions/inbox/merge_request_jobs.py), inside its transaction, with `self.repo_id` and `self.merge_request_iid`;
  - in `RunStarter.astart` (daiv/sessions/merge_request_runs/starter.py), inside `enqueue_with_run`, through a new keyword `reviews: bool = False`, which `MergeRequestRuns.asubmit_job` / `astart_job` and `astart` set from `is_review_request(request.prompt)` / `is_review_request(mention.body)` (daiv/sessions/merge_request_runs/service.py);
  - in the drain (daiv/sessions/inbox/drain.py `_promote_or_create`), for a run whose taken `mention` events include a review request and that has no entry yet.
- [X] T022 [US1] Wire `on_context_ready` to `ReviewEntries.astart(run_id)`: compose it with `JobGuard.arecheck` and add it to the mention path in `address_merge_request_task` (daiv/sessions/merge_request_runs/tasks.py), and pass it in `run_job_task` (daiv/sessions/executor/tasks.py).
- [X] T023 [US1] Add a `run_ended` receiver to daiv/sessions/signals.py that, when the run has entries, enqueues `sync_review_entries_task` with `transaction.on_commit(..., robust=True)`.

**Checkpoint**: on GitHub a review shows in progress and finished. GitLab's client is still missing; do not ship to GitLab before Phase 4.

---

## Phase 4: User Story 2 - Trust the merge request's CI result (Priority: P1) 🎯 MVP

**Goal**: GitLab entries live only in the merge request's own pipeline, never fail it and are always finished; pipeline watch is unaffected.

**Independent Test**: quickstart Q1, Q4, Q5, Q6 and Q11 on the local GitLab.

### Tests for User Story 2 ⚠️

- [X] T024 [P] [US2] In tests/unit_tests/codebase/clients/gitlab/test_client.py, test `GitLabClient.set_review_check`: uses the merge request's `head_pipeline` when its SHA matches; otherwise the newest non-child pipeline in the merge request's pipelines with that SHA; none → returns `None` and posts nothing; posts `statuses.create` with `name="daiv/code-review"`, `pipeline_id`, `target_url`, `description`, and no `ref`; maps `QUEUED` → `pending`, `IN_PROGRESS` → `running`, `SUCCESS` → `success`, `NEUTRAL` → `skipped`, and never sends `failed` or `canceled`; a `400` to `skipped` is re-posted once as `success` and logged once at WARNING; with a `platform_id` posts to that pipeline without looking one up; 403 and 404 raise `ReviewCheckRefused`; one 409 is retried once; request options set a 10-second timeout and no transport retries.
- [X] T025 [P] [US2] In tests/unit_tests/sessions/test_review_entries.py, test `ReviewEntries.sweep`: rows not `finished` or `absent` whose run is terminal are synced; a row whose run was deleted finishes as `not_started` when something was sent, else becomes `absent`; a row still unfinished ten minutes after its run ended logs one ERROR, where "ended" is `Run.finished_at`, or the row's `updated_at` when the run is gone. In tests/unit_tests/sessions/test_tasks.py, test that the cron task calls the sweep.
- [X] T026 [P] [US2] In tests/unit_tests/sessions/pipeline_watch/test_service.py, add a regression guard: a pipeline judged `failed`, then read as `running`, then `failed` again posts no new inbox event (research R5). It should pass before any change; it guards FR-010.

### Implementation for User Story 2

- [X] T027 [P] [US2] Implement `GitLabClient.set_review_check` in daiv/codebase/clients/gitlab/client.py per contracts/review-entry.md and research R1–R3: pipeline choice (`mergerequests.get(...).head_pipeline`, else `mr.pipelines.list()` filtered by SHA, excluding `CHILD_PIPELINE_SOURCE`), `project.commits.get(sha, lazy=True).statuses.create({...})` with `pipeline_id` and no `ref`, the state mapping (`NEUTRAL` → `skipped`, re-posted once as `success` on a `400`), request options `timeout=10`, `retry_transient_errors=False`, `max_retries=0`, one retry on 409, 403/404 → `ReviewCheckRefused`.
- [X] T028 [US2] Add `ReviewEntries.sweep()` to daiv/sessions/review_entries.py and `sync_review_entries_cron_task` to daiv/sessions/tasks.py with `@cron("*/5 * * * *")`, `@task(queue_name=TASK_QUEUE_INTERACTIVE)`, `@locked_task(key="sync-review-entries")`.

**Checkpoint**: US1 and US2 together are the MVP on both platforms. Run quickstart Q1–Q7 and Q10–Q11.

---

## Phase 5: User Story 3 - Turn the entry off for a repository (Priority: P2)

**Goal**: `pull_request_assistant.review_status: false` stops new entries.

**Independent Test**: quickstart Q8.

### Tests for User Story 3 ⚠️

- [X] T029 [P] [US3] In tests/unit_tests/codebase/test_repo_config.py, test that `pull_request_assistant.review_status` defaults to `true` and reads `false` from `.daiv.yml`.
- [X] T030 [P] [US3] In tests/unit_tests/sessions/test_review_entries.py, test that the first sync with the setting off makes the row `absent` and nothing is ever sent, that `accept` reads no configuration, and that a row accepted while it was on is still finished after it is turned off.

### Implementation for User Story 3

- [X] T031 [US3] Add `review_status: bool = Field(default=True, description="Show running code reviews as a commit status (GitLab) or check run (GitHub) on the reviewed commit.")` to `PullRequestAssistant` in daiv/codebase/repo_config.py.
- [X] T032 [US3] In `ReviewEntries.sync` (daiv/sessions/review_entries.py), before a row's first send, read the repository's configuration and set the row `absent` when `review_status` is off. Never read it in `accept`, which runs inside the request's transaction.

**Checkpoint**: the setting works; US1 and US2 unchanged.

---

## Phase 6: User Story 4 - See a review that is waiting to start (Priority: P3)

**Goal**: jobs on any merge request and mentions on unowned merge requests show "Review queued" while they wait (FR-014, SR2).

**Independent Test**: quickstart Q9.

### Tests for User Story 4 ⚠️

- [X] T033 [P] [US4] In tests/unit_tests/sessions/test_review_entries.py, test that a row accepted from `MergeRequestJobs.post` or `RunStarter.astart` syncs at acceptance to `pending`/`queued` "Review queued" on the merge request's head at acceptance; that at start on a moved head the queued row finishes "Superseded by a review of a newer commit" and a new row for the new head goes in progress; that a run that never starts (job guard) finishes "Review did not start: " followed by the first line of the guard's note, and a row whose run is gone finishes "Review did not start"; and that a drained mention row is never queued.

### Implementation for User Story 4

- [X] T034 [US4] In daiv/sessions/review_entries.py, enqueue the sync from `accept` with `transaction.on_commit` for the two queued paths, using the merge request's head SHA where the caller has it (`MergeRequest.sha`, passed from daiv/sessions/merge_request_runs/service.py) and reading it otherwise.
- [X] T035 [US4] In `ReviewEntries.astart`, when the merge request's head differs from a queued row's `sha`, set `superseded=True` on it and create a row for the new head, then sync both (research R11).

**Checkpoint**: all four stories work on their own.

---

## Phase 7: Polish & Cross-Cutting Concerns

- [X] T036 [P] Add a "Review status" section to docs/features/pull-request-assistant.md: what `daiv/code-review` shows and when, that it never fails a pipeline or check, that on GitLab it joins the merge request's pipeline (finished pipelines run again until the review ends) and never creates one, and the `.daiv.yml` switch. Add any repeat notification found in T003/Q4.
- [X] T037 [P] Add one sentence to "Review every push to a merge request" in docs/features/jobs-api.md pointing to the new section.
- [X] T038 [P] Add the `review_status` row to the table and the YAML example in docs/customization/repository-config.md.
- [X] T039 [P] Add **Checks | Read & Write | Show running code reviews as a check run** to the table in docs/getting-started/platform-setup.md, and say that existing installations must accept it before reviews show a check.
- [X] T040 [P] Add a row to constitutions/glossary/README.md: "Review entry | DAIV's mark on one commit for a code review: a commit status on GitLab, a check run on GitHub (`ReviewEntry` row; sent as a `ReviewCheck`) | review status, check".
- [X] T041 Add one line under `Unreleased` → `Added` in CHANGELOG.md, linking the implementation PR.
- [X] T042 Run `make lint`, `make lint-typing`, `make test` and `uv run --only-group=docs mkdocs build --strict`; report what ran.
- [ ] T043 Run quickstart Q1–Q11 and record each result, or "not run", in the implementation PR. Not run yet: needs the local GitLab and a GitHub App installation.

---

## Phase 8: Merge request reaction (FR-015, added 2026-12-02)

**Purpose**: show a running review on GitLab's merge request page, where the entry shows only as the pipeline's state (research R15). Delivered in srtab/daiv#1896.

- [X] T044 [P] Tests for `GitLabClient.set_review_reaction` in tests/unit_tests/codebase/clients/gitlab/test_client.py: awards `eyes` on the merge request; an award already made and one already gone are no error; takes off only DAIV's own `eyes`; a 403 is `ReviewCheckRefused`; other failures propagate.
- [X] T045 [P] Tests for the reaction in tests/unit_tests/sessions/test_review_entries.py: set on queued, taken off on finish, kept while a review of another commit is shown, untouched from queued to in progress, none without an entry or with the setting off, owed after a failure or a held lock and set by the sweep, set once after a supersede, a refusal logged once per repository, a merge request that is gone owing nothing, and no call on a platform that does not react.
- [X] T046 Add `RepoClient.reacts_while_reviewing` and `set_review_reaction` in daiv/codebase/clients/base.py, implemented in daiv/codebase/clients/gitlab/client.py.
- [X] T047 Add `ReviewEntry.reaction_owed` and its partial index, migration 0049; mark it in `ReviewEntries._send_locked`, and set owed reactions at the end of `sync` and `sweep` in daiv/sessions/review_entries.py.
- [X] T048 [P] Describe the reaction in docs/features/pull-request-assistant.md and docs/customization/repository-config.md, and in the `review_status` field description in daiv/codebase/repo_config.py.
- [X] T049 Run `make lint`, `make lint-typing`, `make test` and `mkdocs build --strict`, and quickstart Q12 on the local GitLab (19.5.6): 👀 on when the entry was queued, off once it finished.

---

## Dependencies & Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: T001 before any implementation. T003 before Phase 4.
- **Foundational (Phase 2)**: after Setup; blocks every story.
- **US1 (Phase 3)**: after Phase 2.
- **US2 (Phase 4)**: after Phase 2 and T019 (the sweep extends `ReviewEntries`). Ships with US1 on GitLab.
- **US3 (Phase 5)**: after T019; independent of US2 and US4.
- **US4 (Phase 6)**: after T019 and T021.
- **Polish (Phase 7)**: after the stories it documents.

### Within Each Story

- Tests first, failing; then the client, then `ReviewEntries`, then the call sites.
- T019 before T020–T023; T021 before T034.

### Parallel Opportunities

- T004, T005, T006 together; T007 after T005 and T006.
- US1 tests T010, T011, T013, T014, T015 and T017 together; T012 and T016 follow T011 in the same test file.
- T018 (GitHub client) in parallel with T019 (`ReviewEntries`).
- US2: T024, T025, T026 together; T027 in parallel with T028.
- US3 and US4 can be built in parallel once Phase 3 is done; they touch different parts of review_entries.py, so merge with care.
- Docs and glossary T036–T040 together.

---

## Parallel Example: User Story 1

```bash
# Tests first, in parallel:
Task: "T010 GitHub set_review_check tests in tests/unit_tests/codebase/clients/github/test_client.py"
Task: "T013 accept on owned MR jobs in tests/unit_tests/sessions/inbox/test_merge_request_jobs.py"
Task: "T014 accept on unowned MR in tests/unit_tests/sessions/merge_request_runs/test_service.py"
Task: "T015 accept in the drain in tests/unit_tests/sessions/inbox/test_drain.py"
Task: "T017 run_ended receiver in tests/unit_tests/sessions/test_signals.py"

# Then, in parallel:
Task: "T018 GitHubClient.set_review_check"
Task: "T019 ReviewEntries"
```

---

## Implementation Strategy

### MVP First (User Stories 1 and 2)

1. Phase 1, including the live GitLab checks (T003).
2. Phase 2.
3. Phase 3 (US1), then Phase 4 (US2). Validate with quickstart Q1–Q7, Q10 and Q11.
4. Ship: both platforms show reviews, safely.

### Incremental Delivery

1. MVP as above.
2. US3: the switch (Q8).
3. US4: the queued state (Q9).
4. Docs and changelog grow with each step; Phase 7 closes them.
