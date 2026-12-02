# Quickstart: validating review commit status

How to prove the feature works. Contracts are in [contracts/review-entry.md](contracts/review-entry.md); states in
[data-model.md](data-model.md).

## Prerequisites

- This checkout's stack: `make up` (in a worktree, its own stack; `CONTRIBUTING.md`, "Worktree stacks"), with the
  local GitLab and its runner.
- A GitLab test project where DAIV's user is a Maintainer, with a `.gitlab-ci.yml` that runs on
  `merge_request_event`: one job that sleeps 60 seconds, one that can be made to fail, and the `daiv-code-review`
  job from `docs/features/jobs-api.md` ("Review every push to a merge request").
- For the GitHub checks: a GitHub App installation on a test repository, with **Checks: Read & write** granted, and a
  second installation without it.
- Note the GitLab version (`GET /api/v4/version`) in the PR: the checks below hold for that version.

## Gates

```bash
make test
```

```bash
make lint
```

```bash
make lint-typing
```

The unit tests stub both platform clients; the scenarios below are the only checks against a real platform.

## Scenarios

| # | Do | Expect | Spec |
|---|---|---|---|
| Q1 | Push to a merge request; let the CI review job submit `/code-review`. | The pipeline gains a `daiv/code-review` job in its `external` stage: `running` with a link to the run, then `success` "Review completed" once the report is posted. No other pipeline appears. | US1-1, US1-2, FR-008 |
| Q2 | Submit `/code-review` for the same commit again through the jobs API. | The entry finishes as "Already reviewed: no new commits". | US1-2 |
| Q3 | `POST /projects/:id/statuses/:sha` by hand with a `pipeline_id` from another commit. | `404`; the merge request's pipelines list is unchanged. | R1, FR-008 |
| Q4 | Let a pipeline finish (passed, then once failed); mention `@daiv /code-review`. | The pipeline goes back to `running` and settles to its earlier status when the review ends. Pipeline watch posts no new inbox event for it. Record whether GitLab emails the pipeline's result again, and note it in the docs if it does. Stop a review: its job ends `skipped` and the pipeline's status is unchanged. | US2-1, US2-5, FR-010, edge case |
| Q5 | Make CI fail on a commit and review it. | While and after the review, the merge request shows the failed pipeline; once the review ends the pipeline is `failed` again. | US2-1, SC-003 |
| Q6 | Stop the worker container in the middle of a review. | After `sync_stuck_runs` records the run as ended, the entry finishes within ten minutes, with "Review failed". | US2-4, FR-009, SC-002 |
| Q7 | GitHub: open a pull request and submit `/code-review`; while it runs, submit it again for the same commit. | One `daiv/code-review` check, in progress until the second review ends, then completed. A stopped review ends `neutral`. Make `daiv/code-review` a required check in branch protection, stop a review, and confirm the pull request can still be merged. | US1-5, FR-007 |
| Q8 | Set `pull_request_assistant.review_status: false` in `.daiv.yml` and review. | No entry; the report is posted as before. | US3-1 |
| Q9 | Submit a review job on a merge request whose owning session is running another run. | The commit shows `pending` "Review queued", then `running` once the review starts. Push during the wait: the old commit's entry finishes "Superseded by a review of a newer commit". | US4-1, US4-2 |
| Q10 | GitHub: review on the installation without the Checks permission. | The review runs and posts its report; one ERROR log names the missing permission. | FR-011 |
| Q11 | A merge request with no pipeline (CI disabled): mention `@daiv /code-review`. | No entry, no pipeline created, the review runs. | US2-2 |
| Q12 | GitLab: run Q1 and watch the merge request page. | DAIV's 👀 appears on the merge request when the entry shows queued or running, and is gone once it finishes. A review that gets no entry (Q8, Q11) gets no reaction. | FR-015, SC-007 |

Record each scenario's result in the implementation PR; a scenario not run is reported as not run.
