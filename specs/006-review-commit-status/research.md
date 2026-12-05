# Research: Review Commit Status

Every decision below records what was chosen, why, and what else was weighed. "Verified" means read in the code or
the platform's source; "to verify" means the quickstart checks it on a live instance before the feature ships.

## R1. GitLab: how a commit status joins a pipeline

**Decision**: Post `POST /projects/:id/statuses/:sha` with `name=daiv/code-review`, `pipeline_id` set to the
pipeline the merge request shows for the reviewed commit, `target_url` and `description`, and no `ref`. Never post
without a `pipeline_id`.

**Rationale** (verified in GitLab's `Ci::CreateCommitStatusService` and `API::CommitStatuses` on master):

- The pipeline lookup is `ci_pipelines(sha:)` → `not_archived` → `for_ref(ref)` when a ref is sent →
  `id_in(pipeline_id)` when one is sent. With a `pipeline_id` that does not match the project and SHA, the API
  answers `404 "Pipeline for pipeline_id, sha and ref Not Found"` instead of creating a pipeline. It does not
  filter by pipeline source, so a merge request (`merge_request_event`) pipeline is accepted.
- Without a `pipeline_id`, a commit with no matching pipeline gets a new `external` pipeline. That is the
  pipeline that can hide failing CI (CodeRabbit's knowledge base; gitlab-org/gitlab#300720 and #443254 report the
  same with `pipeline_id` on older versions).
- With no `ref` sent, the service takes the matched pipeline's own ref, so the job is found again by
  `for_ref` on later posts.
- A running or pending job with the same name, ref and user is updated in place. A finished one is not: the next
  post adds a new job and marks the older one retried (`update_older_statuses_retried!`). One review therefore
  moves one job through pending → running → success, and a later review of the same commit adds a fresh job.
- `allow_failure` cannot be set through the API.
- Permission: `:create_commit_status` on the project and `:update_pipeline` on the pipeline. DAIV's user is a
  Maintainer on every project it works on (`docs/getting-started/platform-setup.md`), which covers both.
- A concurrent update of the same SHA returns `409`; the service already retries its lock 20 times before giving
  up, so DAIV retries a 409 once and otherwise leaves it to the sweep (R8).

**To verify** (quickstart Q3–Q5): that a 404 rather than a new pipeline comes back for a mismatched `pipeline_id` on
the GitLab version DAIV's local stack runs, and that a `running` job added to a finished pipeline puts the pipeline
back to running until the job finishes (the docs and source read so far do not show the recompute).

**Alternatives considered**:

- Send `ref` instead of `pipeline_id`: merge request pipelines run on `refs/merge-requests/<iid>/head`, the docs
  advise the source branch, and a mismatch silently creates an external pipeline. Rejected.
- GitLab's external status checks API: Ultimate tier only, and it needs a configured service per project. Rejected.

## R2. GitLab: which pipeline

**Decision**: The merge request's `head_pipeline` when its SHA is the reviewed commit; otherwise the newest
non-child pipeline in the merge request's pipelines list (`GET /merge_requests/:iid/pipelines`) whose SHA is the
reviewed commit. No match: no entry (spec FR-008).

**Rationale**: `head_pipeline` is what the merge request widget shows. When the head has moved on, the review still
covers its own commit, and the merge request's pipelines list holds both merge request and branch pipelines for its
commits. A child pipeline runs on its parent's ref and commit and is never the one the merge request shows, as
`GitLabClient._latest_parent_pipeline` already assumes.

**Alternatives considered**: the CI identity token's `pipeline_id` claim. It names the exact pipeline that asked for
the review, but only jobs submitted with a CI token have it, and that pipeline is the merge request's head pipeline
in the documented recipe anyway. Not needed for a first version.

## R3. GitLab: the finished state

**Decision**: Completed and already reviewed post `success`. Stopped, failed, waiting for input, not started and
superseded post `skipped`, with the outcome in the description. If GitLab answers `400` to `skipped` (a version
without it), DAIV posts `success` with the same description and logs once per process at WARNING.

**Rationale**: `failed` and `canceled` fail or cancel the pipeline and block "Pipelines must succeed" (FR-004).
`skipped` neither fails nor cancels it and does not claim a success (principle VI). The fallback keeps older GitLab
versions from leaving the entry running; it is the one recorded exception (plan.md, Complexity Tracking).

**Alternatives considered**: `success` for every outcome, as CodeRabbit does by default
(`fail_commit_status: false`). It reports a success that did not happen, which principle VI forbids. Rejected.

**Implementation finding (2026-12-02, approved by the maintainer the same day)**: in GitLab's `CommitStatus` state machine,
`skip` transitions only from `created`, `waiting_for_resource`, `preparing` and `pending`, and
`Ci::CreateCommitStatusService#apply_job_state!` rescues no invalid transition, so `skipped` posted onto the running
job errors instead of finishing it. A review that did not complete therefore posts `success` to its open job, then
`skipped`, which adds a fresh job and marks the first retried. The end state matches the decision above; the pipeline
shows the `success` for the instant between the two posts. A GitLab that rejects `skipped` keeps that `success`, the
recorded exception. Not yet observed on a live GitLab (quickstart Q4).

## R4. GitHub: check run

**Decision**: A check run named `daiv/code-review` on the reviewed commit, created by the App
(`POST /repos/{repo}/check-runs`, PyGithub `Repository.create_check_run`, available in the pinned 2.10.0) with
`details_url` set to the run's page, then updated by the id DAIV stores (`CheckRun.edit`). States: `queued`, `in_progress`, `completed`. Conclusions: `success` for completed and already
reviewed, `neutral` for stopped, failed, waiting for input, superseded and not started. The title says the outcome.

**Rationale**: Check runs are the App-native kind of check, show an in-progress state, and carry a details link.
`neutral` passes a required check, so no outcome blocks a merge (FR-004), while it still looks different from a
completed review. Each review creates its own check run, and FR-007's "in progress until the last review of the
commit ends" comes from R7's same-commit rule, not from how GitHub lists several runs of one name (to verify in
quickstart Q7).

