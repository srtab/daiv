# Repository memory

Repository memory is what DAIV remembers about a repository from its past runs: how the project builds and tests, facts about the code, mistakes to avoid and what reviewers ask for. Later runs on the same repository start with that knowledge, so you do not repeat it in each prompt. Memory is per repository, and DAIV never shows what it learned on one repository to a run on another.

## How memory forms

Memory forms in three steps, none of which needs you to act.

1. **Extraction.** When a run finishes, DAIV reads the session's transcript and asks the extraction model for candidate observations. It stores each one as pending, under one of five categories:

   | Category                | What it captures                                |
   | ----------------------- | ----------------------------------------------- |
   | **Build & test**        | How the project builds, tests and lints         |
   | **Codebase fact**       | Durable facts about the code and its layout     |
   | **Pitfall**             | Mistakes and traps a run should avoid repeating |
   | **Reviewer preference** | What the repository's reviewers ask for         |
   | **Workflow**            | Conventions for working on the repository       |

1. **Consolidation**, which DAIV also calls *dreaming*. An hourly sweep finds the repositories that are due, and the consolidation model folds their pending observations into the repository's entries. [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#memory) lists the settings that choose the extraction and consolidation models. For each observation it adds a fact, corrects or merges existing entries, confirms a duplicate, or discards noise. DAIV rewrites only the entries an operation names.

