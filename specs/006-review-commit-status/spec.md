# Feature Specification: Review Commit Status

**Feature Branch**: `006-review-commit-status`

**Created**: 2026-11-30

**Status**: Draft

**Input**: User description: "Show code review progress as a commit status (GitLab) / check run (GitHub) on the reviewed commit of a merge/pull request, replacing the temporary 👀 reaction proposed in srtab/daiv#1879." The review of that pull request concluded:

- A review started from CI through the jobs API is fire-and-forget: the CI job ends as soon as DAIV accepts the review, and nothing on the merge request shows that it is running until the report appears. Reviews started from MCP or a mention have the same gap, on both platforms.
- An entry on the reviewed commit sits where people look for "is something still running", links to the run, says how the review ended, and is keyed by commit, so reviews of different pushes need no bookkeeping. A reaction on the merge request says none of that, and keeping it right across overlapping reviews needed shared state of its own.
- On GitLab such an entry is a job inside a pipeline. Unless the feature is built around that, it can hide failing CI, hold merges and wake DAIV's own pipeline watch.

Throughout, "merge request" means a GitLab merge request or a GitHub pull request, and "review entry" means DAIV's commit status on GitLab or check run on GitHub.

## Clarifications

### Session 2026-11-30

- Q: When a repository has not set anything in `.daiv.yml`, does DAIV add its review entry? → A: Yes. The entry is on by default on both platforms, and a repository turns it off in `.daiv.yml` (FR-012).
- Q: On GitLab, when the merge request's pipeline for the reviewed commit has already finished as a review starts, does DAIV still add its entry? → A: Yes, as CodeRabbit does. The entry goes on that pipeline whether it is running or finished, and a finished pipeline runs again until the review ends (FR-008).
- Q: While a review waits for its session to free up, does the commit already show DAIV's entry as queued? → A: Yes. The queued state is in this feature, as its last priority (user story 4, FR-014).
- Q: When a review ends, does the entry say only how it ended, or also how many findings of each severity it posted? → A: Only how it ended, with the link to the run. No finding counts (FR-003).
- Q: Which refinements from planning does the spec adopt? → A: All three in the plan's research, approved with the plan: SR1 (FR-001, user story 1), SR2 (FR-014, user story 4) and SR3 (Edge Cases).

### Session 2026-12-02

- Q: Testing on GitLab 19.5.1 after srtab/daiv#1887 merged, the requester of srtab/daiv#1879 found the entry easy to miss: the merge request page shows it only as the pipeline's state, and its description only on hover in the pipeline graph. Does DAIV also mark the merge request? → A: Yes, on GitLab. The 👀 reaction proposed in srtab/daiv#1879 comes back beside the entry, not in its place. It is derived from the review entries, so it needs no bookkeeping of its own (FR-015, research R15, srtab/daiv#1896).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - See that a review is running, and how it ended (Priority: P1)

A developer pushes to a merge request whose CI asks DAIV to review each push. Without leaving the merge request, they see in its checks that DAIV is reviewing that commit, with a link to the run. When the review ends, the same entry says whether it completed, was stopped or failed, and still links to the run. Later, any commit of the merge request shows whether DAIV reviewed it.

**Why this priority**: It closes the gap that started this feature. Without it, a review started from CI is invisible for the minutes it runs.

**Independent Test**: Submit `/code-review` on a merge request through the jobs API. The reviewed commit shows DAIV's review in progress, linked to the run, within 30 seconds of the run starting (SC-001), and shows it completed once the report is posted. Repeat with a review that is stopped and with a review whose run fails; each entry says so.

**Acceptance Scenarios**:

1. **Given** a merge request with a pipeline for its head commit, **When** a code review of that commit starts, **Then** the commit shows a DAIV review entry in progress that links to the run.
2. **Given** a review in progress, **When** the review posts its report or its "already reviewed" note, **Then** the entry shows the review completed or already reviewed.
3. **Given** a review in progress, **When** its run fails or someone stops it, **Then** the entry's description says so, and the entry is not a failed check.
4. **Given** a review started by a mention or through the MCP endpoint, **When** it starts, **Then** the same entry appears as for a review started through the jobs API.
5. **Given** a GitHub pull request, **When** a review starts and later ends, **Then** the pull request shows a DAIV check in progress and then a completed check with the outcome.

