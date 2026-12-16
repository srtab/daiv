# Scheduled jobs

Scheduled jobs run DAIV agents on a recurring basis, with no CI pipeline or cron script. You give a prompt, one or more repositories and a frequency, and DAIV starts the runs when they are due.

Use a schedule for recurring work such as a weekly dependency audit, a nightly code-quality scan, closing stale branches every Monday, a periodic summary of recent changes for a changelog draft, or a check for TODO comments or outdated documentation.

## Create a schedule

You need access to the repositories you want to run against. A schedule runs with its owner's repository permissions, so DAIV must be able to confirm that you have write access to each repository; see [When a schedule can't run](#when-a-schedule-cant-run).

1. In the sidebar, select **Scheduled** (`/dashboard/schedules/`).
1. Select **Create schedule**.
1. At the top of the page, where it reads **Name this schedule**, enter a name, for example `Weekly dep audit`.
1. In the **Workspace** card, select **Add repository** and choose one to 20 repositories. Narrow the list with **Language** (a repository counts when that language is at least 10% of its code) or **Topic**, then pick repositories one by one or use **Select all** to add the matches up to 20; select a picked repository again to remove it. Each entry has its own branch; leave it on the default to start from the repository's default branch.
1. In the prompt box under it, describe what the agent does in each run.
1. In the **Schedule** card, choose how it **Repeats**, then fill the field it shows (see [Frequency options](#frequency-options)). **Next runs** previews the next three times it will run.
1. Optionally set the other fields in [Schedule fields](#schedule-fields).
1. In the bar at the bottom of the form, select **Create schedule**.

The schedule is active as soon as you save it. To pause it, see [Manage schedules](#manage-schedules).

### Schedule fields

| Field                  | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Name**               | A short label for the schedule, edited in place at the top of its page.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| Prompt box             | What the agent does. It has the same form as a [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) prompt. Press Ctrl+Enter, or ⌘+Enter on a Mac, to save.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Repositories           | In the **Workspace** card: one to 20 repositories, each with its own branch. A merge or pull request a run opens targets that branch, and DAIV assigns it to the schedule's owner when their DAIV account is OAuth-linked to the git platform. Each run fans out into one agent run per repository.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| Model                  | The model and thinking level the runs use, shown at the right of the prompt box. The picker starts on the instance's default model, and the schedule stores the model it shows. A run tries that model first, then the repository's `models.agent` model as a fallback. A schedule created over MCP without `agent_model` has no stored model and uses the repository's model, else the system default; see [`schedule_job` parameters](https://docs.daivagent.com/dev/features/mcp-endpoint/#schedule_job-parameters). A schedule a [service account](https://docs.daivagent.com/dev/getting-started/accounts/#set-a-service-accounts-default-model-and-thinking-level) owns runs on the account's default model and thinking level at its scheduled times where it stores none; **Run now** doesn't use them. |
| MCP servers            | The [MCP servers](https://docs.daivagent.com/dev/customization/mcp-tools/index.md) the runs load, behind **+** in the prompt box. The selection starts on the **Active** servers, and a dot on **+** shows that it differs from them.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **Environment**        | In the **Workspace** card: the named [sandbox](https://docs.daivagent.com/dev/features/sandbox/index.md) environment the runs use. It defaults to **Auto**, which resolves an environment for each repository.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **Repeats**            | How often the schedule runs; see [Frequency options](#frequency-options).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| **At**                 | The time of day for **Daily**, **Weekdays** and **Weekly** schedules.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **On**                 | The days a **Weekly** schedule runs, from Monday to Sunday. At least one day stays on, and a new schedule starts on Monday.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| **Cron expression**    | The five-field cron expression for a **Custom** schedule.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| **Date & time**        | The moment a **Once** schedule fires.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **What a run is for**  | The schedule's intent: **Watch & find**, **Do & change** or **Report**. The default is **Watch & find**.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| **Mute notifications** | Silences all notifications for this schedule's runs, in-app and external. Off by default. The [Schedule can't run](#when-a-schedule-cant-run) notice still goes out.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| **Subscribers**        | Other DAIV users who get the finish notifications; see [Subscribers](#subscribers).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |

Schedule times are read in the instance's fixed time zone, and a schedule has no time zone of its own; see [Time zone](#time-zone).

## Frequency options

| Frequency    | Cron equivalent        | Notes                                                                                                                                                                                        |
| ------------ | ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Hourly**   | `0 * * * *`            | Runs at the top of every hour.                                                                                                                                                               |
| **Daily**    | `{mm} {HH} * * *`      | Runs once a day at the time you set.                                                                                                                                                         |
| **Weekdays** | `{mm} {HH} * * 1-5`    | Runs Monday through Friday at the time you set.                                                                                                                                              |
| **Weekly**   | `{mm} {HH} * * {days}` | Runs on the days you pick under **On**, at the time you set. Monday and Thursday at 09:00 is `0 9 * * 1,4`.                                                                                  |
| **Custom**   | Your expression        | Any valid five-field cron expression: minute, hour, day of month, month, day of week. For example `0 */6 * * *` runs every 6 hours, and `0 9 1-7 * 1` runs on the first Monday of the month. |
| **Once**     | None                   | Runs a single time at the **Date & time** you set.                                                                                                                                           |

A **Once** schedule runs one time, then retires: DAIV disables it, gives it no next run, and its row reads **Ran** and the date it ran. You cannot re-enable a one-off schedule that has run; use **Duplicate** to run it again (see [Manage schedules](#manage-schedules)).

## How scheduled runs start

Every minute, DAIV checks for enabled schedules that are due. For each one it:

1. Starts one agent run per target repository, through the same task backend as the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md), and records the batch ID.
1. Records the run time and adds one to the run count.
1. Works out the next run time from the schedule's frequency. A **Once** schedule retires instead.

If a schedule fails to start, DAIV still moves its next run time forward, so it does not fire again every minute. If even that recovery fails, DAIV disables the schedule. Either way, DAIV records the failure on the schedule and sends the **Schedule can't run** notification; see [When a schedule can't run](#when-a-schedule-cant-run).

A schedule never starts twice when a check overruns the minute, and one schedule's failure does not stop the others. DAIV skips a schedule whose owner is inactive, a [deactivated service account](https://docs.daivagent.com/dev/getting-started/accounts/#deactivate-a-service-account) included, and starts it once the owner is active again. After downtime, the times a schedule missed collapse into a single run, and DAIV then moves to the next time after now.

A scheduled run cannot ask you a question, because nobody is there to answer. The agent does not get the ask-the-user tool. When the prompt can be read more than one way, the agent goes with the most reasonable reading and says in its reply what it assumed. When the prompt lacks a fact the agent cannot find, such as a name or an ID, it reports what is missing instead of guessing.

## Time zone

DAIV reads schedule times in the `Europe/Lisbon` time zone, and a schedule has no time zone of its own. A daily schedule set to 09:00 fires at 09:00 `Europe/Lisbon` all year, across daylight saving changes. The zone is fixed in the settings; see [Time zone](https://docs.daivagent.com/dev/reference/env-variables/#time-zone).

## Manage schedules

The **Scheduled Jobs** page lists your schedules, one row each. Above the rows, a line counts them and says how many are running, active, can't run and paused; a running schedule also counts as active.

Each row shows, from left to right:

- An icon for the schedule's intent: a magnifying glass for **Watch & find**, brackets for **Do & change** and a document for **Report**.
- Its name, its frequency and its repository, or its first repository and how many more. A schedule that can't run adds the reason; see [When a schedule can't run](#when-a-schedule-cant-run).
- The avatars of its owner and up to three subscribers, then how many more subscribe.
- Its last 14 runs; see [Run history](#run-history).
- When it runs next, or its state.
- **Run now**, **Pause** or **Resume**, and a menu (**⋯**).

| The row reads                             | When                                                                                                                                                                                                           |
| ----------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A countdown, such as `in 2 h 14 m`        | The schedule is active. The countdown refreshes every minute, and holding the pointer over it shows the date and time of the next run. It reads `due now` once that time has come and the run has not started. |
| **Running**                               | A run the schedule started is queued or running. **Run now** is unavailable until it ends.                                                                                                                     |
| **Can't run**                             | The schedule failed to start its last run; see [When a schedule can't run](#when-a-schedule-cant-run).                                                                                                         |
| **Paused**                                | The schedule is paused.                                                                                                                                                                                        |
| **Ran** and a date, such as **Ran Dec 3** | A **Once** schedule that has run.                                                                                                                                                                              |

Schedules that can't run come first, then running ones, then active ones by next run, soonest first, then paused ones, and last the one-off schedules that have run.

From a row you can:

- Select the row to open the schedule's page; see [The schedule page](#the-schedule-page).
- Select **Run now** to start a batch immediately instead of waiting for the next scheduled time. You land on the resulting session, or on the [Sessions](https://docs.daivagent.com/dev/features/sessions/index.md) list filtered to the batch when it spans several repositories.
- Select **Pause** or **Resume**. The list reorders and its counts update.
- In the menu, select **Edit** (**Open** for a one-off schedule that has run), **Duplicate**, **View runs** or **Delete**. **Duplicate** creates a schedule pre-filled from this one, and is the only way to run a one-off schedule again. **View runs** opens the **Sessions** list filtered to the schedule's sessions. **Delete** is described in [Delete a schedule](#delete-a-schedule).

A one-off schedule that has run offers no **Run now** or **Pause**, and its page is read-only.

Non-admin users see only their own schedules. Admins see everyone's, and the first avatar on each row shows whose it is.

### The schedule page

Selecting a schedule opens its page. The top of the page holds its name, which you can edit in place, its state, and its actions: **Run now**, **Pause** or **Resume**, and a menu (**⋯**) with **Duplicate**, **View runs** and **Delete**. A one-off schedule that has run offers only **Duplicate**. **Pause** and **Resume** keep any edits you have not saved yet.

**Run now** runs the schedule as it was last saved, so it is unavailable while the page has unsaved changes. Save them first. If the run cannot start, you come back to the page with the reason.

On the left, the form holds what the schedule does: the **Workspace** card, the prompt box, the **Schedule** card and the **Outcome & notifications** card; see [Schedule fields](#schedule-fields). The **Schedule** card sums up the frequency and the time with its time zone, such as `Every Mon, Thu` and `09:00 WET`. A bar at the bottom of the form shows **Unsaved changes** while you have edits; select **Save changes** to keep them or **Discard** to drop them.

On the right, the page shows how the schedule is doing:

- **Next runs**: the next three times it runs, and a countdown to the first. It updates as you edit the **Schedule** card, before you save, and shows what is wrong when the settings are invalid. A paused schedule shows the times dimmed: it won't run until you resume it.
- **Recent runs**: its last 14 runs as bars, as on the list, then the newest five, each opening its session or batch, and **View all runs**, which opens the **Sessions** list filtered to the schedule.
- **About**: who created it and when, how many times it has run, counting **Run now**, and the template it came from, if any.

On a narrow screen the page is one column: **Next runs**, the form, then **Recent runs** and **About**.

### Run history

Each row shows the schedule's last 14 runs as bars, oldest on the left. A bar is one batch: everything the schedule started at one time, on the clock or with **Run now**, one run per repository. Its colour is the batch's worst outcome: all clear, found issues or needs input, needs attention, or failed. A bar pulses while the batch is running. It is an outline, **Stopped** in the legend, when someone stopped a run and nothing in the batch was worse, and it reads **Done** when its runs finished before DAIV classified them. The legend under the list names each colour.

Hold the pointer over a bar to see when the batch started and its outcome. For one repository, the card adds the repository and DAIV's one-line summary of the run; for several, how many repositories reached each outcome. Select a bar to open its session, or the **Sessions** list filtered to the batch when it covered several repositories.

The bars show only sessions you can open, so a batch an admin started on your schedule may not appear. The bars are not in the Tab order. With a keyboard, open the menu and select **View runs**; a screen reader announces the strip's outcomes as one summary, such as "Last 14 runs: 11 all clear, 2 found issues, 1 failed".

### Delete a schedule

Warning

Deleting a schedule removes it permanently and cannot be undone. A run that is already running completes, but DAIV starts no new runs. The sessions the schedule produced remain, but its subscribers lose access to them.

1. In the schedule's menu (**⋯**), on its row or at the top of its page, select **Delete**.
1. On the confirmation page, select **Delete schedule**.

## When a schedule can't run

A scheduled run can fail to start. Most often, DAIV could not confirm that the schedule's owner has write access to one of its repositories, because schedules run with their owner's repository permissions. It can also be an unexpected error, including every repository in the batch failing to start. When that happens:

- The schedule's row reads **Can't run** and shows the reason, and the schedule's page explains how to fix it. A paused schedule reads **Paused** but keeps the reason.
- The owner gets one **Schedule can't run** [notification](https://docs.daivagent.com/dev/features/notifications/index.md) per failing streak, even when the schedule is muted. Subscribers get none, since they cannot fix the owner's access. When a service account owns the schedule, every active admin gets the notification instead, marked **As admin**, and a **Can't run** item in their [Needs you](https://docs.daivagent.com/dev/features/sessions/#home) while the account is active.
- A recurring schedule keeps trying at each scheduled time. A one-off schedule retires; give it a new date and time, save it, then select **Resume** to try again.

A [service account](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts) reaches only the repositories on its list that DAIV can reach, so on a schedule it owns, the access cause is a repository missing from that list or one DAIV can't reach. The row then reads, for example, `RT can't reach group/project`, and the schedule's page links the service account's page, where an admin adds the repository; otherwise remove the repository from the schedule.

On a schedule a service account owns that stores no model, the cause can also be the account's default model, which DAIV can't use now, for example because its provider is switched off. The row then reads, for example, `RT's default model, openrouter:z-ai/glm-4.6, is no longer available`, and the schedule's page links the service account's page, where an admin picks another model; otherwise set a model on the schedule. The failure stays on the schedule: the service account itself does not show [Can't run](https://docs.daivagent.com/dev/getting-started/accounts/#a-service-account-that-cant-run) for it.

The failing state clears at the next scheduled run that starts, or when you change the schedule's repositories. **Run now** does not clear it.

## Subscribers

A schedule's owner can add other DAIV users as subscribers, who get the schedule's finish notifications. A subscriber:

- Receives the same notifications as the owner on notify-worthy outcomes, unless the schedule is muted. Muting silences the owner and every subscriber alike, and there is no per-subscriber setting. The outcomes are found issues, needs attention, needs input and failed.
- Gets read-only access to the sessions the schedule produces: the session detail, transcript and run timeline.
- Does not see the schedule in their own list, and cannot edit, pause, run or delete it.

Only the owner or an admin can change a schedule's subscribers. A subscriber is a person: a [service account](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts) cannot subscribe to a schedule, the subscriber search leaves service accounts out, and DAIV refuses a schedule whose subscribers name one.

A schedule a service account owns takes no subscribers, because its runs reach the people [subscribed to its repositories](https://docs.daivagent.com/dev/getting-started/accounts/#subscribe-people-to-a-service-accounts-repositories) on the service account's page. In place of **Add subscriber**, its page reads, for a service account named `RT`, `RT's runs reach the subscribers on RT's page.`, which links to that page. DAIV refuses to save such a schedule with a subscriber, and saving it removes any subscribers it had.

To add a subscriber:

1. Open the schedule's page and find **Subscribers** in the **Outcome & notifications** card.
1. Select **Add subscriber** and search for a user by username, email or name.
1. Select a result to add the user.
1. Select **Save changes**.

To remove a subscriber, select the × on their chip in **Subscribers**, then select **Save changes**. A subscriber cannot unsubscribe themselves; ask the owner or an admin.

## Scheduled jobs and the jobs API

Scheduled jobs and the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) start the same kind of agent run. They differ in what starts it:

|                    | Jobs API                       | Scheduled jobs           |
| ------------------ | ------------------------------ | ------------------------ |
| **Trigger**        | An HTTP request                | The schedule, on its own |
| **Authentication** | API key                        | Dashboard sign-in        |
| **Management**     | Programmatic                   | Web UI                   |
| **Use**            | A one-off or script-driven run | A recurring run          |

To create schedules from a script, call the [`schedule_job` tool of the MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/#schedule_job-parameters), or trigger runs from an external scheduler, such as a GitLab CI scheduled pipeline or system cron, through the jobs API.

## Schedule templates

A schedule template is a reusable starting point for a schedule. It carries the same settings as a schedule (prompt, default repositories, frequency, time or cron expression, agent model and thinking level, intent and mute setting), plus an optional description that helps people choose. A template has no sandbox environment and no **Date & time**. When you start a schedule from a template, DAIV copies the template's values into the schedule form, and you can change any of them before you save. Editing or deleting a template never changes the schedules made from it.

### Start a schedule from a template

You need at least one template; an admin creates them. Then:

1. Open the template gallery from the **Schedules** page, with **From template** or, on an empty list, **Start from template**. On the create page, use **Browse templates** at the top.
1. Search for a template. Each card shows its name, frequency, default repositories and description, and you can expand it for the full detail.
1. Select **Use** on the template you want. If the create page has unsaved changes, DAIV asks `Discard your current changes and apply this template?` so you do not lose work.
1. Adjust the pre-filled fields, then select **Create schedule**.

### Create a schedule template

Creating templates needs the admin role.

1. In the sidebar, select **Settings** → **Schedule templates**.
1. Select **New template**.
1. Fill in the **Name** and an optional **Description**, then the same settings as a schedule. Repositories are optional: leave them empty to let people choose when they create the schedule.
1. Select **Create template**.

### Delete a schedule template

Warning

Deleting a template removes it from the gallery and cannot be undone. Schedules made from it are unchanged.

Open the template and select **Delete template**, then confirm with **Delete template**.
