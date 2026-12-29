# Pull request assistant

The pull request assistant answers when you mention DAIV in a comment on a GitLab merge request or a GitHub pull request. DAIV applies review feedback, answers questions about the change, and fixes failing pipelines. The `/code-review` skill adds a full review: DAIV posts its findings as one [review report](#review-reports).

On GitLab this works on merge requests, on GitHub on pull requests. This page says "pull request" for both.

## Ask DAIV on a merge request

To ask DAIV for something on a pull request:

1. Open the pull request.

1. Add a comment that mentions DAIV:

   ```
   @daiv <your request>
   ```

   Replace `daiv` with your DAIV bot's username if it differs, and `<your request>` with what you want.

DAIV reacts to your comment with an eyes emoji to confirm it received the request, then replies or pushes changes to the branch.

### Where to comment

You can mention DAIV in two places:

- **Inline on the diff** — comment directly on specific lines of code, or on a whole file. DAIV answers in that thread
- **General discussion** — comment in the pull request conversation

DAIV sees the diff and the comment's position, so an inline comment tells it exactly what you mean.

### A merge request DAIV published

When a DAIV session published the merge or pull request, a mention goes to that session instead of starting a new one: the session that owns it (see [The session inbox](https://docs.daivagent.com/dev/features/sessions/#the-session-inbox)). It picks up where the session left off, and acts as you: as the DAIV account you signed in to with that GitLab/GitHub account, with its personal MCP servers, never as the session's owner. If you never signed in to DAIV with that account, the run gets no personal tools, even when a DAIV user shares your username. Its final message, or its question, is posted in the thread of your mention; when you mentioned DAIV in several threads before it answered, the full reply goes in the latest one, and each other thread gets a line linking to it.

On GitHub, a mention on a diff line needs the App subscribed to **Pull request review comment** (see [Platform setup](https://docs.daivagent.com/dev/getting-started/platform-setup/#github-app-permissions-and-events)). Comments that don't mention DAIV aren't answered, but the owning session remembers them, and its next run sees them. It remembers them from anyone but DAIV itself, even from people who can't trigger DAIV ([Access control](https://docs.daivagent.com/dev/customization/repository-config/#access-control)); only a mention is checked.

### A pull request from a fork

DAIV answers questions and reviews a pull request opened from a fork, but never pushes to it. Its branch lives in the fork, which DAIV can't push to, and the branch of the same name in your repository is a different branch. DAIV doesn't open a pull request of its own in its place either.

DAIV works on a checkout of the pull request's target branch, and fetches the pull request's changes from your repository to read them. When you ask a fork's pull request for code changes, DAIV describes them in its reply instead. If a run changed files anyway, its reply ends by saying that nothing was committed or pushed, and why.

To have DAIV apply changes, push the fork's branch to a branch of your repository, open a pull request from it, and ask DAIV there.

### A protected source branch

Before DAIV pushes to a pull request's branch, it checks whether the branch is protected. When the branch is protected, or the check fails, DAIV pushes to a new branch instead and opens a new pull request from it. Its reply links to the new pull request.

## What DAIV can do

### Apply code changes

Ask DAIV to modify code based on your review feedback:

```
@daiv use Redis instead of in-memory storage
```

```
@daiv add error handling for the case when the API returns null
```

```
@daiv move this logic to a separate helper function
```

### Answer questions

Ask DAIV about the code to help you make review decisions:

```
@daiv why is this import inside the method instead of at the top?
```

```
@daiv is this approach thread-safe?
```

### Fix failing pipelines

When CI/CD fails, ask DAIV to investigate and fix it:

```
@daiv the pipeline is failing, can you fix it?
```

DAIV inspects the pipeline logs, identifies the root cause, and pushes a fix to the branch.

### Answer a question from DAIV

When your request is ambiguous in a way that changes the work, or the choice is yours to make, DAIV can post a question instead of guessing. The question mentions you and ends with "reply mentioning `@daiv` with your answer." To answer, leave a new comment that mentions DAIV. On GitLab, DAIV posts its question inside the discussion thread of the comment that triggered it, so replying in that same thread keeps the conversation together; on GitHub the question is a top-level comment, unless you asked on a diff line, where it is posted in that thread.

## Conversation continuity

DAIV keeps its context across the mentions on one pull request. Each new mention builds on the earlier ones, so DAIV knows the history of changes and discussion. If DAIV drifts or gets stuck, comment `@daiv /clear` to reset the conversation; see [Slash commands and skills](https://docs.daivagent.com/dev/features/slash-commands/#clear).

## Review reports

DAIV posts each review as a single comment on the pull request — findings grouped by severity (Critical / Important / Suggestions), open questions for the author, and, when there are Critical or Important findings, a short list of recommended actions. Reviews **stack**: a re-review posts a new report covering only the commits since the previous one (after a force-push, the next report covers the full change again and says so). A review requested when nothing has changed since the last one answers with a one-line "already reviewed" note instead of a fresh report, unless the last report left a dimension out.

When a detector fails, DAIV runs it once more. If it fails again, the report names its dimension and the commit its gap starts from, such as "Review unavailable for: security (since 1a2b3c4)". A detector that runs out of steps after it found something is not run again: the report lists its findings and names its dimension the same way. The next `/code-review` closes that gap, even without new commits: it starts from the commit the report names, or from the pull request's base when the report names none, and says which dimensions it completed. Because it covers commits that were already reviewed in other dimensions, it can repeat a finding from an earlier report. A dimension that fails again stays named, and DAIV tries it again only when another review is requested. When every dimension of a review fails, DAIV says the review could not be completed instead of posting a report.

Each report carries a hidden marker with its number and the commit it reviewed, and DAIV counts only the reports its own account posted. The re-review scope comes from those reports, not from the conversation, so `@daiv /clear` does not reset it. If you delete DAIV's earlier reports, the next review covers the whole pull request again.

To ask about a finding or have DAIV apply a fix, reply on the pull request and mention DAIV.

To review every push without a comment, run `/code-review` from CI through the jobs API's merge request target: see [Review every push to a merge request](https://docs.daivagent.com/dev/features/jobs-api/#review-every-push-to-a-merge-request).

## Review status

While DAIV runs `/code-review` on a pull request, the commit it reviews shows a `daiv/code-review` entry among the pull request's checks: a commit status on GitLab, a check run on GitHub. Every `/code-review` on a pull request gets one, whether it came from the jobs API, the MCP endpoint or a mention, unless an admin [disabled the skill](https://docs.daivagent.com/dev/customization/agent-skills/#turn-a-skill-off-or-on). The entry links to the review's run on its session page, unless the repository turned [`session_link`](https://docs.daivagent.com/dev/customization/repository-config/#repository-settings) off.

| The review                                                           | GitLab status | GitHub check | Description                                              |
| -------------------------------------------------------------------- | ------------- | ------------ | -------------------------------------------------------- |
| waits to start                                                       | `pending`     | queued       | Review queued                                            |
| runs                                                                 | `running`     | in progress  | Review in progress                                       |
| posted its report                                                    | `success`     | `success`    | Review completed                                         |
| found no commits since the last review, and no dimension to complete | `success`     | `success`    | Already reviewed: no new commits                         |
| was stopped                                                          | `skipped`     | `neutral`    | Review stopped                                           |
| failed                                                               | `skipped`     | `neutral`    | Review failed                                            |
| asked a question                                                     | `skipped`     | `neutral`    | Review waiting for an answer                             |
| never started                                                        | `skipped`     | `neutral`    | Review did not start, followed by why when DAIV said why |
| waited while you pushed                                              | `skipped`     | `neutral`    | Superseded by a review of a newer commit                 |

No outcome is a failure, so the entry never fails a pipeline or a required check.

- A job, or a mention on a pull request no DAIV session owns, shows queued while it waits for its session. A mention on a pull request a session owns shows its entry once its run starts.
- When you push while a review waits, the entry on the older commit finishes superseded, and the review shows in progress on the commit it starts on.
- The entry stays on the commit DAIV reviewed. A push during the review leaves it there, and the new commit has no entry until a review of it starts.
- Reviews of one commit share its entry: it stays in progress until the last of them ends, then shows how that one ended.
- While an admin has [`/code-review` disabled](https://docs.daivagent.com/dev/customization/agent-skills/#turn-a-skill-off-or-on), DAIV answers a request for it by saying so, and the commit gets no entry. A review that was already queued ends as one that did not start. A repository's own `code-review` skill still runs, without an entry.

### Review status on GitLab

The status joins the pipeline the merge request shows for the reviewed commit, whether that pipeline still runs or has finished, and DAIV never creates a pipeline for it. A merge request without a pipeline for that commit, such as one in a project without CI, gets no entry, and the review runs as usual.

A finished pipeline runs again while the review runs, then settles back to its CI result. "Pipelines must succeed" and auto-merge wait for the review to end. [Pipeline watch](https://docs.daivagent.com/dev/features/pipeline-watch/index.md) does not judge the pipeline again because of the entry.

The merge request's page shows the entry only as the pipeline's state, so DAIV also reacts with 👀 on the merge request while one of its reviews shows queued or in progress, and takes the reaction off once none does. A review without an entry gets no reaction.

GitLab skips only a job that has not started, so a review that did not complete first finishes its running job as `success`, then adds a `skipped` job that GitLab lists in its place. A GitLab version that does not accept skipped commit statuses keeps the `success`, with the review's outcome in its description.

### Review status on GitHub

The check run needs the App's **Checks** permission with **Read & Write** access; see [GitHub App permissions and events](https://docs.daivagent.com/dev/getting-started/platform-setup/#github-app-permissions-and-events). An installation whose owner has not accepted that permission shows no check, its reviews run as usual, and DAIV logs an error.

If you make `daiv/code-review` a required check, it holds the merge while the review runs. Once the review ends, `neutral` passes it like `success`.

### Turn off the review status

To stop adding the entry, and the 👀 reaction on GitLab, in a repository, add this to its `.daiv.yml`:

```
pull_request_assistant:
  review_status: false
```

Reviews keep running and posting their reports. An entry already queued or in progress still finishes when its review ends.

## Custom review rules

Define team-specific review rules in `.agents/review-rules.md` at the repository root. Write them in plain language, one rule per bullet, with any path scope expressed in prose:

- *Every external API call in `src/payments/**` must set an explicit timeout.*
- *Never log request or response bodies.*
- *New Celery tasks must be idempotent.*

The code review agent checks for rule sources at the start of every review and, when any exist, runs a dedicated `cr-custom-rules` detector against the diff; each violation it posts cites the rule it enforces.

`.agents/review-rules.md` is optional: rules already written in your repository's `AGENTS.md` and `.agents/AGENTS.md` are a **secondary** source, which the agent mines for concrete conventions it can check against the diff. When sources disagree, `.agents/review-rules.md` wins. The detector is skipped only when none of these files exist.

Every custom-rule finding passes the same confidence gate and skeptical aggregation as built-in findings, so a noisy `AGENTS.md` does not flood the review.

## Turn off the assistant

The pull request assistant is on by default. To turn it off for a repository, add this to its `.daiv.yml`:

```
pull_request_assistant:
  enabled: false
```

[Repository configuration](https://docs.daivagent.com/dev/customization/repository-config/index.md) lists every feature toggle.

## Related pages

- [Slash commands and skills](https://docs.daivagent.com/dev/features/slash-commands/index.md) — invoke `/code-review` from a merge request, and write custom skills to extend it
- [Sandbox](https://docs.daivagent.com/dev/features/sandbox/index.md) — the isolated container where DAIV reproduces and repairs failing pipelines
- [Sessions](https://docs.daivagent.com/dev/features/sessions/index.md) — follow a running review and revisit what the agent changed
- [Repository configuration](https://docs.daivagent.com/dev/customization/repository-config/index.md) — tune review behaviour per repository with `.daiv.yml`