---

### User Story 2 - Trust the merge request's CI result (Priority: P1)

A maintainer relies on the merge request's pipeline result, "Pipelines must succeed" and auto-merge. DAIV's review entry never makes failing CI look green, never fails a pipeline, never leaves one running after the review ended, and never makes DAIV's pipeline watch act on CI a second time.

**Why this priority**: Without these guarantees the entry does harm. A review tool whose status created a pipeline of its own has hidden failing CI on GitLab merge requests. On GitLab, this story ships with story 1 or not at all.

**Independent Test**: On a GitLab project that runs merge request pipelines, push a commit whose CI fails and review it. The merge request still shows the failed pipeline, no other pipeline appears, and once the review ends the pipeline's result is its CI result. Pipeline watch starts no new fix attempt. Then stop the worker mid-review; the entry is finished once DAIV records the run as ended.

**Acceptance Scenarios**:

1. **Given** a merge request whose CI pipeline for the reviewed commit failed, **When** a review runs and ends, **Then** the merge request shows the same failed result, and no other pipeline appears on it.
2. **Given** a GitLab merge request with no pipeline for the reviewed commit, **When** a review starts, **Then** DAIV adds no entry, creates no pipeline, and the review runs as usual.
3. **Given** "Pipelines must succeed" and passing CI, **When** a review ends with any outcome, **Then** the merge request can be merged.
4. **Given** a review whose run crashed, **When** DAIV records the run as ended, **Then** its entry is finished within 10 minutes.
5. **Given** a merge request whose CI DAIV watches, **When** DAIV's entry is added and later finished, **Then** pipeline watch neither treats the entry as a CI job nor judges the pipeline again because of it.

---

### User Story 3 - Turn the entry off for a repository (Priority: P2)

A maintainer who does not want DAIV in their pipelines, for example because a running review holds auto-merge, turns the entry off in the repository's `.daiv.yml`. Reviews keep running and posting their reports.

**Why this priority**: The entry changes how long a GitLab pipeline runs, so repositories need a way out. Most repositories keep the default, so it comes after the stories that deliver the entry.

**Independent Test**: Turn the setting off, start a review, and check that no entry appears and the report is posted.

**Acceptance Scenarios**:

1. **Given** the setting is off, **When** a review starts, **Then** no entry is added and nothing else about the review changes.
2. **Given** an entry in progress, **When** the setting is turned off before its review ends, **Then** the entry is still finished when the review ends.

---

### User Story 4 - See a review that is waiting to start (Priority: P3)

A review job accepted while its session is busy waits before it starts. During that wait, the commit it will review shows DAIV's entry as queued, so the developer knows the request arrived. The same holds for a mention on a merge request no DAIV session owns. A mention on a merge request a session owns waits in that session's inbox, where its run may be created later or replaced, so its entry appears when its run starts; the 👀 on the comment already acknowledges it.

**Why this priority**: Most reviews start within seconds, so the wait is rarely visible. It matters only when a merge request's session is busy, and the feature is useful without it.

**Independent Test**: Start a review on a merge request whose session is running another run. The commit shows the entry as queued, then in progress once the review starts.

**Acceptance Scenarios**:

1. **Given** a review job accepted while its session is busy, **When** it waits, **Then** the commit it will review shows DAIV's entry as queued, linked to the run.
2. **Given** a queued review, **When** it starts on a newer commit because someone pushed during the wait, **Then** the entry on the older commit is finished as superseded, and the newer commit shows the review in progress.
3. **Given** a queued review, **When** it never starts, for example because the merge request was merged, **Then** its entry is finished with that reason.

---

### Edge Cases

