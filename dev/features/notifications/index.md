# Notifications

DAIV tells you when your work needs attention. When a run finishes with something to look at, such as an issue found, a situation that needs review or an outright failure, DAIV writes an in-app notification and delivers it to external channels: email, Rocket.Chat and Telegram. Clean runs stay silent and appear only in their session, under **Sessions**.

Notifications are per user. Each recipient gets their own copy, delivered through that user's own channels.

## What produces a notification

DAIV classifies every finished run and notifies only when the outcome warrants it. The classifications that notify are **found-issues**, **needs-attention**, **needs-input** and **failed**. A run classified **all-clear** is silent: it appears in its session, under **Sessions**, and produces no notification. The exception is a run that a CI failure woke: it always notifies its owner, all-clear included (see [pipeline watch](https://docs.daivagent.com/dev/features/pipeline-watch/#notifications)).

A job that never ran because its [merge request was merged or closed](https://docs.daivagent.com/dev/features/jobs-api/#run-a-job-on-a-merge-request) first is **all-clear**, not failed: DAIV says why on the merge request.

A run that posted its result where the people who act on it work, such as a comment on a ticket, issue or merge request, or a message to them, is **all-clear** rather than **needs-attention**, even when it left them a draft or a decision there: they already have it. A run that posted findings is still **found-issues**, and still notifies.

A run is **needs-input** when the agent stopped to ask you a question instead of guessing. The notification's subject says the run is waiting for your answer, and its body lists the questions; open the session to answer them. A run that an issue or merge or pull request webhook started is the exception: DAIV posts its question as a comment on the issue or request, which mentions whoever triggered the run, so DAIV sends no separate notification for it. The same goes for a [job on a merge request](https://docs.daivagent.com/dev/features/jobs-api/#run-a-job-on-a-merge-request): DAIV posts its question on the merge request, mentioning the git platform account of whoever sent the job. When the sender has no linked git platform account to mention, the question mentions no one, and DAIV notifies them.

Runs that webhooks start, such as [issue addressing](https://docs.daivagent.com/dev/features/issue-addressing/index.md) and the [pull request assistant](https://docs.daivagent.com/dev/features/pull-request-assistant/index.md), report back in the issue or request thread. Like runs you start from the dashboard, the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) or the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md), they also notify their initiator when the outcome notifies. To silence a run you start through the API or MCP, pass the `muted` flag.

These events cover runs, schedules, service accounts and plugins:

| Event                                                             | When it fires                                                                                                                                                                                                                                                                                                                                                                 | Recipients                                                                                                                                                                                                                                          |
| ----------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Job finished** (`job.finished`)                                 | A single agent run finishes with an outcome that notifies.                                                                                                                                                                                                                                                                                                                    | The user who started the run. For a [service account](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts)'s run, the people who hear it: the eligible subscribers of its repository, or every active admin when it has none. |
| **Job batch finished** (`job_batch.finished`)                     | Every run in a multi-run batch has finished. DAIV sends one rollup, not one message per run.                                                                                                                                                                                                                                                                                  | The batch owner and, for a [scheduled](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md) batch, its subscribers. For a service account's batch, everyone who hears one of its runs that notifies.                                    |
| **Schedule finished** (`schedule.finished`)                       | A run of a [scheduled job](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md) finishes with an outcome that notifies.                                                                                                                                                                                                                                           | The schedule's owner and subscribers. For a schedule a service account owns, the people who hear the run, as for **Job finished**.                                                                                                                  |
| **Schedule can't run** (`schedule_dispatch.failed`)               | A [scheduled job](https://docs.daivagent.com/dev/features/scheduled-jobs/#when-a-schedule-cant-run) fails to start a run. DAIV sends it once per failing streak, even when the schedule is muted.                                                                                                                                                                             | The schedule's owner, or every active admin for a schedule a service account owns.                                                                                                                                                                  |
| **Service account can't run** (`service_account_model.refused`)   | DAIV refuses a [service account](https://docs.daivagent.com/dev/getting-started/accounts/#a-service-account-that-cant-run)'s job because its default model can't be used. DAIV sends it once until the service account can run again.                                                                                                                                         | Every active admin.                                                                                                                                                                                                                                 |
| **Service account key expiring** (`service_account_key.expiring`) | An active [service account](https://docs.daivagent.com/dev/getting-started/accounts/#when-a-service-accounts-key-is-about-to-expire)'s API key enters its last 14 days. DAIV sends it once per key.                                                                                                                                                                           | Every active admin.                                                                                                                                                                                                                                 |
| **Service account key expired** (`service_account_key.expired`)   | An active service account's API key expires. DAIV sends it once per key, also for a key that had already expired when DAIV first found it.                                                                                                                                                                                                                                    | Every active admin.                                                                                                                                                                                                                                 |
| **Plugin hooks changed** (`plugin_hooks.changed`)                 | An update that DAIV installed by itself adds or changes [hooks of a plugin](https://docs.daivagent.com/dev/customization/plugins/#use-a-plugins-hooks), or changes any file of a plugin with hooks, or a new DAIV release supports hooks that earlier releases skipped. The notification lists each hook's event and command. DAIV sends none for an update someone approved. | The plugin's owner, or every active admin for a global plugin.                                                                                                                                                                                      |
| **Message blocked** (`plugin_message.blocked`)                    | A [hook of a plugin blocked a message](https://docs.daivagent.com/dev/customization/plugins/#when-a-hook-blocks-a-message) in a run that is not a chat. The notification names the plugin and the repository and links the session. It never holds the message or the reason. DAIV sends at most one a day for each plugin.                                                   | The plugin's owner, or every active admin for a global plugin.                                                                                                                                                                                      |

A batch is a group of runs that share a batch ID, for example a scheduled job that fans out across several repositories. For a multi-run batch, DAIV suppresses the per-run notifications and sends one **Job batch finished** rollup once the last run has finished. The rollup says how many runs notified and how many were all-clear. A run waiting for an answer counts as notifying, and the rollup lists it right after the failures.

A service account's batch sends each recipient a rollup of their own: its counts, repositories, duration, tokens and cost cover only the runs that recipient hears. Someone who hears only all-clear runs of the batch gets no rollup.

Other notifications, such as the one DAIV sends when [pipeline watch](https://docs.daivagent.com/dev/features/pipeline-watch/#notifications) runs out of attempts, are described with their features.

## Channels

DAIV reaches you through channels. In-app notifications are always on. Email, Rocket.Chat and Telegram are external channels, and your administrator decides which of the last two appear.

| Channel         | What you get                                                                                                       | What it needs                                                                                                   |
| --------------- | ------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------- |
| In-app          | **Notifications** in the sidebar opens `/dashboard/notifications/`, and a grey dot beside it marks unread updates. | Nothing.                                                                                                        |
| Email           | A message to your account email address.                                                                           | Nothing. DAIV keeps a verified email channel in sync with your account address, so there is nothing to connect. |
| **Rocket Chat** | A direct message from the DAIV bot.                                                                                | An administrator has enabled Rocket.Chat, and you have connected your `@username`.                              |
| **Telegram**    | A direct message from the DAIV bot.                                                                                | An administrator has enabled Telegram, and you have connected your chat.                                        |

A message about a run includes the run's summary. For a run waiting for an answer, that is the list of questions.

The subject of a **Job finished** or **Schedule finished** notification about a service account's run names the service account, such as `RT needs input on group/project`. A notification about a service account's runs ends with why you got it, which Rocket.Chat and Telegram show as a **Why** row:

- A subscriber reads `You get RT's runs on group/project because an admin subscribed you.` When they can read the repository but not write it, it adds `You can read this session; answering needs write access.`
- An admin who got it because no subscriber can read the repository reads `No subscriber of group/project can read it, so every admin got this. Add a subscriber on RT's page.`

A batch rollup can carry both lines, one for the repositories you are subscribed to and one for those that reached every admin.

An email, Rocket.Chat or Telegram message about one session also links the merge requests its runs worked on, in any of its repositories and submodules, merged and closed ones included. It lists only those on repositories you can read, newest first: up to 5, then how many more. **Job finished**, **Schedule finished**, [**CI still failing**](https://docs.daivagent.com/dev/features/pipeline-watch/#notifications) and the message that DAIV [paused the session](https://docs.daivagent.com/dev/features/sessions/#the-session-inbox) list them after the message's other details. A **Job batch finished** rollup lists none, and a session without a merge request you can read gets no list. Telegram messages show no link preview.

### The in-app list

DAIV writes an in-app entry for each run whose outcome notifies, and none for an all-clear run.

`/dashboard/notifications/` has two tabs. **Notification channels** opens [the channels page](#connect-a-channel).

- **Needs you**, the default, lists what is waiting on you now: the same list as [Home's Needs you](https://docs.daivagent.com/dev/features/sessions/#home), without its limit of 8. An item leaves on its own once the session or schedule behind it moves on, wherever you act: answering on the merge request, a follow-up job from your editor and a retry all clear it.
- **Updates** is your notification history, newest first, with unread notifications highlighted. **Unread** shows only those. **Mark all as read** clears them, and **Mark unread** on a read notification brings it back.

Opening a notification marks it read, and so does opening the page it is about:

- A session marks your notifications about its runs, its CI watch and its pauses read.
- The sessions list of a batch marks its **Job batch finished** rollup read.
- A schedule's page marks its **Schedule can't run** notices read.

Only your own notifications are marked read, never those of a teammate who opens the same page.

The sidebar's [Needs you group](https://docs.daivagent.com/dev/features/sessions/#the-app-sidebar) shows the first 3 items of **Needs you** and how many there are. A grey dot beside **Notifications** means you have unread updates. The group, the dot and the session lists in the sidebar update live over a server-sent events stream (`GET /api/nav/events`), so a new notification or a run starting or finishing appears without a reload. The stream needs Redis. Without it, they show their values from when the page loaded.

## Connect a channel

Email and in-app need no setup. Rocket.Chat and Telegram need an administrator to enable them first, and you then connect your own account on the channels page.

You need:

- For Rocket.Chat, an administrator who has enabled it in **Settings** → **Configuration** → **Rocket Chat**, with the instance URL, the Rocket.Chat account's ID and auth token. See [Site configuration](https://docs.daivagent.com/dev/reference/site-configuration/#setting-groups).
- For Telegram, an administrator who has enabled it in **Settings** → **Configuration** → **Telegram**, as described in [Set up Telegram](https://docs.daivagent.com/dev/reference/site-configuration/#set-up-telegram). Telegram delivery to chats that are already linked needs only outbound internet access, but connecting a new chat needs DAIV reachable from the internet over HTTPS. On an instance without public ingress, you cannot link new chats.
- Until the channel is enabled, its row does not appear on your channels page. Admins see its name there, marked **Off for everyone**, with a button that opens its settings, such as **Open Rocket Chat settings**.

To open the channels page, select **Settings** → **Notification channels** in the sidebar (`/accounts/channels/`).

### Connect Rocket.Chat

1. On the **Notification channels** page, find the **Rocket Chat** row.
1. Enter your Rocket.Chat `@username`. DAIV strips a leading `@`.
1. Select **Connect**.

DAIV checks the username against the Rocket.Chat instance. On success, the row shows a **Verified** badge and your handle. If the user is unknown or the instance is unreachable, DAIV shows an error and saves nothing: it stores no unverified binding.

To stop Rocket.Chat delivery, select **Disconnect** in the same row.

### Connect Telegram

A Telegram bot cannot start a conversation with you, so connecting is a handshake: you message the bot first, through a single-use link that DAIV gives you.

Warning

The link links whichever Telegram chat opens it first to your DAIV account. Do not forward it or share it.

1. On the **Notification channels** page, find the **Telegram** row.
1. Select **Connect**. DAIV hands you off to Telegram.
1. In Telegram, open the chat with the DAIV bot. Telegram sends `/start` for you.
1. Read the bot's reply, which confirms the connection, and check that the row on your channels page shows **Verified** and your Telegram handle.

You have nothing else to confirm, because messaging the bot is the verification.

The link works for 10 minutes and stops working as soon as any chat is linked to your account. If it expires, the bot tells you, and you start again from the channels page. If the row shows `Not ready — ask an administrator to finish the Telegram setup.` instead of **Connect**, ask your administrator to finish the setup. Admins see **Finish the Telegram setup** there, also when their own chat is already linked, and it opens **Settings** → **Configuration** → **Telegram**.

A few rules apply to the link:

- DAIV keeps at most one Telegram chat per account and one account per chat. Connecting from a different Telegram account replaces the previous link, and `/start` from a chat that is linked elsewhere moves it to you.
- The bot links only one-to-one chats. If you add it to a group and send `/start` there, it replies `Message me directly — DAIV notifications are per-account and cannot go to a group.` and links nothing.

To stop Telegram delivery, do any one of these: select **Disconnect** on your channels page, send `/stop` to the bot, or block the bot in Telegram. Each unlinks the chat, and the row goes back to **Not configured**; select **Connect** to link again.

If DAIV could not be told that you blocked the bot, for example because its webhook was unreachable or Telegram refused the chat for another reason, the link stays on the row marked **Unverified** and delivers nothing. Select **Connect** to redo the handshake. If that does not clear it, select **Disconnect**, then **Connect**.

## Muting

Notifications fire on outcomes that notify, and you have no per-outcome setting. The only control is muting:

- **Scheduled runs.** A schedule's **Mute notifications** setting, off by default, silences every notification for that schedule's runs: no in-app entry and no external delivery. It does not silence **Schedule can't run**, which reports that the schedule did not run at all. Muting applies to the owner and every subscriber alike.
- **Other runs.** Runs you start from the dashboard, the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) or the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md) notify you on an outcome that notifies. Pass the `muted` flag in the API or MCP call to silence a run.

A muted run produces no in-app entry at all: muting is full silence. DAIV has no setting for turning email off while keeping in-app notifications.

## How delivery works

When a run finishes with an outcome that notifies, DAIV records the notification, then one delivery for each external channel, and sends each delivery from a background worker:

- A channel with no usable connection, such as Rocket.Chat or Telegram before you connect, or a channel DAIV does not know, is recorded as **skipped** rather than attempted.
- DAIV retries a transient failure, up to three attempts in all, waiting 1 minute before the second and 5 minutes before the third. A permanent failure, such as a refused recipient or a disabled channel, is marked **failed** and not retried. When the provider names its own wait, as Telegram's flood control does, DAIV delays the next attempt to at least that long, up to one hour.
- Blocking the DAIV bot in Telegram normally unlinks your chat at once. When that message does not reach DAIV, DAIV notices the refusal on the next delivery instead. It keeps the link and marks it **Unverified**, because that condition never recovers by itself and retrying would only use up attempts. Later notifications are **skipped**, until you redo the handshake.
- The in-app entry does not depend on external delivery. DAIV writes it even when every external channel is skipped or fails.

## Related pages

- [Scheduled jobs](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md): recurring runs with a mute setting and a subscriber list.
- [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md): submit runs programmatically, with a `muted` flag.
- [Sessions](https://docs.daivagent.com/dev/features/sessions/index.md): every notification links to its session or batch in the sessions list.
- [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md): submit jobs from MCP clients, with a `muted` flag.
