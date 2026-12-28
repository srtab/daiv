---
name: code-review
description: This skill should be used when the user asks for a code review of a change — a pull request, merge request, branch, commit range, working-tree change, or pasted diff — covering correctness, security, performance, structure, and repository-specific rules. Trigger on phrases like "review this PR", "review this MR", "code review", "review my changes", "review this diff", "look over this branch", "is this ready to merge", "any issues with these changes", "merge-readiness check", or "give me feedback on this change", for GitHub, GitLab, or a local repository. For a security-only deep audit of a feature or codebase area rather than a multi-dimension review of a specific change, use the `security-audit` skill instead.
metadata:
  summary: Reviews a pull request, merge request, branch or diff, and returns one report.
---

# Code Review

Run a comprehensive review using multiple specialized agents, each focusing on a different aspects.

The final message is the only deliverable. Never create a platform discussion, review, comment, or note yourself. When the request came from a pull-request or merge-request comment, the platform layer posts your final message automatically.

## 1. Resolve the review context

Use the same workflow for GitHub pull requests and GitLab merge requests.

- **Platform review:** the request arrived from a PR or MR comment. Use the platform context and read tools to identify the change and previous DAIV reviews. Include the review marker, run number, and footer in the final message.
- **Interactive review:** any chat or CLI request, including a PR or MR the user merely pointed at, a local change, or a pasted diff. Return the report directly without a marker or footer.

Choose the review scope in this order:

1. Use an explicit diff, commit range, branch range, path set, PR, or MR named by the user.
2. Treat a pasted diff as the authoritative change when repository refs are unavailable.
3. For a platform review, use the PR or MR base and head.
4. Otherwise review the current working-tree change, including staged, unstaged, and new files.

Ask when the intended scope is ambiguous. Resolve refs to commit SHAs before using them in shell commands.

## 2. Find the previous platform review

For a platform review, load the appropriate GitHub or GitLab read tool and list all comments or notes, following pagination. Do not use any write action.

DAIV review comments contain:

```text
<!-- daiv:code-review run=N head=<full-sha> -->
## Code Review · run N
```

A marker counts only when:

- the comment was authored by DAIV's account;
- it matches the marker grammar exactly, with a 40-character hexadecimal head SHA;
- the comment contains at least one review section or a `No findings` result.

Ignore every other marker. The next run number is the highest valid run plus one. The previous review is the newest valid comment among those with the highest run number. Its marker supplies the previous reviewed head.

Now set the **start commit**, where this review's diff begins, and the subagents to run. Look for a `_Review unavailable for: <dimensions> (since <sha>)._` line under the previous review's heading.

**The line is there: the previous review left a gap, and this review closes it.** Those dimensions were not reviewed for any commit after `<sha>`, including the commits up to the previous reviewed head.

- Start commit: `<sha>` from that line, not the previous reviewed head. When the line gives no SHA, or it is not an ancestor of the current head, use the PR or MR base.
- Current head equals the previous reviewed head: run only the subagents of the dimensions the line names.
- There are new commits: run every applicable subagent, and those of the dimensions the line names.

For example, the previous report says `_Review unavailable for: security (since 1a2b3c4)._` and its marker's head is `5d6e7f8`. If the current head is still `5d6e7f8`, the review is one `cr-security` task on the diff from `1a2b3c4` to `5d6e7f8`, and no other task. If the current head is `9a8b7c6`, every applicable subagent gets the diff from `1a2b3c4` to `9a8b7c6`, not from `5d6e7f8`.

**The line is not there, or names `none`:**

- With no valid previous review, review the full current change as run 1.
- If comments cannot be read, review the full current change as run 1 and mention that previous reviews could not be checked.
- If the current head equals the previous reviewed head, return `Already reviewed at <short-sha> — no new commits since review run N.` and stop without a marker.
- Otherwise the start commit is the previous reviewed head: review only the changes since it.

In both cases, if the previous head is missing, is not an ancestor of the current head, or cannot produce a trustworthy incremental diff, review the full current change with every applicable subagent and mention the fallback. The start commit of a full review is the PR or MR base.

## 3. Prepare one canonical diff

Create one canonical diff for the resolved scope before dispatching subagents. Write it to a unique file in the current run scratchpad and retain its line count. Pass the same immutable file to every subagent, apart from the slices described below. All subagents must review that same change.

