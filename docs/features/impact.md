---
description: "See whether your developers merge more since DAIV started, how DAIV counts it, and which accounts it leaves out as automated tools."
---

# Impact

**Insights → Impact** (`/dashboard/insights/impact/`) shows administrators whether delivery changed since DAIV started: how many merge requests (GitLab) or pull requests (GitHub) each active developer merges a week, now and in the year before DAIV. It names no person.

DAIV works the figures out from a history it keeps of every merge request in the repositories it worked in, from 52 weeks before the week it opened its first one. Below, a merge request is also a GitHub pull request.

---

## Change in delivery

The two figures compare the 12 most recent full weeks with the year before DAIV:

| On the page | What it is |
|-------------|------------|
| The large figure | Merge requests merged per active developer per week, in the last 12 full weeks |
| The figure before it | The same for the 52 weeks before the week DAIV opened its first merge request, or for as many as the history holds, from 12 |
| The two lines below them | How many merge requests were merged in each period, and how many developers were active in an average week |
| The chart | The same figure from the first of those weeks to the last, one bar for every 4 weeks, or for every 12 when there would be more than 40 bars. A line marks DAIV's start, and dashed lines mark the average of each period |
| **With DAIV's code** and **Without DAIV's code** | The figure in two parts. A merge request is with DAIV's code when DAIV wrote at least one of its commits |

The comparison shows what changed since DAIV, not what changed because of it. New people, new projects and other AI tools change the figure too. With fewer than 5 developers active a week, the page warns that one person's week can move it.

### How delivery is counted

- **Merges**: every merge request merged into the repository's default branch, or into a branch that was its default earlier. `main` and `master` count as one name.
- **Active developers**: the people with at least one merge that week. A person who linked their account to DAIV counts once, whichever account they used.
- **DAIV's merge requests**: each counts for the person who asked for it, whose run first published it. When no person is known, as for a [service account's](../getting-started/accounts.md#service-accounts) run, it counts for the assignee. Without an assignee, the merge counts and adds no developer.
- **Weeks**: Monday to Sunday, in the instance's [time zone](../reference/env-variables.md#core). A week that ended counts once DAIV has fetched every repository again, or after a day.

### What the figures leave out

The last lines of the block say what is left out, with the numbers:

- Merge requests of [automated accounts](#accounts-that-count), except the bot user's.
- Repositories DAIV never worked in.
- Repositories whose history is still being fetched, and those DAIV can no longer reach.

When DAIV can't read a merge request's commits, the merge counts as without DAIV's code, and the page says how many there are.

### When there is no comparison

| The page says | Why |
|---------------|-----|
| **DAIV hasn't opened a merge request yet** | Impact begins with DAIV's first merge request |
| **DAIV is fetching the merge history** | No repository's history is complete. The page checks again every minute |
| **The comparison needs 12 full weeks with DAIV** | DAIV started less than 12 full weeks ago. The page says from which date the comparison shows |
| **No comparison is possible** | DAIV started less than 12 full weeks ago, and the history holds fewer than 12 full weeks before its start |
| **No comparison.** | The history holds fewer than 12 full weeks before DAIV's start, or no developer was active in them. The page shows the figure for the last 12 weeks alone |
| **No delivery figure** | No developer was active in the last 12 weeks |
| **DAIV can no longer reach any repository it worked in** | They were deleted, or DAIV's access was removed |

When GitLab or GitHub hasn't answered DAIV for an hour, the page says since when, and the figures stay on the last 12 weeks DAIV holds in full.

---

## Accounts that count

In the merge history, DAIV tells the work of people from the work of tools, such as a dependency bot. Administrators correct what it got wrong on **Accounts that count** (`/dashboard/insights/impact/accounts/`), which opens from the number of automated accounts at the end of **Impact**. It lists the accounts in the merge history:

| List | What it holds |
|------|---------------|
| **Left out** | Automated accounts. Their merge requests and commits don't count as a person's |
| **Counted** | Every other account, in alphabetical order, 50 to a page |
| **Commit authors without an account** | People and tools who added commits to DAIV's merge requests, and whose name and email match no account. DAIV shows this list only when it holds someone |

Beside each account is how many of its merge requests were merged, into any branch, since the history starts. DAIV reads the history in the background, so the page fills by itself. It checks each repository again about every six hours, or later while runs keep the worker busy.

DAIV leaves an account out when one of these is true:

- The git platform marks it as a bot.
- It belongs to a GitLab project or group access token.
- Its username is a known dependency bot's, such as `renovate` or `dependabot[bot]`.

The bot user, the account DAIV works with on the git platform, isn't listed, because its merge requests count for the person who asked for them.

To correct an account, turn its switch off or on. The change applies to the whole history, before and since DAIV, so both figures on **Impact** follow it. The row then says that an administrator left the account out or counted it, with the date. Your choice replaces what DAIV detected, and it stays when DAIV reads the account again.

A switch in **Commit authors without an account** applies to that author only. While it is off, their commits don't count as added by people.

## Related pages

- [Merge metrics](merge-metrics.md) — the lines and commits DAIV counts for each merge into a default branch, and [why they can differ from Impact](merge-metrics.md#difference-from-the-impact-figures)
- [Accounts and roles](../getting-started/accounts.md) — who is an administrator