- **Push during a review**: the entry stays on the reviewed commit and finishes there. The new commit has no entry until a review of it starts.
- **Push in the seconds between the checkout and the first entry**: the entry may sit on the newer commit. The report names the commit it reviewed, and the next review corrects the entry.
- **Two reviews of the same commit at once**, such as a rerun CI job and a mention: the entry shows in progress until the last of them ends, then that review's outcome.
- **Commit already reviewed**: the review answers with its "already reviewed" note, and the entry finishes as already reviewed.
- **Pipeline finished before the review started** (GitLab), as with a review started from a mention after CI: DAIV still adds the entry, so the pipeline runs again until the review ends, then settles back to its CI result. The plan establishes whether the platform then repeats its notification for that result. If it does, the docs say so.
- **Merge request pipeline and branch pipeline for one commit** (GitLab): the entry goes on the pipeline the merge request shows.
- **The platform cannot attach the entry to that pipeline** (GitLab version or behaviour): DAIV adds no entry rather than let a new pipeline be created, and the review runs as usual.
- **Missing permission**, such as a GitHub App installation whose owner has not accepted the new permission: reviews run without entries, and the operator can tell why from DAIV's logs.
- **The platform is slow or unavailable**: the review starts anyway. An entry that could not be finished is finished by DAIV's recovery once the platform answers.
- **Run ends waiting for input**: the entry finishes, and its description says the review is waiting for an answer.
- **Session links turned off** for the repository: the entry carries no link to the run.
- **Merge request reaction across reviews** (GitLab): the 👀 stays on while any review of the merge request shows queued or in progress, on any commit, including a queued review superseded by a push. It comes off when the last one finishes.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: DAIV MUST show a review entry, under one fixed name, on the commit a code review covers, for every run that reviews a merge request with DAIV's code review command, whatever started it: the jobs API, the MCP endpoint (both also through CI identity tokens) or a mention. The dashboard form and schedules cannot target a merge request.
- **FR-002**: The entry MUST show in progress from when the review run starts working on the commit until the run ends.
- **FR-003**: When the run ends, the entry MUST move to a finished state whose description says only how the review ended: completed (report posted), already reviewed, stopped, failed, or waiting for input. It carries no finding counts.
- **FR-004**: A finished entry MUST NOT count as a failure that fails a pipeline or a required check, whatever the review's outcome.
- **FR-005**: The entry MUST link to the run in DAIV, unless the repository has turned session links off.
- **FR-006**: An entry MUST concern one commit only. A review of one commit MUST NOT change another commit's entry, except to finish a queued entry it superseded (FR-014).
- **FR-007**: While any review of a commit runs, the commit's entry MUST show in progress. It finishes with the outcome of the last review to end.
- **FR-008**: On GitLab, DAIV MUST add the entry only to the pipeline the merge request shows for the reviewed commit, whether that pipeline is still running or has finished, and MUST NOT cause a pipeline to be created. When there is no such pipeline, or the entry cannot be kept to it, DAIV adds no entry.
- **FR-009**: An entry MUST reach a finished state within 10 minutes of DAIV recording its run as ended, however the run ended, crashes and worker restarts included.
- **FR-010**: Pipeline watch MUST NOT treat DAIV's entry as a CI job, and MUST NOT judge a pipeline again or start a fix attempt because DAIV's entry changed that pipeline.
- **FR-011**: Failing to add or update an entry MUST NOT fail or stop a review, nor delay its start by more than 5 seconds. Each failure is logged so the operator can tell why an entry is missing or unfinished, without disclosing credentials.
- **FR-012**: A per-repository setting in `.daiv.yml` MUST turn entries on or off, and it is on by default. Turning it off stops new entries; entries already in progress are still finished.
- **FR-013**: The user documentation MUST describe the entry on the pages for code review, the jobs API's review-every-push section, the `.daiv.yml` reference and the GitHub App permissions, including the new permission and that existing installations must accept it.
- **FR-014**: A review accepted while its session is busy MUST show its entry as queued on the commit it will review, when it is a job on any merge request or a mention on a merge request no DAIV session owns. That entry MUST be finished, as superseded or with the reason the run did not start, when the review starts on another commit or never starts. A mention on a merge request a session owns shows its entry from when its run starts.
- **FR-015**: On GitLab, while any entry of a merge request shows queued or in progress, DAIV MUST react with 👀 on the merge request, and MUST take its reaction off once none does. The reaction follows the entries: a review without an entry gets none, and the `.daiv.yml` setting (FR-012) turns both off. Failing to set the reaction falls under FR-011, and DAIV's recovery MUST set a reaction left wrong. GitHub lists the check run on the pull request and gets no reaction. The code review page and the `.daiv.yml` reference describe it.