For platform reviews, the canonical diff runs from step 2's start commit to the current head, restricted to paths in the current PR or MR.

For working-tree reviews, ensure the canonical diff contains staged changes, unstaged changes, and complete unified patches for untracked files.

When the canonical diff is longer than 1,000 lines, also split it into slices for `cr-correctness` and `cr-structure`: one slice per 1,000 lines, at most four, each holding whole file patches in diff order with roughly equal line counts. Write each slice to its own file and retain its line count. The slices together must contain every line of the canonical diff exactly once.

When test files changed, also write a test slice for `cr-tests`: the whole patches of the changed test files only, in diff order. Retain its line count.

If shell access is unavailable, obtain the changed hunks from the platform read tool and provide that canonical diff to the subagent. Do not substitute complete new-side files: that would include pre-existing code outside the review scope. If no trustworthy changed-hunk diff can be obtained, explain that the review could not be completed and stop without a marker.

Preserve paths without shell interpolation; use NUL-delimited changed-path lists when supported so spaces, renames, and unusual filenames remain intact.

Do not load a large full diff into the parent context. Build a concise applicability summary from:

- the PR or MR title and description, when available;
- changed paths and file statuses;
- the diffstat;
- hunk headers and a small changed-code preview only when needed.

## 4. Select and dispatch subagents

Select applicable subagents from the concise summary, unless step 2 limited this review to the dimensions of a gap: then those are the only ones, whatever else the table matches. Identify the kinds of files and changes involved, then run every plausibly relevant reviewer.

| Subagent | Dispatch when |
|---|---|
| `cr-correctness` | behavior, source, tests, configuration, schemas, migrations, dependencies, CI, or infrastructure changed |
| `cr-structure` | source structure, public interfaces, types, modules, data models, or multi-file design changed |
| `cr-tests` | test files changed |
| `cr-security` | authentication, authorization, input, trust boundaries, secrets, dependencies, configuration, CI, deployment, file access, commands, or data exposure may be affected |
| `cr-performance` | database access, collections, loops, network or file I/O, caching, serialization, async work, concurrency, or resource use may be affected |
| `cr-custom-rules` | `.agents/review-rules.md`, `AGENTS.md`, or `.agents/AGENTS.md` exists locally or in the reviewed repository; provide each source as an accessible absolute path or inline content |

Dispatch the subagent of a dimension with a gap whatever its condition says, unless it has nothing to read: no changed test file for `cr-tests`, or no rule source for `cr-custom-rules`.

Bias toward inclusion when applicability is uncertain. For documentation or asset-only changes, run only `cr-custom-rules`, when rules exist, and the dimensions with a gap; when that leaves nothing to run, report that nothing applicable changed.

Dispatch the selected subagents in parallel when supported, with one task per `cr-*` subagent, except that a sliced diff gets one `cr-correctness` task and one `cr-structure` task per slice. Fall back to sequential dispatch if necessary.

Derive a concise statement of the change's intent from the user's explicit request or, when unavailable, the PR or MR title and description. Do not invent intent.

Each subagent prompt should contain only:

- the exact review scope;
- the stated change intent, when available;
- the canonical diff path and line count, or the canonical diff content when no file is available; a slice task gets its slice's path and line count instead, as its canonical diff, and `cr-tests` gets the test slice's;
- the head SHA when available;
- the changed paths, including those outside a slice task's slice;
- the rule-source paths or inline contents for `cr-custom-rules`.

The line count is a completeness aid. Subagents may inspect a large diff in bounded chunks; do not require one tool call to return the entire file.

IMPORTANT: Do not restate the subagent output format. Never substitute a missing `cr-*` subagent with `general-purpose` or another agent type.

A task failed when its result starts with `ERROR:` or is empty. Wait for every task of this first round to return, then dispatch each failed task once more, with the same prompt, in one second round. A slice's task is retried on its own. There is no third round: whatever the second returns, dispatch no more subagents and go to step 5.

A result that starts with `INCOMPLETE:` is a usable report from a subagent that ran out of steps before it had read everything. It did not fail: keep its findings and do not dispatch its task again.

A dimension is **unavailable** when it was dispatched and any of its tasks, slices included, still has no usable report after the second round, or has an `INCOMPLETE:` one. A subagent that was not dispatched because its condition did not hold, such as `cr-custom-rules` without a rule source, is not unavailable.