**Alternatives considered**: commit statuses on GitHub (`Commit statuses: write`). No queued or in-progress state
beyond `pending`, and no conclusion between success and failure. Rejected.

**Permission**: the App needs **Checks: Read & write**, which it does not request today
(`docs/getting-started/platform-setup.md`). Existing installations get a 403 until their owner accepts it; DAIV
logs that once per installation and process at ERROR and skips the entry (R9).

## R5. Pipeline watch is unaffected by design

**Decision**: No change to how pipeline watch judges a pipeline; one test proves a pipeline that DAIV's entry
reopened and that settled back to its earlier status is not judged again.

**Rationale** (verified in `daiv/sessions/pipeline_watch/service.py`): the watch judges a pipeline once per status.
`_ajudge` skips a pipeline whose `(id, status)` equals the merge request's last judged pair, and a pipeline that is
still running is not judgeable, so failed → running (DAIV's entry) → failed posts nothing new. DAIV's job never ends
`failed` (R3), so it never appears among `PipelineReport.failed_jobs`. A pipeline that stays running while a review
runs does delay the watch's verdict, but a review on a merge request DAIV owns runs in the owning session, which
could not start a CI fix run until the review ended anyway.

On GitHub, the watch reads workflow runs; a check run is not one, and the App is not subscribed to check events.

## R6. The setting

**Decision**: `pull_request_assistant.review_status: bool = True` in `daiv/codebase/repo_config.py`, documented in
`docs/customization/repository-config.md`'s table.

**Rationale**: Code review belongs to the pull request assistant section. A section of its own for one boolean
would be a second place to look.

## R7. One entry per review run, its state derived from the database

**Decision**: A `ReviewEntry` row per run and commit records what DAIV put on the platform (the platform's handle:
GitLab pipeline id or GitHub check run id) and what it last sent. One method, `ReviewEntries.sync`, computes the
state the platform should show from the database (whether the run started, the Run's status, and the other review
runs of the same commit; see [data-model.md](data-model.md)) and sends it if it differs from what was last sent.
Acceptance, start, end and the sweep all call it, through one task.

**Rationale**: The state comes from the Run row, which is the truth, so calls may arrive in any order or twice and
still converge: an end that is processed before its start finishes the entry. Two reviews of one commit need to
know about each other (FR-007), which is a query on these rows. No Redis, no counters.

**Alternatives considered**: the reaction PR's Redis membership sets and lease. Duplicates the Run table and needs
fencing. Rejected. Storing the handle in a JSON field on `Run`: the sweep needs to find unfinished entries by state,
and the same-commit check needs an index on repository and SHA.

## R8. Finishing without fail

**Decision**: `run_ended` (on commit) enqueues the sync for the run. A cron task every five minutes syncs every
entry whose last sent state is not finished and whose run is terminal, and every entry still unsent.

**Rationale**: FR-009 asks for a finished entry within ten minutes of DAIV recording the run as ended. A signal can
be missed if the process dies between the commit and the enqueue; the sweep catches that within five minutes, and
the task's own retry catches a platform that was briefly down.

## R9. Never in the run's way

**Decision**: The run's hooks only enqueue the sync task; no platform call happens on the run's path. Platform
calls use a 10-second request timeout and no transport retries. A 403 or 404 that means "not allowed" or "no such
pipeline" logs once at ERROR per repository and process; other platform errors log at WARNING and are left to the
sweep, which logs at ERROR once an entry is still unsent after its run ended.

**Rationale**: FR-011 bounds the delay at five seconds; enqueuing takes milliseconds. A missing permission is
operator-actionable and must reach Sentry (`constitutions/patterns/errors.md` rule 1); transient failures heal by
themselves.

## R10. Recognising a review run

**Decision**: DAIV marks a run as a review when it accepts the request, by creating its `ReviewEntry` where the
request text, the merge request and the Run are all known. The request is a review when
`slash_commands.parser.parse_slash_command(text, bot_username)` returns the `code-review` command. The three places:

| Request | Where | Run at that point |
|---|---|---|
| Job (jobs API, MCP, CI identity token) on a merge request a DAIV session owns | `MergeRequestJobs.post` (`daiv/sessions/inbox/merge_request_jobs.py`) | QUEUED, in the same transaction |
| Job or mention on a merge request no session owns | `RunStarter.astart` (`daiv/sessions/merge_request_runs/starter.py`), told by its caller (`MergeRequestRuns.asubmit_job` / `astart` in `service.py`) | READY, in the same transaction |
| Mention on a merge request a session owns | the drain, where it sets the run's prompt from the events (`daiv/sessions/inbox/drain.py`, `next_runs.py`) | about to start |

**Rationale** (traced in the code): `/code-review` is a skill (`daiv/skills/constants.py`), not a builtin slash
command, so nothing marks a run as a review today. `Run.prompt` is empty for a mention on a merge request no
session owns, and holds rendered, blockquoted text for a mention on an owned one, so parsing it after the fact is
not reliable. A mention on an owned merge request can be batched with the same requester's other requests; one
`/code-review` among them makes the run a review.

**Alternatives considered**: a `Run.reviews` boolean set at the same places. It needs the same hooks and adds a column
to every Run for one feature; the entry row is that marker already.

## R11. Which commit

**Decision**: An entry's commit is the merge request's head when DAIV sends its first state: at acceptance for a
queued entry (`MergeRequest.sha` where the caller has it, otherwise read from the platform), at start otherwise.
When the review starts and the head has moved since it was queued, the queued entry finishes as superseded and a new
entry takes the new head.

**Rationale**: The checkout is a branch, not a SHA (`load_repo(..., sha=ref)` with a branch name,
`daiv/automation/agent/context.py`), `on_context_ready` receives that branch name and runs before a warm sandbox's
fast-forward (`daiv/sessions/executor/run.py`), and the agent names the head it reviewed only in its final report's
marker (`<!-- daiv:code-review run=N head=<sha> -->`). The platform's head right after checkout is the same commit
unless someone pushes in those seconds; the report stays the authority on what was reviewed, and the next review
corrects the entry.

**Alternatives considered**: passing the checkout's HEAD through a new hook argument, which still misses the
fast-forward and changes the signature for every trigger; moving the entry to the marker's SHA at the end, which
leaves the wrong commit in progress for the whole review. Rejected for a first version.

## R12. Start

**Decision**: `RunHooks.on_context_ready` calls `ReviewEntries.astart(run_id)`, which sets `started_at` on the run's
entries (creating one for a drained mention, R10) and enqueues the sync. Both run builders wire it:
`address_merge_request_task` (composed with `JobGuard.arecheck`, `daiv/sessions/merge_request_runs/tasks.py`) and
`run_job_task` (`daiv/sessions/executor/tasks.py`, which passes no hook today).

**Rationale**: A Run turns RUNNING when its worker picks it up, before it holds the session's slot (`wait_for_slot`,
up to 30 minutes), so RUNNING alone would show "in progress" while it waits. The clone being ready is when the review
starts. A run with no entry costs one indexed query.

