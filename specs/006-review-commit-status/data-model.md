# Data Model: Review Commit Status

## ReviewEntry (new, `daiv/sessions/models.py`)

One row per review run and commit. The rows of overlapping reviews of one commit share one platform entry (see
"Sharing" below).

| Field | Type | Notes |
|---|---|---|
| `id` | auto | |
| `run` | FK `Run`, null, `on_delete=SET_NULL`, `related_name="review_entries"` | Null once the Run is deleted (R13); the sweep then finishes the entry as not started. |
| `repo_id` | `CharField(255)` | The repository, as `Run.repo_id`. |
| `merge_request_iid` | `PositiveIntegerField` | The merge request the review targets. |
| `sha` | `CharField(64)`, blank | The commit the entry is on (R11). Blank until DAIV first sends; set once. |
| `platform_id` | `BigIntegerField`, null | GitLab: the pipeline the status was added to. GitHub: the check run's id. Null until sent. |
| `started_at` | `DateTimeField`, null | Set when the review's checkout is ready (R12). |
| `superseded` | `BooleanField`, default false | Set on a queued row when its run started on a newer commit (R11). |
| `sent_state` | `CharField`, choices `ReviewEntryState` | What DAIV last sent for this row's platform entry. |
| `sent_outcome` | `CharField`, choices `ReviewOutcome`, blank | The outcome last sent, when `sent_state` is `finished`. |
| `reaction_owed` | `BooleanField`, default false | Set in the write that moves the row's platform entry into or out of queued or in progress, on a platform that reacts (FR-015, R15); cleared once the reaction is set. Migration 0049. |
| `created_at`, `updated_at` | `DateTimeField` | `auto_now_add` / `auto_now`. |

Constraints and indexes:

- Unique `(run, sha)` where `run` is not null: one row per run and commit.
- Index `(repo_id, sha)`: the same-commit lookup.
- Partial index on `sent_state` for rows not `finished` and not `absent`: the sweep's scan.
- Partial index `(repo_id, merge_request_iid)` where `reaction_owed`: the owed reactions the sync and the sweep set.

### ReviewEntryState (`TextChoices`)

| Value | Meaning |
|---|---|
| `unsent` | Created; nothing sent yet. The default. |
| `queued` | The platform shows the review queued. |
| `in_progress` | The platform shows the review in progress. |
| `finished` | The platform shows a finished state; `sent_outcome` says which. Terminal. |
| `absent` | DAIV decided this review gets no entry: the setting was off at its first send, GitLab had no pipeline for the commit, or the platform refused it (no permission). Terminal; nothing to finish. |

### ReviewOutcome (`TextChoices`)

`completed`, `already_reviewed`, `stopped`, `failed`, `waiting_input`, `not_started`, `superseded`. How each is
derived is in research R14; what each looks like on the platform is in
[contracts/review-entry.md](contracts/review-entry.md).

## What a row should show

Derived on every sync from the database, never stored apart from what was last sent:

| Condition | Desired |
|---|---|
| `superseded` | finished, `superseded` |
| `run` is null | finished, `not_started` (or `absent` if nothing was ever sent) |
| run terminal | finished, the outcome from the Run (R14) |
| `started_at` set, run not terminal | in progress |
| otherwise | queued |

## Sharing

Rows with the same `repo_id` and `sha` whose platform entry is not yet finished share it: a row about to send first
adopts the `platform_id` of such a row instead of creating its own. The shared entry shows:

1. in progress while any of its rows wants in progress;
2. otherwise queued while any wants queued;
3. otherwise finished, with the outcome of the row whose run ended last.

A sync locks the group's rows (`select_for_update`, ordered by id), computes that state, sends it when it differs
from `sent_state`, and writes `sent_state` and `sent_outcome` to every row of the group. A row whose run ends while
another review of the commit still runs therefore sends nothing (FR-007). After a shared entry finishes, the next
review of that commit starts a new one.

## State transitions (one platform entry)

```text
unsent ──▶ queued ──▶ in_progress ──▶ finished
   │          │                          ▲
   │          └──────────────────────────┤   (run ended or vanished before it started; superseded)
   └──▶ in_progress ─────────────────────┘
   └──▶ absent                                (setting off at acceptance, no pipeline, not permitted)
```

No transition leaves `finished` or `absent`. A queued entry superseded at start finishes on its old commit while a
new row starts on the new one. Where a rule counts time from a run's end, the end is `Run.finished_at`, or the row's
`updated_at` once the run is gone.

## Reaction (GitLab, FR-015)

A merge request shows DAIV's 👀 while any of its rows has `sent_state` queued or in progress. A send that moves a
group into or out of those states marks the group's rows `reaction_owed` in the same write. The sync of a run and the
sweep both end by setting the reaction of each merge request their rows owe, once per merge request, under a lock on
that merge request: it reads whether any row is queued or in progress, sets or takes off the reaction, and clears the
marks it read. A refusal (logged once per repository) or a merge request that is gone clears them too; any other
failure leaves them for the next sweep.

## Related changes

- `PullRequestAssistant.review_status: bool = True` in `daiv/codebase/repo_config.py` (R6). Read on a row's first
  send, in the sync task; off makes the row `absent`.
- `REVIEW_CHECK_NAME = "daiv/code-review"` in `daiv/core/constants.py`: the entry's name on both platforms.
- `RepoClient.set_review_reaction` and `RepoClient.reacts_while_reviewing` (true on GitLab only), FR-015.
- No change to `Run`, `Session` or `InboxEvent`.