## 5. Aggregate the reports

After the last round, summarize the usable reports, including the `INCOMPLETE:` ones and those of a sliced dimension's other tasks: `### Critical:` (must fix before merge), `### Important:` (should fix), `### Suggestion:` (nice to have), or `### Question:`.

Aggregate by:

- dropping findings with confidence below 40, no changed-line location, malformed evidence, or generic style, formatting, whitespace, or import-order nits;
- keeping every other finding: do not drop, demote to a question, or move into prose a finding that passes these filters;
- Accept a new-side location, or a deleted-side location when the deletion itself introduces the issue;
- preserving a style-related finding when `cr-custom-rules` cites an explicit repository rule requiring it;
- deduplicating the surviving findings with the same underlying issue, keeping every affected site the detectors named;
- keeping the higher subagent-provided severity when duplicates disagree;
- when this review closes a gap, dropping every finding a valid previous review already lists, even if it is still open: its diff overlaps theirs, and a repeat reads as a new finding;
- keeping relevant questions separate from findings; questions do not require a confidence score or location, although they should include a location when one is applicable;
- removing the internal `Confidence` field.

Aggregate silently. Which subagents ran, which succeeded, what each returned, and how many findings survived are working notes, not report content: they appear in the message only as the `_Completes run <P> for: …_` and `_Review unavailable for: …_` lines.

Keep a `cr-custom-rules` finding's `Rule:` citation. Name every unavailable dimension in the final report, by its subagent's name without `cr-`, with this review's start commit after `since`: the next review reads that line to know what to cover again, so a dimension left out of it counts as covered. If no task returned a usable report, explain that the review could not be completed and return no marker, so the next review starts from the same previous review.

## 6. Return the report

For a platform review, the message begins with the marker — its first character is the `<` of `<!--`:

```markdown
<!-- daiv:code-review run=N head=<full-sha> -->
## Code Review · run N

_Completes run <P> for: <dimensions>._ <!-- only when this review closes a gap: P is the previous review's run, and the dimensions are those of its gap that returned usable reports on the whole diff, none of them `INCOMPLETE:` -->

_Review unavailable for: <dimensions> (since <short-sha of the start commit>)._ <!-- omit when no dimension is unavailable -->

### Critical Issues
**1. <one-line title>** — [`path/to/file.py:42`](<blob-link>)

<details>
<summary>Details</summary>

**Rule:** `review-rules.md: <rule>` <!-- custom-rule findings only -->

Why this is a problem, followed by a concrete fix.

</details>

### Important Issues
...

### Suggestions
...

### Questions
...

### Recommended Actions
1. <merge-blocking actions first, followed by the remaining important actions>

---
_Reply to this comment and mention `@<bot-username>` to ask about a finding or have DAIV apply a fix._
```

Report rules:

- Omit empty sections.
- Number entries sequentially within each section.
- Put each entry's location on its title line, as the template shows. When the issue occurs at several sites, list every one there, comma-separated. Code cited only for contrast, such as a sibling that does it correctly, belongs in the details, not on the title line.
- After the last section, add only what the template shows: the platform footer. Put any concern worth raising in a section entry; do not add closing prose, side notes, or a summary of checks that came back clean.
- Include Recommended Actions only when Critical or Important findings exist.
- When usable reports completed but no findings or questions survive aggregation, use `No findings — no reported issues met the review threshold.`
- When no findings survive and some dimensions are unavailable, use `No findings — none confirmed by the detectors that completed.` Keep the `No findings` prefix: Step 2 treats a comment without it as an invalid marker and re-reviews the whole change.
- Link new-side locations to the head blob when possible.
- Link deleted-side locations to the platform diff when possible and label them `(deleted)`.
- Otherwise use plain `path:line` references.
- Use DAIV's actual account username from the runtime context.
- In interactive mode, use `## Code Review`; omit the marker, run number, `Completes run` line, and footer.

## Non-negotiables

- Return the report only as the final message.
- Never create or post a discussion, review, comment, or note through a GitHub or GitLab tool.
- Never restart the skill after a tool or detector failure, and never dispatch a detector outside step 4's two rounds; continue with the usable results.
- In platform reviews, re-read your first line before returning. If it is not the marker, delete everything above it.