### Key Entities

- **Review entry**: DAIV's mark on one commit of a merge request, on the platform: a fixed name, a state (queued, in progress or finished), a description of the outcome and a link to the run. DAIV keeps what it needs to finish it.
- **Review reaction**: DAIV's 👀 on a GitLab merge request while any of its entries shows queued or in progress. It is set from the entries, never stored on its own.
- **Code review run**: a Run whose request is DAIV's code review command on a merge request, with the commit it reviews. Several may concern the same commit.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: For reviews on merge requests that qualify for an entry, the entry shows in progress within 30 seconds of the review starting in at least 95% of reviews.
- **SC-002**: No entry stays in progress or queued more than 10 minutes after DAIV recorded its run as ended, reviews interrupted by a crash or restart included.
- **SC-003**: No merge request shows a pipeline result other than its CI's once DAIV's review has ended, and DAIV causes no extra pipeline on any merge request.
- **SC-004**: DAIV's entry causes no CI fix attempt and no repeated CI judgment by pipeline watch.
- **SC-005**: No review fails, stops or posts a different report because its entry could not be set.
- **SC-006**: From the merge request alone, a developer can tell whether DAIV reviewed a given commit and open that review's run in one click.
- **SC-007**: On GitLab, no merge request keeps DAIV's 👀 more than 10 minutes after its last entry left queued or in progress.

## Assumptions

- **Why the entry is review-specific.** Spec 005 avoided review-specific switches because code review is one prompt among many. A commit entry, though, describes work on one fixed commit. A review examines a fixed commit and changes nothing, while a run that pushes moves the head, so its entry would be stale as soon as it publishes. Other runs on merge requests keep today's acknowledgement, the 👀 on the comment that mentioned DAIV.
- **What counts as a code review.** A run whose request is DAIV's `/code-review` command, as a mention or as a job's prompt. A free-form prompt that asks for a review does not get an entry, and neither does a chat turn in a session that owns a merge request.
- **On by default.** On GitHub a check holds a merge only if the repository makes it required. On GitLab the entry never fails a pipeline; it only keeps it running while the review runs, which teams that review from CI generally want before auto-merge, since a review posted after the merge is too late.
- **No pipeline, no entry, on GitLab.** A review started from CI always has a pipeline. Projects without CI get no entry rather than a pipeline created for DAIV. A review started by a mention still gets the 👀 on that comment.
- **Permissions.** On GitLab, DAIV's user already has the Maintainer role, which can post commit statuses. On GitHub, the App needs a permission it does not have today. Installation owners must accept it, and until they do, reviews run without entries.
- **Out of scope**: failing the entry on Critical findings or errors (a later opt-in could build on this entry), finding counts in the entry, and any change to the review report. The 👀 reaction on the merge request proposed in srtab/daiv#1879 was out of scope until live testing showed the entry is easy to miss on GitLab; FR-015 adds it beside the entry.
- **Risks the plan must settle**: GitLab's behaviour when an entry is attached to a specific pipeline differs between versions and has open bugs (gitlab-org/gitlab#300720, gitlab-org/gitlab#443254), so the plan verifies FR-008 on the GitLab versions DAIV supports. Reopening a finished pipeline also sends pipeline events again, which FR-010 and the notification edge case cover.