1. **Injection.** DAIV renders the surviving entries into one document, grouped by category in a fixed order with one line per entry. No model is involved in rendering, so the same entries always give the same document. A new session on the repository gets the document appended to its system prompt, under the header `# Learned repository memory (auto-generated from past runs; may be stale — verify before relying on it)`. A later run of the same session gets the lines added and removed since, in a message. A [multi-repository session](https://docs.daivagent.com/dev/features/jobs-api/#multi-repository-sessions) gets the main repository's memory only.

### What a run contributes

DAIV extracts observations from every finished run, failed ones included. It extracts nothing from:

- A run started from the dashboard chat. A later run in the same session reads the whole session, chat turns included.
- A run in a [multi-repository session](https://docs.daivagent.com/dev/features/jobs-api/#multi-repository-sessions), whose transcript holds the other repositories' code.
- A run whose session's working state expired before DAIV read it. [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#redis) gives how long that state lives.
- A run that failed or was cancelled before it started.
- A run in a session where the agent has not replied yet.

DAIV leaves the content of skills and plugins out of what the extraction model reads: the calls that run a skill, the tool results where it recognizes a skill's text or the path of a plugin's files, and the replies to slash commands such as `/help`, which list skills. It recognizes a skill's text by its lines of 40 characters or more, so shorter lines and text that a command changed can still reach the model, and so can what the agent itself writes about a skill.

### When a repository is consolidated

A repository is due when either of these holds:

- It has at least a set number of pending observations.
- Its oldest pending observation is older than a set number of days, so a quiet repository still forms memory.

In both cases DAIV consolidates only if the last attempt was longer ago than the minimum interval. A failed attempt counts, so a repository whose rounds keep failing is retried at the same pace as a healthy one. DAIV applies at most 50 operations from a round. Observations named only by the rest stay pending for the next round.

Admins [set the thresholds and the interval](#change-the-memory-settings). [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#memory) gives their defaults.

## Read a repository's memory

**Memory**, in the sidebar's **Settings** menu under **Agent setup**, lists the repositories you can read that have memory activity. Each row shows how many observations the repository has in total, when it was last consolidated, how many observations are pending, and whether it has a document (**Document** or **No document**). The line above the rows counts the repositories listed, with and without a document. Search by repository name, or filter by **All**, **Document**, **No document** or **Pending**. For admins this list is the page's **Repositories** view, under the [site-wide switch](#turn-memory-on-or-off) and beside a **Settings** view that [changes the memory settings](#change-the-memory-settings).

Select a repository to open its page:

- The header shows when the repository was last consolidated and the document's size in lines and bytes. Before the first consolidation it reads **Never consolidated**.
- **Consolidated document** shows the text DAIV adds to later runs.
- **Observations** lists every observation with its status (**Pending**, **Consolidated** or **Discarded**) and its category. Filter by either, and select **View source run** to open the run it came from.

### Who can read a repository's memory

You can read a repository's memory when you have read access to the repository on your Git platform, and admins can read every repository's. A repository you cannot read does not appear in the list, and its page returns a 404. A pending observation can quote the repository's code, which is why read access is the rule. [Accounts and roles](https://docs.daivagent.com/dev/getting-started/accounts/#repository-access) explains how DAIV learns your access.

## Consolidate a repository now

An admin can run a round without waiting for the hourly sweep. The round ignores the thresholds and the minimum interval. You need memory on site-wide, because the **Consolidate now** button is absent while it is off.

1. In the sidebar, select **Settings** → **Memory**.
1. Select the repository.
1. Select **Consolidate now**.

DAIV queues the round and shows `Consolidation queued for <repository> (<n> pending observation(s)).`. It queues nothing in two cases and says why:

- There are no pending observations: `Nothing to consolidate for <repository> — no pending observations.`
- The repository has a stored document but no entries: `` <repository> has a memory document but no entries, so consolidating would discard it. An administrator must run `backfill_memory_entries --repo-id <repository>` on the server first. ``

If the repository's `.daiv.yml` sets `memory.enabled` to `false`, the button still shows and DAIV still reports the round as queued, but the round skips the repository.

From a shell, [`consolidate_memory`](https://docs.daivagent.com/dev/reference/management-commands/#consolidate_memory) consolidates one repository in the foreground, and refuses to run while fewer than 10 observations are pending unless you pass `--force`. [`backfill_memory_entries`](https://docs.daivagent.com/dev/reference/management-commands/#backfill_memory_entries) rebuilds a repository's entries after an upgrade or a repair.

## Change the memory settings

Admins change how DAIV remembers repositories, for the whole site, in the **Memory** page's **Settings** view. It holds the extraction and consolidation models, the consolidation thresholds and interval, and the document's size limits. The [switch that turns memory on or off](#turn-memory-on-or-off) is in the **Repositories** view. [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#memory) describes each setting, with its default and the `DAIV_MEMORY_*` variable that sets the same value. A setting whose variable is set is locked in the view.

1. In the sidebar, select **Settings** → **Memory**.
1. At the top of the page, select **Settings**.
1. Change the fields. While memory is off, what you save takes effect once an admin turns it on.
1. Select **Save changes**. DAIV shows "Settings saved."

## Turn memory on or off

Memory has two switches, and a repository's memory works only while both are on:

- The site-wide switch, at the top of the **Memory** page for admins. `DAIV_MEMORY_ENABLED` sets the same value, and the switch is locked while the variable is set.
- A repository's `memory.enabled` in `.daiv.yml`. [Repository configuration](https://docs.daivagent.com/dev/customization/repository-config/#feature-toggles) describes it. A repository can opt out, but it cannot switch memory on where the site has it off.

While memory is off, DAIV extracts and consolidates nothing, and later runs get no document. The document and observations stay, and the dashboard shows them. DAIV does not return to a run that finished while memory was off, though a later run in the same session still reads the whole session. While the site-wide switch is off, the **Memory** page and each repository's page say so.

As an admin, change the site-wide switch:

1. In the sidebar, select **Settings** → **Memory**.
1. Select the switch at the top of the page. Turning memory on takes effect at once.
1. To turn memory off, select **Turn off** in the dialog.

## Size limit

The document has a limit in lines and in bytes, 200 lines and 10240 bytes by default, so memory stays a short briefing and not an archive. An admin changes both limits in the **Memory** page's [**Settings** view](#change-the-memory-settings).

While the document fits, DAIV evicts nothing. When a round pushes it over a limit, DAIV evicts the least recently confirmed entry of the category with the most text, and repeats until the document fits. A small category is never drained to make room for a large one. DAIV never evicts the last remaining entry, even if it alone exceeds the limit. An evicted entry no longer appears in the document, and the dashboard does not show it.
