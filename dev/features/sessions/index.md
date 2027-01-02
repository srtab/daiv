# Sessions

DAIV records every agent execution in a **session**: one persistent conversation with the agent, tied to a repository and ref. Every way you can trigger DAIV (webhooks, the jobs API, the MCP endpoint, scheduled jobs, or a chat you type yourself) produces a session, and every time the agent runs in that session adds a **run** to it.

Your own sessions are listed in the [app sidebar](#the-app-sidebar). Its **Sessions** heading opens the full list (`/dashboard/sessions/`), with every session you can see. A session's page holds its transcript, its run timeline, and its timing and usage.

## Who can see a session

Admins see every session on every repository. Other users see their own sessions, sessions on repositories they can read on the Git platform, the sessions started by a GitLab or GitHub account they signed in to DAIV with (matched by the account's id, not its username), and the sessions of [scheduled jobs](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md) they subscribe to. The same scoping applies to a session's page, its live updates and its retries.

## Who can answer a session

Answering a session means sending it a message, answering its question, retrying its failed run or sending it a [follow-up job](https://docs.daivagent.com/dev/features/jobs-api/#answer-a-question). You can answer a session you own while you can write every repository of it. You own the sessions you started, through DAIV or through a GitLab or GitHub account you signed in with, and the sessions of the [scheduled jobs](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md) you subscribe to. Admins can answer every session. **Stop** needs only ownership, so an owner who lost write access can still stop a run.

A [service account's](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts) session is also yours when you [subscribe](https://docs.daivagent.com/dev/getting-started/accounts/#subscribe-people-to-a-service-accounts-repositories) to its main repository on the service account's list, write every repository of the session and read every submodule DAIV checked out in it. An admin who subscribes needs only the subscription. Your reply runs as you, not as the service account: the new run is yours, it counts against your spend and your rate limit, and it uses your own MCP servers. The page says so above the message box: `Your reply runs as you: your spend, your rate limit and your MCP servers.`

A service account's API keys answer and stop only the sessions the service account owns. Its [jobs on a merge request](https://docs.daivagent.com/dev/features/jobs-api/#run-a-job-on-a-merge-request) still run in the session that owns the merge request, whoever owns that session.

When you can see a session but not answer it, a bar with a lock takes the message box's place and says why, and the question card's options are disabled:

| When                                                                                              | The bar says                                                                                                    |
| ------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| You own the session, or subscribe to its main repository, but can't write one of its repositories | `You can read this session. Answering it needs write access to <repositories>.`                                 |
| A service account started the session                                                             | `You can read this session. Only <service account>'s subscribers with write access, and admins, can answer it.` |
| Another person owns the session                                                                   | `You can read this session. Only <owner> and admins can answer it.`                                             |
| Nobody owns the session, such as one a webhook started, or its service account was deleted        | `You can read this session. Only admins can answer it.`                                                         |

If you own the session, the bar keeps **Stop** while a run is in flight.

If you lose the right to answer while the page is open, DAIV refuses what you send and the page says `You can't answer this session now. Reload the page to see why.` A message you typed goes back to the message box. Reload the page to see the bar.

## Sessions and runs

A session is the conversation. It has a repository, a ref, an origin (how it was first triggered), a title, and an optional link to an issue, a merge request, a schedule or a user.

A run is one agent execution inside a session. Retries, chat turns and API submissions that continue the session each add a run to the same session.

The agent gets its instructions once, in the session's first run: the system prompt, the repository's instruction files and [memory](https://docs.daivagent.com/dev/features/memory/index.md), and the list of skills. When something in them changes before a later run, such as the branch, the merge request, the date or a line of the memory, DAIV tells the agent in a message and leaves the instructions as they were, so the model provider can reuse the prompt it cached. DAIV writes the instructions again after a [`/clear`](https://docs.daivagent.com/dev/features/slash-commands/#clear), when the tools the agent always has change, for example after an upgrade, and when a run uses a model that DAIV gives its own guidance. It also writes them again when a run lacks a skill they name, or tools from another person's [personal MCP server](https://docs.daivagent.com/dev/customization/mcp-tools/#personal-servers), so they never show the next person in a session what only the last one had. The conversation itself stays as it was.

A run starts as **Queued** (waiting for the session's current run to end) or **Pending**, then becomes **Running**, and ends as **Done**, **Needs input** or **Failed**.

A run's record, with its token usage and cost, stays after DAIV deletes its full result: [Poll job status](https://docs.daivagent.com/dev/features/jobs-api/#poll-job-status) describes what a finished run's `result` holds by then.

A chat is a session whose origin is **Chat**, and each message you send is a run. A webhook event on an issue or merge request creates a session tied to it, and the single agent invocation is its first run.

A session can also span several repositories. A [jobs API](https://docs.daivagent.com/dev/features/jobs-api/#multi-repository-sessions) or MCP request with `shared_session` opens one session over several repositories, up to 5 by default, the first being the main one. The agent edits them together, each changed repository gets its own merge request, and the session page lists every repository and merge request. Only admins and users who can read all of its repositories can see such a session.

The same holds for the submodules DAIV checked out in a session, when a repository's `.daiv.yml` turns on [submodules](https://docs.daivagent.com/dev/customization/repository-config/#submodules-and-lfs): only admins and users who can read every such submodule's repository can see the session, and the session adds no observations to [repository memory](https://docs.daivagent.com/dev/features/memory/index.md). A submodule DAIV published shows as a repository card of its own, labelled with its path and the repository that records it.

### Session origins

Each session carries the origin that created it:

| Origin                | Source                                                                                                                                                                                                                    | Example                                                                    |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| **Chat**              | The dashboard chat                                                                                                                                                                                                        | You type a prompt and read the reply as it streams                         |
| **API Run**           | [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) `POST /api/jobs`                                                                                                                                    | A CI pipeline or script submits a prompt                                   |
| **MCP Run**           | [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md) `submit_job` tool                                                                                                                           | Claude Code or Cursor delegates a task                                     |
| **Scheduled Run**     | [Scheduled jobs](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md) dispatch                                                                                                                                | A weekly dependency audit fires on Monday                                  |
| **Background Run**    | A [hand-off](#hand-off-a-task) from the dashboard's new-session composer                                                                                                                                                  | You hand a task off to one or more repositories                            |
| **Issue Webhook**     | A GitLab or GitHub issue event                                                                                                                                                                                            | An issue is labelled `daiv`                                                |
| **MR/PR Webhook**     | A GitLab or GitHub merge request event                                                                                                                                                                                    | A reviewer mentions `@daiv` on a merge request                             |
| **Pipeline Webhook**  | A CI result that DAIV's [pipeline watch](https://docs.daivagent.com/dev/features/pipeline-watch/index.md) acts on                                                                                                         | DAIV starts a run to fix a failed pipeline on a merge request it published |
| **Delegated Run**     | A coordinator's `delegate_jobs` call ([orchestration](https://docs.daivagent.com/dev/features/orchestration/index.md)), including a leg follow-up that continues the session                                              | One repository's part of a multi-repository change                         |
| **Delegation Resume** | The run that resumes a coordinator once its delegated batch has finished ([orchestration](https://docs.daivagent.com/dev/features/orchestration/index.md))                                                                | The coordinator checks every leg's outcome and reports                     |
| **Submodule Merge**   | The run DAIV starts when a submodule merge request it opened was squashed or rebased as it merged ([submodules](https://docs.daivagent.com/dev/customization/repository-config/#after-a-submodules-merge-request-merges)) | DAIV points the parent's merge request at the commit the merge produced    |

## The app sidebar

The sidebar lists what needs you and your sessions, so any of them is one click away from every page:

- **New session**: the first row starts a session, as [Start a chat session](#start-a-chat-session) describes.
- **Needs you**: the first 3 items of [Home's Needs you](#home), in the same order, under a number that counts them all. Past 3, the last row, such as **2 more**, opens the **Needs you** tab of the [notifications page](https://docs.daivagent.com/dev/features/notifications/#the-in-app-list). When nothing needs you, the group is not there. [What an item that needs you shows](#what-an-item-that-needs-you-shows) explains the rows.
- **Sessions**: your own sessions, most recently active first, 8 at a time. **Show more** adds 8, up to 80; past that it opens the sessions list. The session you are viewing is always in the list, unless it shows under **Needs you**: a session there is not repeated here. Sessions a schedule started are listed under their schedule instead. The sessions a service account's jobs started are listed too when you can [answer](#who-can-answer-a-session) them as its subscriber; those its schedules started are not. [What a session's row shows](#what-a-sessions-row-shows) explains the rows.
- **Scheduled**: up to 10 schedules you own or subscribe to that are enabled or ran in the last 14 days. Select a schedule's name to open its page, or its list of sessions when you subscribe to it and are not an admin. Select the arrow before the name for its 3 latest runs: one row per run of the schedule, with the worst status across its repositories and, past one, how many repositories it ran on. A run on one repository opens its session; a wider one opens the sessions it started. **All runs** lists every session of the schedule. A schedule whose latest run failed or is waiting for input starts expanded; otherwise this browser remembers whether you expanded it. [What a schedule's row shows](#what-a-schedules-row-shows) explains the rows.
- **Settings**, the cog beside your account, slides in the pages you set up once: **Notification channels**, **API keys**, **Passkeys** and **Preferences** under **You**; **Sandbox environments**, **MCP servers**, **Skills**, **Plugins** and **Memory** under **Agent setup**; and for admins **Users**, **Configuration** and **Schedule templates** under **Admin**. Nothing changes on the page until you pick one. **Back** (or Escape) slides your sessions back in, and shows the number of things that need you while they are hidden.
- Your email, at the bottom beside the cog, opens a menu with **Help & docs**, **API documentation**, the version of DAIV and **Sign out**.

Each heading is a link: **Needs you** opens the **Needs you** tab of the notifications page, **Sessions** the list of every session you can see, and **Scheduled** the [schedules page](https://docs.daivagent.com/dev/features/scheduled-jobs/#manage-schedules).

From any page, press `n` to start a session, or `/` to open the sessions list with its search box focused. On those two pages the keys move you to the message box and to the search box. Neither does anything while you type in a field, or while a menu or a dialog is open.

The entry of the page, session, job, schedule or schedule run you are on is highlighted, with a violet bar at its left edge. A session or a schedule the sidebar doesn't list highlights its heading, **Sessions** or **Scheduled**, instead. The lists update without a reload, as runs start and finish and as what needs you changes. **Needs you** stays in place while you scroll the lists under it, unless the window is short or you have opened a session's jobs in it. Where the sidebar narrows to icons, **New session** comes first, and in place of the lists an exclamation mark with a number shows how many things need you and opens the **Needs you** tab, and **Sessions** and **Scheduled** open their pages.

To see more of long titles, drag the sidebar's right edge to widen it, or focus the edge and use the arrow keys; double-click the edge to reset it. This browser remembers the width. The sidebar never takes so much room that the page beside it gets cramped, so on smaller windows it widens less.

### What an item that needs you shows

- **Title** of the session, or the name of the schedule or service account, after an icon for what happened.
- **What happened**, such as **Needs input** or **Failed**, then the session's repository. An item about a schedule, a service account or an API key shows the details instead, such as why the schedule can't run.
- **The service account's avatar**, at the right, when the item is about one, a session it started or a schedule it owns.

Hover a row for the full text and the time, with **As admin** when a service account's session or schedule reaches you only because you are an admin. A session's row has the same **⋯** menu and the same **Jobs** line as under **Sessions**.

### What a session's row shows

- **Title**, after a pulsing dot while the session runs or a diamond while it waits for your input. An icon on the right shows that the session has a merge request: green while it is open, grey while it is a draft, violet once merged, red if closed.
- **Repository and age**, under the title. `+2` after the repository says the session works on 2 more. A path too long for the row keeps its last part, the repository's own name. The age is the time since the session, or a job it delegated, was last active: `5m`, `3h`, `2d`. While every session and job behind the list is on one repository, the rows leave this line out.
- **Failed**, in red before the repository, when the session's latest run failed. A run that someone stopped, or that never ran because its merge request was merged or closed, does not count.
- **Jobs**, under a session that [delegated work](https://docs.daivagent.com/dev/features/orchestration/index.md): how many, then up to 2 states, worst first, such as `6 jobs`, `1 failed`, `2 running`. Archived jobs and other people's are not counted or listed here, so the number falls as merge requests merge, while the page of the session that started them still shows every job. Select the line to list the 10 most recently active jobs. With more than 10, the last row, such as **2 more**, opens that page. The list starts open while you view one of its jobs, and this browser tab remembers the ones you open and close. A job whose starting session is archived, belongs to a schedule or is someone else's is in the sidebar only while you view it, on a row of its own; the sessions list always has it.

Hover a row for its full title, every repository it works on and when it was last active, and for its **⋯** menu (on a touch screen **⋯** is always there): open the merge request, copy the session's link, open it in a new tab, or archive it.

### What a schedule's row shows

After the schedule's name, the row says the first of these that applies:

- **Can't run**, in red: DAIV could not start its last run. [When a schedule can't run](https://docs.daivagent.com/dev/features/scheduled-jobs/#when-a-schedule-cant-run) lists the causes.
- **Running**, **Needs input** or **Failed**, after a dot: the state of its latest run, at its worst across the repositories. A run that someone stopped does not count as failed.
- **Paused**: the schedule is paused.
- **Ran** and a date, such as **Ran Dec 3**: a **Once** schedule that has run.
- The time of its next run.

## Home

**Home** (`/dashboard/`) opens with **Needs you**: what is waiting on you, up to 8 items. Questions come first, then failures (**Failed**, **CI still failing**, **Can't run**, **Paused**, **Key expired**), then **Found issues** and **Key expiring**, then **Needs attention**; newest first within each. The **Needs you** tab of the [notifications page](https://docs.daivagent.com/dev/features/notifications/#the-in-app-list) lists every item. The [sidebar](#the-app-sidebar) shows the first 3 on every page, and counts them all.

- **Needs input**: your session's latest run asked you a question. The item leaves when you answer.
- **Failed**: your session's latest run failed. The item leaves once a newer run starts in the session (**Retry** starts one), once you run the same prompt on the same repository again, or 14 days after the failure. The session stays in **Sessions**. A run you cancelled, or a job that never ran because its merge request was merged or closed, does not count.
- **CI still failing**: DAIV's CI watch on a merge request gave up. The item shows for 7 days.
- **Can't run**: one of your schedules cannot start its runs. The item leaves when the schedule starts a run again or you pause it. An admin also gets one for an active service account whose [default model can't be used](https://docs.daivagent.com/dev/getting-started/accounts/#a-service-account-that-cant-run), saying since when; it leaves when an admin saves the account's model, or when a job or a scheduled run of the account starts on its default model again.
- **Paused**: DAIV stopped waking one of your sessions on its own after [runs in a row that nobody asked for](#the-session-inbox). The item leaves when you send a message or start a run in the session.
- **Key expired**: for an admin, an active service account's API key [has expired](https://docs.daivagent.com/dev/getting-started/accounts/#when-a-service-accounts-key-is-about-to-expire). The item says since when, and leaves when an admin revokes the key.
- **Found issues** and **Needs attention**: the latest run of a job you started, here, through the API or from your editor, was classified that way. The item shows for 7 days, because a fix made outside DAIV leaves no trace DAIV can see. Findings of schedules, merge request and issue mentions, CI fixes and delegated jobs are not listed; they reach you as notifications.
- **Key expiring**: for an admin, an active service account's API key [expires within 14 days](https://docs.daivagent.com/dev/getting-started/accounts/#when-a-service-accounts-key-is-about-to-expire). The item shows the days left, and leaves when an admin revokes the key; once the key expires, **Key expired** takes its place.

A session counts once, as the first of these it matches: a question in a session whose CI watch gave up shows as **Needs input**. A session a coordinator delegated is not listed; the coordinator's session is. A session with no activity for 90 days leaves the list.

A [service account's](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts) sessions show in the **Needs you** of the people who hear its runs: its eligible subscribers, or every active admin when none is eligible. A question moves to every active admin once none of the subscribers who heard it is active and still subscribes ([When a waiting question moves to the admins](https://docs.daivagent.com/dev/getting-started/accounts/#when-a-waiting-question-moves-to-the-admins)). An active service account's failing schedules, the account itself while it can't run, and each of its keys in its last 14 days or past its expiry show in every active admin's, and leave while the account is [inactive](https://docs.daivagent.com/dev/getting-started/accounts/#deactivate-a-service-account). Their items show the service account's avatar and name beside the repository, and an item an admin got as an admin shows an **As admin** pill, except the account's own **Can't run**, **Key expiring** and **Key expired** items, which reach only admins. They leave as yours do: a newer run in the session, such as a subscriber's or an admin's answer, takes an item off, and so does the service account sending the same prompt on the same repository again in a new session.

Below **Needs you**, Home shows **Your week**: what the runs in your own sessions came to over the last 7 days. A column per day is stacked by outcome (**Changed code**, **Done, no changes**, **Needed you**, **Failed**), and the section lists the merge requests those runs worked on and where you started work from. A run you cancelled, or a job that never ran because its merge request was merged or closed, is not counted. A day's column opens your sessions that ran that day. Your recent sessions are in the [app sidebar](#the-app-sidebar).

Last comes **Ways to use DAIV**: how to start work from your Git platform (issue labels, mentions and slash commands), from your editor (this instance's MCP URL), and right here (**New session**). Fold it away with **Hide**; this browser remembers. A user who has not started a run yet sees only **Needs you** and **Ways to use DAIV**.

Team statistics are on **Insights**, linked as **Team insights** at the top of Home.

## Insights

**Insights** has two tabs, and a third for admins. **Activity** (`/dashboard/insights/`) shows how DAIV is used across the repositories you can see, and **Spend** shows what it spent; [Spend](https://docs.daivagent.com/dev/features/spend/index.md) describes that tab. **Impact**, for admins, shows whether delivery changed since DAIV started, what became of DAIV's merge requests and what a merged change cost; [Impact](https://docs.daivagent.com/dev/features/impact/index.md) describes it. On **Activity**, choose a period: **Today**, **7 days** (the default), **30 days**, **90 days** or **All time**.

- **Agent activity**: runs, success rate, runs that changed code and average duration, each compared with the period of the same length immediately before, up to the same time of day (the page names both periods). The success rate is the share of runs that succeeded among those that succeeded or failed.
- **Runs over time**: a column per day (per week for 30 and 90 days, per month for all time), stacked by outcome: changed code, done without changes, needs input, failed. A column opens the sessions active in its days. The chart is hidden for **Today**.
- **Sessions by origin**: each origin's sessions this period and the period before, the change, and a small bar per day. Every count for this period opens the session list it counts. The previous period and the bars count sessions with a run in those days, so later activity does not move them.
- **Code velocity**: see [merge metrics](https://docs.daivagent.com/dev/features/merge-metrics/index.md).

No figure here counts a run someone stopped, or a job that never ran because its merge request was merged or closed, as failed.

## Sessions list

**Sessions** lists sessions, most recently active first. Each row shows:

- A status dot while the latest run is **Running** (it pulses) or **Needs input** (a diamond). A failed latest run marks the row with a red edge. Other states, **Stopped** among them, have no mark.
- The title, generated from the first prompt or the issue or merge request subject, and beside it the merge request when there is one.
- Under the title, the repository and the branch.
- An icon for the session's [origin](#session-origins).
- The latest run's model and the session's run spend, then how long ago the session was last active, such as `5m`, `3h`, `13d` or `3w`, and the owner. Hover over the model for its provider, over the time for the date and time, and over the owner for their name. The run's duration is on the session's page. Run spend is the priced cost of the session's runs, the figure its **Spend** section totals; background spend is left out.

An API or MCP job that continues a busy session does not start at once. It joins the session's next run for its branch, shown as **Queued**, which starts when the current run ends ([The session inbox](#the-session-inbox) describes how).

The list shows your own sessions (**Mine**) or everyone's you can see (**Everyone**). **Mine** includes a service account's sessions you can [answer](#who-can-answer-a-session) as its subscriber; a subscriber who can only read them finds them under **Everyone** and in **Needs you** on **Home**. A link that carries a repository, merge request, schedule, batch or spend filter opens on **Everyone**.

### Filter the list

Search matches a session's title or repository. **Filter** (or the `F` key) opens the list of filters; pick one to see its values, and pick a value to apply it. Type in the box at the top of the menu to find a filter. **Repository**, **Spent by**, **Model** and **Provider** list their 50 most recently used values; type to find any other.

| Filter                                | What it does                                                                                                                                                                                                                                                         |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Status**                            | **Needs input**, **Failed**, **Running**, **Queued**, **Pending**, **Stopped** or **Done**, by the session's latest run. **Stopped** covers a run someone stopped, and one that never ran because its merge request was merged or closed or its session was archived |
| **Type**                              | One [origin](#session-origins)                                                                                                                                                                                                                                       |
| **Active**                            | When the session was last active: **Today**, **Last 2 days**, **Last 7 days**, **Last 30 days**, or a **Custom range** of two dates                                                                                                                                  |
| **Repository**                        | One repository of the sessions in **Mine** or **Everyone**; clearing it clears the merge request too                                                                                                                                                                 |
| **Spent by**, **Model**, **Provider** | Sessions with spend by that person, on that model or through that provider. The choices are those in the spend records you can see. These filters show only when you can see spend                                                                                   |

Each filter you apply shows as a chip under the toolbar, with the count on the **Filter** button. Select a chip to change its value, or its clear button to remove it; **Clear all** clears every chip, the search and a **From Spend** line, and keeps **Mine** or **Everyone**, the sort and the grouping.

Five more chips come only from links:

| Chip                   | Where the link comes from                                                                                                                                                                                                                                                                                                                                                                             |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Merge request**      | The **view sessions** link in a merge request description, or a repository card's menu; always paired with a repository, since merge request numbers are per project                                                                                                                                                                                                                                  |
| **Ran on**             | A day's column in **Your week** on **Home** or in **Runs over time** on **Insights**                                                                                                                                                                                                                                                                                                                  |
| **Schedule**           | The run count on a scheduled job                                                                                                                                                                                                                                                                                                                                                                      |
| **Batch**              | A multi-repository submission: one prompt sent to several repositories shares a batch                                                                                                                                                                                                                                                                                                                 |
| **Including archived** | A link that must show sessions whatever their state: the **view sessions** link in a merge request description, **Other sessions on !N** in a repository card's menu, a day in **Your week** on **Home** and its link to more merge requests, and a column in **Runs over time** or a count in **Sessions by origin** on **Insights**. The list then includes [archived sessions](#archived-sessions) |

A row or chart column on the [Spend](https://docs.daivagent.com/dev/features/spend/index.md) page opens the list with spend filters. A person, a model or a provider shows as its chip. A spend period, a repository, a trigger type or a background task reads as one **From Spend** line above the list, whose button clears them all. Together they match the sessions with one spend record that fits them all, so the list holds exactly the sessions behind the figure that linked there.

Filters combine, and they are in the URL, so you can bookmark or share a filtered list.

### Group and sort the list

**Display** sets how the list is laid out:

- **Group by**: **Date** (the default) puts sessions under the day they were last active, **Status** puts them under their latest run's status with a count of each, the states that need you first (**Needs input**, **Running**, **Pending**, **Queued**, **Failed**, **Done**, then sessions with no run), and **None** shows one list. Sorted by cost, the list has no date groups.
- **Sort by**: **Most recent** activity, or **Cost**, the session's run spend, costliest first, with sessions that have no priced spend last. With a spend period from the [Spend](https://docs.daivagent.com/dev/features/spend/index.md) page, the cost counts only the spend in that period.
- **Show archived** swaps the list for the [archived sessions](#archived-sessions), and an **Archived sessions** chip says so.

Sessions with a run in flight (**Queued**, **Pending** or **Running**) update their status dot and red edge in place, without a reload. Grouped by status, a session moves to its new group when its status changes.

### Archived sessions

An archived session is archived for everyone, not only for the person who archived it. It leaves **Sessions**, the app sidebar and **Needs you** on **Home**, and it takes no follow-ups until it is unarchived.

A filtered list that hides archived sessions says how many match: select **Show archived** under the list to see them.

Links that open the list with the **Including archived** chip are listed in [Filter the list](#filter-the-list). **Your week** and **Insights** count archived sessions too.

DAIV archives a session when its merge request merges. It archives every session that carries the merge request's number, ran on it or owns it: the session that opened it, its review and comment sessions, and the issue sessions that published it. DAIV holds a session back while it has live work:

- A session that owns another open merge request stays listed, and DAIV archives it when that merge request merges.
- A session with a run in progress or a waiting request that would start a run is archived when that work ends.
- A session that delegated work is archived once its legs have no run in progress and no open merge request.

Closing a merge request without merging does not archive the sessions on it. DAIV handles each merge once: a session you unarchive stays unarchived if the platform sends the same merge again.

An archived session refuses new work:

- A chat message is refused, with a message that says to unarchive the session first. So is a job that continues the session with `thread_id`, unless DAIV archived it because its merge request merged.
- A leg follow-up for it is refused, and one already waiting stops with *not run: its session was archived*; see [Following up a leg](https://docs.daivagent.com/dev/features/orchestration/#following-up-a-leg).
- A label or mention on its issue, a mention on its merge request, or a mention on a merge request it owns starts nothing. DAIV replies with a link to the session, once per mention and at most once a day for a label.
- Requests already waiting in its [inbox](#the-session-inbox), and a CI failure or finished delegated batch that arrives, wait there until the session is unarchived.

#### Continue a session after a merge

A job that names a session's `thread_id`, sent through the [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) or the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md), unarchives the session when DAIV archived it because its merge request merged. An integration that keeps one session per ticket therefore keeps the conversation when the requester replies after the merge.

Whether a job or a person unarchives the session, the agent starts again from the default branch of each repository whose branch was merged, and its next changes there open a new merge request. The session stays listed until that merge request merges or someone archives it.

The same goes for a session that stays listed after a merge, such as one over two repositories where only one merge request merged: its next run starts from the default branch of the merged repository and from the working branch of the other. A run already in progress when the merge request merges finishes on the merged branch.

A job can't continue a session a person archived. To keep jobs off a session that a merge archived, [unarchive it](#unarchive-a-session), then [archive it](#archive-a-session) yourself.

#### Archive a session

You need to be able to run agents on the session's repository. Archiving hides the session for everyone else, so check that nobody needs it first.

1. Open the session and select **⋯** → **Archive**, or in the sidebar, select the session's **⋯** → **Archive**.
1. In **Archive this session?**, select **Archive**.

#### Unarchive a session

You need the same access. The session comes back for everyone.

1. Open the archived session.
1. Select **Unarchive** beside **This session is archived.**, or **⋯** → **Unarchive**.

The session keeps its branch while its merge request is open, or when it was closed without merging. Once its merge request merged, it continues [from the default branch](#continue-a-session-after-a-merge).

## Session detail

Select a session to open its page (`/dashboard/sessions/<thread_id>/`), which holds:

- **Header**: the session's title (rename it with the pencil, when you can run agents on the repository), its status, **Started by** and the service account's name on a service account's session, and a **⋯** menu with **Copy session link**, the linked issue and, when you can run agents on the repository, **Archive** or **Unarchive** ([archived sessions](#archived-sessions)).
- **Transcript**: the conversation, streaming live while a run is active, whatever started it (chat, job, webhook or schedule). Reopening the page rejoins the stream: a fresh load replays the run from its start, and an automatic reconnect replays only what you missed.
- **Up next**: at the end of the conversation, what the session does next, in order. It lists each run still to start, as whom, with the requests that start it, then the updates the next run is told ([The session inbox](#the-session-inbox) describes them). A CI failure or finished delegated batch that DAIV does not act on says why, such as `not fixing: out of attempts`. A request DAIV could not handle shows in the conversation as a `not handled` line with the reason. A run DAIV started itself opens with the message it received, and **Show request** expands the full prompt the run got.
- **Sidebar**: repositories and merge requests, CI, the environment, usage and outputs.

The page updates in place whenever the session changes: a run starting or ending, a message joining **Up next**, a CI result. A page open in another tab, or watched by someone else, streams a chat turn you send. Without Redis (`DJANGO_REDIS_URL` unset), the page cannot hear about changes, so it checks every few seconds while a run is in flight.

Every run in the transcript has a link target, `<session URL>#run-<run id>`, that opens the session scrolled to that run. This includes the runs of a session whose transcript has [expired](#expired-sessions). Each row of the **Artifacts** list and the artifact viewer's header use it.

### The sidebar

From 1100px wide the sidebar is always open. Below that it is a sheet, which a summary button in the header opens. The button shows the main repository, `+N` for the others, the merge request (`!iid`, or a count) and a CI dot. The sheet opens on **Overview**, scrolled to the repositories with that section unfolded.

The sidebar has two tabs, and your browser remembers the tab and which sections you folded:

- **Overview**: foldable sections, each with a one-line summary beside its name while folded.
  - **Repositories** (**Repository** for a lone one): a card per repository.
  - **Environment**: the **Sandbox** and the **Model**.
  - **Context** and **Spend**: how full the model's context window is, and what the session has cost.
  - **Outputs**: the artifacts the session published and the screenshots the agent took for you, once there are any.
- **Info**: status, who started the session, its owner, the number of runs, when it was created and its **Session ID** (with a copy button). On a session that delegated work, it also lists the **Delegated jobs** of each batch ([Seeing the batch](https://docs.daivagent.com/dev/features/orchestration/#seeing-the-batch) describes them).

A repository card shows:

- The repository, tagged **Main** when the session spans several.
- The branch.
- The merge request, with its title and a **Draft** badge.
- The merge request's CI status, with **What DAIV found** when a run explained a failure.
- The lines added and removed, and the number of files changed.

A repository where the agent ran but changed nothing shows as a quiet card marked `no changes`. A repository DAIV could not publish shows the reason on its card.

Once a repository has a merge request, the card's **⋯** menu offers:

- **Open on GitLab** (or **GitHub**) and **Copy link**.
- **Other sessions on !iid**, on the main repository's card: the [sessions list](#filter-the-list) filtered to that merge request.
- **Fix CI failures**, for the people who can run agents on the repository: turns the [CI watch](https://docs.daivagent.com/dev/features/pipeline-watch/#turn-the-watch-on-or-off-for-a-merge-request) on or off for that merge request.

When the agent commits changes, DAIV creates or updates a merge request on the session's ref, and the repository card links to it and flags drafts. A repository card shows an open merge request that already exists for the ref even before the agent runs.

### Images and files in tool results

When a tool hands the agent an image or a file (a screenshot from the agent's [browser](https://docs.daivagent.com/dev/features/browser/index.md) or an MCP browser tool, or an image, PDF, audio or video file the agent opened with `read_file`), the tool's row in the transcript shows it under **Attached** when you open the row, both while the run streams and after a reload.

- Images show as thumbnails that open full size in a new tab. Up to three of them also show on the row while it is closed, with a count of the rest.
- PDFs, audio and video show as a chip with their size, which downloads the file.
- An image an MCP server only gives as a link to another site shows as a link, so viewing the transcript loads nothing from that site.

A screenshot the agent's browser takes for you, because you asked to see the page or the agent's reply points to it as evidence, also shows under the reply once the run finishes, with **Open** and **Download**, and in the session's **Outputs** as **Screenshot 1**, **Screenshot 2** and so on. The agent's other screenshots, which it takes to check the page itself, stay on their rows. These screenshots show only in DAIV: a reply the agent posts as a GitLab or GitHub comment does not include them.

Anyone who can see the session can open these files, as they can read the rest of its transcript: its owner, people who can read its repository, and admins. That includes screenshots from MCP servers a person connected with their own account, so a screenshot of a page they were signed in to is visible to everyone who can see the session.

DAIV keeps these files with the run in its file storage under `MEDIA_ROOT` for as long as it keeps the run. DAIV does not delete runs on its own, and deleting a run deletes its files, but the session's saved agent state still holds each file as the tool returned it. DAIV keeps PNG, JPEG, GIF and WebP images, PDFs, audio and video, within the size and per-run limits that [Artifacts](https://docs.daivagent.com/dev/reference/env-variables/#artifacts) lists. A file it did not keep shows the reason instead, such as `Too large to keep`, and runs from before DAIV kept these files show `Not saved`. The agent always gets the full tool result, whether or not the file was kept.

When the run's model cannot read images in tool results, as its provider profile says, the image is still kept for the transcript, and the agent gets a note in its place: that it cannot view the image, and, for a browser screenshot, to read the page snapshot instead.

## Artifacts

A run's final message is a paragraph of text, and the agent's workspace is discarded when the run ends. A task whose deliverable is a document (a dependency audit, a code-quality report, a changelog draft, a chart) needs somewhere else to put it. That place is an **artifact**.

The agent has a `publish_artifact` tool: it writes the file to its scratchpad (`/workspace/tmp/...`), publishes it, and gets back a URL that it includes in its final response. DAIV copies the file out of the sandbox into its own storage and attaches it to the run, so it stays available after the sandbox is gone and nothing is committed to the repository.

Published files appear in the transcript, in the turn that published them. Adjacent `publish_artifact` calls in one turn group into a single **Artifacts** card with one row per file. Each row shows the title (linking to the viewer, `/dashboard/sessions/<thread_id>/artifacts/<id>/`, in a new tab), a kind pill, the file size, and a download icon. A publish still in progress shows `Publishing`, and a publish that failed shows its path and the error message in red, in the same card as the files that did publish. Reloading renders the same rows, though publishes from consecutive model steps can land in separate cards. A session with no saved transcript still lists its artifacts on its page, one card per run, below the expired notice.

The limits on a file's size and on the files per run, and the storage that the `app` and `worker` containers must share, are on [Artifacts](https://docs.daivagent.com/dev/reference/env-variables/#artifacts) and in the [deployment guide](https://docs.daivagent.com/dev/getting-started/deployment/index.md). Deleting a run deletes its artifacts and their files.

Select **Artifacts** in the sidebar (`/dashboard/artifacts/`) for every artifact you can see across all sessions: those of your own sessions and of sessions on repositories you can read (admins see them all). The list is newest first, grouped by date (**Today**, **Yesterday**, **Previous 7 days**, **Previous 30 days**, then by month), 25 per page. Search by title or filename, and filter by **Kind** (**All kinds**, **Markdown**, **HTML**, **Image**, **Text** or **File**) and **Repository**. Each row links to the viewer, back to the session and run that produced it, and to a download.

The [jobs API](https://docs.daivagent.com/dev/features/jobs-api/#poll-job-status) and [MCP](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md) job-status responses list artifacts too, with absolute viewer and download URLs, so a CI pipeline or an editor assistant can hand the report to a person.

### Artifact viewers

The viewer depends on the file type:

| File type                                        | Viewer                                                                                          |
| ------------------------------------------------ | ----------------------------------------------------------------------------------------------- |
| Markdown (`.md`)                                 | Rendered on the server and sanitized, inside DAIV; **Copy source** copies the raw Markdown      |
| HTML (`.html`)                                   | Rendered in a sandboxed frame; **Full screen** expands the frame                                |
| Images (`.png`, `.svg`, `.jpg`, `.gif`, `.webp`) | Shown inline on a checkerboard, so transparency shows; select the image to open it at full size |
| Text, CSV, JSON, XML, YAML, logs                 | Shown as preformatted text; **Copy source** copies it                                           |
| Anything else (`.pdf`, archives)                 | Download only                                                                                   |

An HTML artifact's inline CSS and scripts run, in an opaque origin with no access to DAIV cookies, storage or pages. Fetch and XHR requests and form posts are blocked. Scripts, styles and fonts can still load over HTTPS, but images, audio and video load only from `data:` and `blob:` URLs.

Markdown and text files over 1 MiB are not previewed, and the viewer offers the download instead.

The viewer's header shows the artifact's kind, its repository, when it was published and last updated, and a link back to the run that produced it. **Open raw** serves the file as is, under the same sandbox policy, so opening an HTML report in its own tab is as safe as the embedded frame. Whoever can open the session can open its artifacts, and the viewer's breadcrumb links back to the **Artifacts** list.

## Revise an artifact

Ask the agent to change a report it already published, and it replaces the file instead of publishing a new artifact: the artifact keeps its URL. You need a session that holds the artifact: the agent reads and revises only the artifacts of the session it runs in, never those of another session.

1. In the session that published the report, send a message that says what to change, such as "add a section on licenses" or "make the table sortable". To point the agent at a specific artifact, paste its URL into the message.
1. Wait for the run to end. The agent edits the file and publishes it again with the artifact's id. If the file is no longer in its workspace because an earlier run published it, the agent copies it back first with `fetch_artifact`.
1. Open the artifact from the transcript. The URL is unchanged, the viewer's header shows when the artifact was last updated, and the transcript rows for it show the current title, type and size, marked **Updated**.

A revised artifact stays on the run that first published it, on the dashboard and in the per-run cards of a session with no transcript. The jobs API and MCP job-status responses list it under that run and under every run that revised it. DAIV keeps only the newest version, and a revision does not count towards the per-run file limit.

## Start a chat session

A chat is the interactive workspace where you work with the agent turn by turn. You need access to at least one repository that DAIV serves.

1. In the sidebar, select **New session** (`/dashboard/sessions/new/chat/`), or press `n`. **New session** on **Sessions** and on **Home** opens the same page.
1. In the **Workspace** card, leave **Mode** on **Chat**, then select **Add repository**, and pick the repository the session works on. The picker lists the repositories you can run on. Type to search by name, or narrow the list with **Language** (a repository counts when that language is at least 10% of its code) and **Topic**. The ref defaults to the repository's default branch.
1. To work from another branch, select the branch button on the repository's row, and pick the branch.
1. Optional: in **Environment**, pick the [sandbox environment](https://docs.daivagent.com/dev/features/sandbox-environments/index.md) the agent's commands run in. It stays on **Auto**, resolved for the main repository, until you pick one.
1. Optional: in the message row, next to **Send**, [pick a model and effort](#pick-a-model-and-effort). Left alone, the session runs on the model shown there, the main repository's default.
1. Type your first message and send it. The send button stays disabled until a repository is selected.

The session now has its own URL (`/dashboard/sessions/<thread_id>/`), which you can bookmark or share with teammates who have access. The repositories, their refs, the model, the thinking level and the sandbox environment are fixed from your first message for the life of the session. For what the workspace shows as the agent works, see [Chat workspace](#chat-workspace). To use a different repository, branch, model or environment, start a new session.

The ref is the branch the work is based on. When the agent opens a merge request, that ref is its target branch, and if the remote has deleted the branch by the time the agent publishes, the request targets the default branch instead. DAIV assigns the new merge request to you when your DAIV account is linked to the Git platform through OAuth login. If the ref already has an open merge request, the workspace shows it.

### Start a chat over several repositories

Use this for work that spans repositories, such as a backend change and the client that consumes it. In **Chat** mode the **Workspace** card takes up to 5 repositories, each listed once, on any branch; its hint shows the limit. An admin sets it, from 2 to 20, in **Configuration** under the **Jobs** group, or with `DAIV_JOBS_MAX_SESSION_REPOSITORIES`. Lowering it never affects a session already open.

1. In the **Workspace** card, add the first repository as in [Start a chat session](#start-a-chat-session). This is the main repository.
1. Select **Add repository** again, and pick another repository. The picker stays open, so you can pick several in a row; with a search or filter applied, **Select all** adds the matches up to the limit. Select a picked repository again to remove it.
1. Select the branch button on a row to pick its ref.
1. Repeat steps 2 and 3 for each other repository.
1. Optional: to change the main repository, select **Make main** on another row. Removing the main row promotes the next one.
1. Send your first message.

Once there is more than one repository, the main one is tagged **Main**. Its `.daiv.yml`, sandbox environment, skills and memory drive the session. In **Environment**, `Auto · <environment>` shows the environment resolved for the main repository while the field is on **Auto**.

The list is fixed after your first message: later turns reuse it, as in the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/#multi-repository-sessions). Every repository the agent changes gets its own merge request, as [Merge requests](https://docs.daivagent.com/dev/features/jobs-api/#merge-requests) describes.

### Pick a model and effort

The model picker is the model's name in the message row. Until you pick a model, it names the one your work runs on and follows the repositories you add: `claude-sonnet-5.5 · Medium`, or **Per repository** for a hand-off to several repositories, where each uses its own default. A schedule's page, a schedule template and the settings pages use the same picker.

1. Select the model's name.
1. Select one of the models you used last. For every other model, select **All models**, or type part of a name or a provider in the search field.
1. Optional: under **Effort**, select a level.

To go back to the default model, select the first row. It says where the default comes from: **Repository default**, when the repository's [`.daiv.yml`](https://docs.daivagent.com/dev/customization/repository-config/#model-overrides) sets a model, or **Site default**.

A provider can serve a model that it doesn't list. To use one, type its exact name in the search field, then select **Use “`<name>`” as an exact name** and the provider.

When the repository's own model can't be used, for example because an admin switched its provider off, the name turns amber. Pick another model for your message to run.

## Chat workspace

As the agent works, the workspace shows:

- **Setup**: before the agent starts, a list shows the steps that prepare the run, such as cloning the repository, connecting the MCP servers and starting the sandbox, each checked as it finishes. The list then folds to one line, such as **Ready in 9s**, which you can open again. When the run goes on without something, the line says so: **without sentry** when that MCP server didn't connect, **without Docker** when the sandbox started without the [Docker engine](https://docs.daivagent.com/dev/features/sandbox-environments/#docker) its environment turns on, **main not updated** when the sandbox kept its own copy of the branch, or **without superpowers’s hooks** when the run couldn't run [that plugin's hooks](https://docs.daivagent.com/dev/customization/plugins/#when-hooks-dont-run). That last one can also appear while the agent works, when a hook keeps taking too long. If a step fails, the list stays open at it. The line stays with the run: when a run that took steps ends, it is the first row under **Worked for**. Otherwise it stays above the answer.
- **Assistant text**: replies render as Markdown.
- **Progress updates**: the agent is told to say in one sentence what it is about to do before its first step, then to write a sentence or two when it finds something that changes its next step, changes approach or hits a blocker. Routine steps get no update. It can skip an update, most often the first one when your request is long. It is told to write them only in runs that can [ask you a question](#answer-a-question), so not in scheduled runs, CI fixes, delegated jobs or submodule updates. An issue or merge request gets only the closing reply, or the question the run ends on.
- **Steps**: consecutive steps (thinking and tool calls) collapse into one line that summarizes what they did, such as `read 3 files · ran 2 commands`, with any failures. Open it to list the steps, and open a step for its details.
- **Finished runs**: when a run ends, its steps, and the progress updates between them, fold behind one **Worked for 3m 12s · 14 steps** line. The answer, its artifacts and any question the agent asked stay visible below it, and an answered question collapses to one quiet line.
- **Progress**: when the agent plans with a todo list, a strip behind the message box names the step the run is on, and opens into the list.
- **Files changed**: the same strip lists the files the agent created or changed, with the lines added and removed. Select a file to jump to the tool call that touched it.

Only one run can be in flight per session at a time. While a run streams, select **Stop** to cancel it on the server. If DAIV has not started answering yet, **Stop** takes your message back: it leaves the conversation, the agent never sees it, and its text returns to the message box. Refreshing the page or losing the connection does not stop the run, because reopening the session rejoins the live stream. **Stop** is offered to the session's owner ([Who can answer a session](#who-can-answer-a-session)), on chat runs and on the runs a job or the session's inbox started. A run that a webhook started on an issue or merge request that no session owns streams without it.

A message you send while the session is busy is not refused. It shows as **Pending** and waits for the session's next run, which starts as soon as the current one ends and answers it together with anything else that arrived meanwhile. The page follows that run when it starts. [The session inbox](#the-session-inbox) describes the rule.

### Unsent messages

Text you leave in the message box is still there when you open the page again in the same browser. Each session keeps its own, and so does **New session**. It stays until you send the message, empty the box or sign out. If your sign-in expires, the text waits until you sign in again, and nobody else who signs in on that browser sees it.

DAIV's server receives the text only when you send it, so it doesn't follow you to another browser or device. If a message can't be sent, its text returns to the message box and an error says why. If the connection drops before DAIV answers, the page asks whether the message arrived, then and when you send the text again, so DAIV doesn't get it twice. With the same page open in two tabs, the text typed last is kept. Repositories, the model, the environment and the other choices on **New session** are not kept, and neither is what you type on a question card.

### Model, thinking level and sandbox environment

Each session pins three choices, set before your first message and fixed afterwards:

| Choice              | What it controls                                                                                                             | Default                                                                                                                              |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Agent model         | Which configured model the agent runs on                                                                                     | The main repository's [`models.agent`](https://docs.daivagent.com/dev/customization/repository-config/#agent) model, else the site's |
| Thinking level      | Reasoning effort, from minimal to extra high, set under **Effort** in the [model picker](#pick-a-model-and-effort)           | The main repository's, else the site's, if any                                                                                       |
| Sandbox environment | The [sandbox environment](https://docs.daivagent.com/dev/features/sandbox-environments/index.md) the agent's commands run in | **Auto**, resolved for the main repository                                                                                           |

A chat, a hand-off or a scheduled run that you left on the default keeps the model and thinking level of its first run, even when the repository or the site changes its default later. If that run used no thinking level, only the model is kept, and the level follows the default until a run uses one. A session that a webhook, the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) or [MCP](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md) started without a model follows the default at each run.

### Tools

The plug in the message row opens the **Tools** menu, where you switch [plugins](https://docs.daivagent.com/dev/customization/plugins/#switch-plugins-for-a-chat-a-hand-off-or-a-schedule) and [MCP servers](https://docs.daivagent.com/dev/customization/mcp-tools/index.md) on or off for this session. Unlike the three choices above, you can change them at any time: a change applies from the session's next run, and a session you reopen shows the switches it keeps.

## Expired sessions

The agent's working state expires after the time set by `DJANGO_REDIS_CHECKPOINT_TTL_MINUTES` ([Redis](https://docs.daivagent.com/dev/reference/env-variables/#redis) lists its default). DAIV saves a copy of each session's conversation when a run ends, so an expired session keeps its transcript and your next message picks up where it left off: DAIV restores the conversation from that copy before the run. If DAIV cannot restore the saved conversation, the run fails instead of starting without it. DAIV keeps saved conversations for as long as their session exists, and nothing prunes them automatically.

A session with no saved transcript, such as one whose state expired before DAIV saved it, shows `This session's state has expired. Start a new session to continue.` Select **New session** to start a fresh one.

## Answer a question

When a request is ambiguous, or a decision is yours to make, the agent stops and asks instead of guessing. The run ends in the **Needs input** status, and the last turn shows a card with 1 to 4 questions. Each question offers option buttons and a free-text field. This also happens in webhook and job sessions: the same card shows wherever a run ended on a question.

1. Open the session. A session that needs you also appears under **Needs you**, in the sidebar and on **Home**.
1. For each question, select an option. A question marked `Pick any that apply.` takes several, and selecting an option again clears it.
1. If no option fits, or the question has none, type your own answer in the free-text field.
1. Select **Answer**.

DAIV sends all your answers as one message, one line per question, and a question you left blank is sent as `No preference`. The agent starts a new run on the same session that picks up where it left off. You can also type a reply in the message box instead of using the card.

To decline the whole card, select **Skip** in step 4. The agent carries on with reasonable defaults, states the assumptions it made, and does not ask the same questions again.

The card is interactive only on the session's last turn, only while no run is in flight, and only when you can [answer the session](#who-can-answer-a-session). Once answered, it stays visible but inert: the options are disabled, the free-text field and the buttons are hidden, the options your answer picked stay highlighted, even after a reload, and your answer shows as the next message.

For job runs (a dashboard [hand-off](#hand-off-a-task), the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) or [MCP](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md)) and [scheduled](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md) runs, DAIV also sends a [notification](https://docs.daivagent.com/dev/features/notifications/index.md) that lists the questions. Chat runs do not notify, and webhook runs rely on the question comment on the issue or merge request, which mentions you.

## Hand off a task

A hand-off gives a task to the agent without a chat: you describe the task, DAIV runs it in one background session per repository, in parallel, and you are notified when each ends. You need access to at least one repository that DAIV serves.

1. Open the new-session page, as in [Start a chat session](#start-a-chat-session).
1. In the **Workspace** card, set **Mode** to **Hand off**. The hint now shows the [hand-off limit](https://docs.daivagent.com/dev/reference/env-variables/#jobs-api), `up to 20 repositories` by default.
1. Select **Add repository** and pick one or more repositories. The ref defaults to the repository's default branch, and you can pick another with the branch button on its row. The same repository can be listed twice, on two branches.
1. Optional: set the [hand-off fields](#hand-off-fields).
1. Describe the task in the message box, and select **Hand off**, the bolt next to the model picker.

You land on the **Sessions** list filtered to the hand-off's batch, where each repository's new session has its own row. If some repositories fail to submit, a warning there names them. If none can, you stay on the page with your message kept, and the **Workspace** card says why. Sessions started this way have the **Background Run** origin.

Switching **Mode** never removes repositories. While the list holds more repositories than a chat takes, or one repository twice, **Chat** is disabled and the card says what to remove. In the same way, **Hand off** is disabled while the list holds more repositories than a hand-off takes.

### Hand-off fields

| Field                      | What it does                                                                                                                                                                                                                                                                                                        |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Prompt                     | What you want the agent to do                                                                                                                                                                                                                                                                                       |
| Repositories               | Up to the [hand-off limit](https://docs.daivagent.com/dev/reference/env-variables/#jobs-api), 20 by default. Several form a [batch](#filter-the-list): each repository runs as an independent session                                                                                                               |
| Ref                        | The branch each run reads from, and the target of any merge request it opens. Defaults to the repository's default branch                                                                                                                                                                                           |
| Sandbox environment        | The [sandbox environment](https://docs.daivagent.com/dev/features/sandbox-environments/index.md) the run executes in. **Auto** lets DAIV choose for each repository                                                                                                                                                 |
| Agent model and **Effort** | The model and thinking level for every run, from the [model picker](#pick-a-model-and-effort) in the message row. Left alone, each run uses its repository's defaults                                                                                                                                               |
| **Tools**                  | The [plugins](https://docs.daivagent.com/dev/customization/plugins/#switch-plugins-for-a-chat-a-hand-off-or-a-schedule) and [MCP servers](https://docs.daivagent.com/dev/customization/mcp-tools/index.md) the runs load, behind the plug in the message row. Every session the hand-off starts keeps the selection |

DAIV notifies you on outcomes that need you: found issues, needs attention, needs input and failed. To silence a run, pass `muted` through the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) or the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md). For a scheduled run, use the schedule's **Mute notifications** setting.

## Retry a run

When a session's latest run fails, its failure marker in the transcript has a **Retry** button.

You can retry when all of these hold:

- You can [answer the session](#who-can-answer-a-session), and it is not archived.
- The failed run is the newest one, and no run is working or queued.
- The run was a chat turn, or an API, MCP, UI or scheduled run. A webhook run, a run delegated by another session, or a [job on a merge request](https://docs.daivagent.com/dev/features/jobs-api/#run-a-job-on-a-merge-request) reports back through its own flow and does not offer **Retry**.

To retry:

1. Open the session whose latest run failed.
1. In the transcript, select **Retry** on the failure marker.

**Retry** sends your next message in the same session: `The previous run failed. Please try again.` when the run got far enough to be in the conversation, or the run's own prompt again when it failed before that.

A run that was stopped (by you, by the session that delegated it, or by an interruption), or that never ran because its merge request was merged or closed, shows a grey marker without **Retry**. Send a message to carry on.

## The session inbox

Everything that asks an existing session to act arrives in its inbox:

- A CI result on a merge request the session published.
- A mention or a comment on that merge request.
- A chat message sent while the session was busy.
- A follow-up job.
- A delegated batch finishing.
- A coordinator's **Leg follow-up**, which asks a delegated session to continue its work.

Each one either **wakes** the agent or is only **remembered**:

- **Waking**: a person's request (a chat message, a mention, a follow-up job) and a leg follow-up always wake the agent. A CI failure wakes it only on a commit DAIV pushed, once per commit, while attempts are left ([Pipeline watch](https://docs.daivagent.com/dev/features/pipeline-watch/index.md) describes them). A finished delegated batch wakes it to carry on.
- **Remembered**: a CI pass, a pipeline that needs a person, a push someone else made to the branch, a merge or close, and a comment that does not mention DAIV. These start no run. They appear in the session's timeline as compact rows between runs, and the next run on the session gets them as context, so the agent knows the branch moved before it pushes.

How the inbox groups requests into runs:

- **One run per person and branch**: one run handles everything one person is waiting for on the session's branch. A message you sent to your session and a CI failure that arrived during the same run are answered together, in one run, when the current one ends.
- **Slash commands run alone**: a built-in slash command such as `/help` runs on its own, after what you sent before it and before what you sent after it, because DAIV answers a command only when it is the whole request.
- **Leg follow-ups run alone**: a leg follow-up runs on its own, as a **Delegated Run** that answers only its coordinator, with what the session remembered as context. DAIV never retries it, and it does not run when the session's merge request was merged or closed meanwhile, or the session was archived ([Following up a leg](https://docs.daivagent.com/dev/features/orchestration/#following-up-a-leg) describes it).
- **Different people, different runs**: requests from different people wait for runs of their own, one after another, so one person's request never runs with another's access or tools.
- **Which branch**: a message you sent while the session was busy, a follow-up job sent without a branch and a finished delegated batch follow the branch the current run publishes to. A mention or a CI result stays with its merge request's branch, and a run on another of the session's merge requests updates that merge request.
- **Warm sandbox**: a run that a warm sandbox started, on a branch someone pushed to, brings its checkout up to the remote first, unless it holds commits it has not published, and tells the agent it did.
- **A failed run**: DAIV starts another run for its requests only when it failed before the agent started working on them, for example when the repository could not be cloned, the sandbox could not start or the model provider did not answer, up to three attempts in all. Once the agent started working on them, a chat message, a mention and a finished delegated batch fail with the run, since the agent may already have acted on them and its changes stay in the session's sandbox: select [**Retry**](#retry-a-run) or send a message to carry on, and a mention gets a reply in its thread that DAIV could not address it. A CI failure is tried again either way, within the merge request's [attempts](https://docs.daivagent.com/dev/features/pipeline-watch/index.md). A follow-up job, a job on a merge request and a leg follow-up fail with their run. What the session only remembered goes to its next run.

A run acts as the person whose request woke it:

- A mention by a teammate runs as the DAIV account they signed in to with that GitLab or GitHub account, with its personal MCP servers, not the session owner's. A commenter who never signed in to DAIV with that platform account, or whose DAIV account is deactivated, gets no personal tools, even when a DAIV user shares their username or email.
- Before it starts, a run checks that the person it acts as may still run on the repository, except for a mention, which is checked where it is made. If that person may not, only their own requests fail.
- A session that an issue or merge request comment starts is owned by the DAIV account linked to the comment author's GitLab or GitHub account. Until that account is linked, it has no owner, and once it is linked, its sessions and runs, the merge requests those sessions own and its requests still waiting pass to that user.
- A run that DAIV woke for a CI failure acts as the session's owner. A run that resumes a finished delegated batch acts as the user who delegated it, muted when their run was.

DAIV stops waking a session on its own after 3 runs in a row that nobody asked for, and tells the owner, or the people who hear the session's runs when a [service account](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts) owns it. It still remembers CI failures and finished delegated batches. Sending a message or mentioning DAIV picks the session up again.

While a service account is inactive, a CI failure doesn't wake the sessions it owns: they only remember it, and **Up next** shows `not fixing: the service account is inactive`.

## Linking back to sessions

This applies to every session origin, wherever the agent commits.

When DAIV opens a merge request, its description carries a **view sessions** link. The link opens the **Sessions** list filtered to that request, so it covers every session that worked on it, the one that opened it and each later one that addressed a review comment, and it keeps working as sessions are added. A session that produced several requests cannot tell which one the reader came from, so the link then opens the producing session's transcript instead, and so it does before any request is known.

Every commit DAIV makes also carries the producing session as a git trailer:

```
DAIV-Session: https://daiv.example.com/dashboard/sessions/<thread_id>/
```

Unlike the description, the trailer is per commit and append-only. It survives a rewritten description, reaches requests that DAIV only adopts (whose description it leaves untouched), and travels with the commit when it is squashed or cherry-picked. It joins any trailer block the commit message already ends with, so `Co-authored-by` and `Closes` keep working.

An admin turns both off for the whole instance under **Configuration** → **Agent** → **Link sessions from merge requests**, or for one repository with `session_link: false` in `.daiv.yml` ([Repository configuration](https://docs.daivagent.com/dev/customization/repository-config/index.md) lists it).

## Link to a session from outside DAIV

When the agent posts somewhere else, such as a comment on a Jira issue through an [MCP server](https://docs.daivagent.com/dev/customization/mcp-tools/index.md), the comment can link back to the session that wrote it:

```
https://daiv.example.com/dashboard/sessions/<thread_id>/
```

The agent knows this address in every session, but adds it only when you ask for it, in the prompt or in a [skill](https://docs.daivagent.com/dev/customization/agent-skills/index.md). For example, a skill that analyzes a ticket can end with this instruction:

```
Post a two-sentence summary as a comment on the ticket, and end it with a link to this session.
```

Opening the link needs a DAIV account that can see the session. A finished session opens at the answer of its last run, so after a follow-up message that is the newer answer, not the one the comment came from.

**Link sessions from merge requests** and `session_link` are about the git platform, so turning them off does not stop the agent from linking the session in a ticket. It does tell the agent to keep the link out of commits, merge requests, issues and comments on GitLab or GitHub. That is an instruction to the model, and DAIV does not check what the agent posts.

## Related pages

- **Sandbox environments**

  ______________________________________________________________________

  Configure the named environments the agent's commands run in, and how Auto resolution picks one.

  [Sandbox environments](https://docs.daivagent.com/dev/features/sandbox-environments/index.md)

- **Scheduled jobs**

  ______________________________________________________________________

  Recurring agent runs, each dispatch creating a session per repository.

  [Scheduled jobs](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md)

- **Jobs API**

  ______________________________________________________________________

  Submit runs programmatically; each job creates or continues a session.

  [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md)

- **Notifications**

  ______________________________________________________________________

  Know the moment a run finishes, in the app, by email, in Rocket.Chat or on Telegram.

  [Notifications](https://docs.daivagent.com/dev/features/notifications/index.md)