## R13. End, and runs that vanish

**Decision**: A `run_ended` receiver enqueues the sync with `transaction.on_commit(..., robust=True)`. The entry's
foreign key to Run is `on_delete=SET_NULL`; the sweep finishes an entry with no run as "not started".

**Rationale** (traced): `run_ended` is sent only from `RunManager._emit_run_finished` (`daiv/sessions/managers.py`),
once per terminal transition: success, failure, waiting for input, a stop, a job guard that ends the run before it
starts, `sync_stuck_runs`, worker shutdown, enqueue failures. The drain sends it inside its transaction, hence
`on_commit`. Two paths delete a QUEUED Run without it (`NextRuns.drop` / `drop_emptied`, `RunEnd.withdraw`), hence
`SET_NULL` and the sweep.

## R14. Outcome and link

**Decision**: The finished outcome comes from the Run: SUCCESSFUL → completed, or already reviewed when the response
starts with "Already reviewed" (the skill's prescribed text, `SKILL.md`); FAILED with `cancel_requested_at` →
stopped; FAILED → failed; WAITING_INPUT → waiting for input; no run, or never started → not started. Not started
means the run is terminal and its entry was never started; its reason is the first line of `Run.response_text`, the
note its guard posted. The link is
`build_absolute_url(reverse("session_detail", kwargs={"thread_id": ...}))` plus `#run-<run_id>`
(`daiv/core/utils.py`, `daiv/sessions/transcript.py`), left out when the repository's `session_link` is off.

**Rationale**: Every outcome but "already reviewed" is a Run field. Reading the skill's fixed sentence is the one
place the entry depends on model text, and a miss only says "completed" for an already reviewed commit.

## R15. A reaction beside the entry (added 2026-12-02)

**Decision**: On GitLab, DAIV also reacts with 👀 on the merge request while any of its entries shows queued or in
progress, and takes the reaction off once none does (FR-015). The reaction is derived from the `ReviewEntry` rows: a
send that moves an entry into or out of those states marks its rows `reaction_owed` in the same write, and the sync
and the sweep set each owed merge request's reaction once, from its rows. GitHub gets none.

**Rationale**: Live testing on GitLab 19.5.1 showed the entry is easy to miss: the merge request page shows only the
pipeline's overall state, and the entry's description shows only on hover in the pipeline view. The status API has
no way to put text on the merge request page. A reaction shows on the page without notifying anyone. R7 rejected the
reaction PR's Redis sets and lease; deriving the reaction from the rows R7 already keeps needs neither. GitHub lists
the check run on the pull request.

**Alternatives considered**: a "Reviewing…" comment replaced by the report, as CodeRabbit does with its walkthrough:
GitLab emails on a new note but not on an edit, so people would hear about the start and not about the report.
DAIV as a reviewer with "Reviewer started review": the most native, but it changes the merge request's reviewers,
which approval rules and code owners read, and GitLab documents that state only for a person starting a review.
GitLab external status checks: a row on the merge request page, but Ultimate only and configured per project.

## Spec refinements proposed by this plan

Approved with the plan on 2026-11-30 and applied to the spec.

- **SR1** (FR-001, user story 1 scenario 4): the triggers that can review a merge request are the jobs API, the MCP
  endpoint (both also through CI identity tokens) and mentions. The dashboard form and schedules cannot target a
  merge request (`daiv/sessions/views.py`, `daiv/schedules/tasks.py`), so the spec stops listing them. A chat turn in
  a session that owns a merge request is not covered.
- **SR2** (FR-014, user story 4): the queued state covers reviews whose Run exists before they start: jobs on any
  merge request, and mentions on a merge request no session owns. A mention on an owned merge request waits as an
  inbox event whose Run may be created later or replaced (`daiv/sessions/inbox/drain.py`), so its entry appears when
  its run starts, and the 👀 on the comment already acknowledges it.
- **SR3** (edge cases): add "a push in the seconds between checkout and the entry": the entry may sit on the newer
  commit; the report names the commit reviewed, and the next review corrects the entry (R11).
