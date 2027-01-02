# Impact

**Insights → Impact** (`/dashboard/insights/impact/`) shows administrators what they need to decide whether DAIV is worth its cost. It names no person, and answers three questions about the 12 most recent full weeks:

- [Has delivery changed since DAIV?](#change-in-delivery) How many merge requests (GitLab) or pull requests (GitHub) each active developer merges a week, now and in the year before DAIV.
- [What became of DAIV's merge requests?](#outcome-of-daivs-merge-requests) How many were merged, with or without commits from people, and how many were closed.
- [What did a merged change cost?](#cost-of-a-merged-change) The model spend on code for each merged change with DAIV's code.

Under the answers, a table gives the [same figures for each repository](#figures-per-repository), so you can see where DAIV's merge requests are closed or left open.

DAIV works the figures out from a history it keeps of every merge request in the repositories it worked in, from 52 weeks before the week it opened its first one. See [what the history holds about people](#what-the-history-holds-about-people). Below, a merge request is also a GitHub pull request.

______________________________________________________________________

## Change in delivery

The two figures compare the 12 most recent full weeks with the year before DAIV:

| On the page                                      | What it is                                                                                                                                                                                                               |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| The large figure                                 | Merge requests merged per active developer per week, in the last 12 full weeks                                                                                                                                           |
| The figure before it                             | The same for the 52 weeks before the week DAIV opened its first merge request, or for as many as the history holds, from 12                                                                                              |
| The two lines below them                         | How many merge requests were merged in each period, and how many developers were active in an average week                                                                                                               |
| The chart                                        | The same figure from the first of those weeks to the last, one bar for every 4 weeks, or for every 12 when there would be more than 40 bars. A line marks DAIV's start, and dashed lines mark the average of each period |
| **With DAIV's code** and **Without DAIV's code** | The figure in two parts. A merge request is with DAIV's code when DAIV wrote at least one of its commits                                                                                                                 |

The comparison shows what changed since DAIV, not what changed because of it. New people, new projects and other AI tools change the figure too. With fewer than 5 developers active a week, the page warns that one person's week can move it.

### How delivery is counted

- **Merges**: every merge request merged into the repository's default branch, or into a branch that was its default earlier. `main` and `master` count as one name.
- **Active developers**: the people with at least one merge that week. A person who linked their account to DAIV counts once, whichever account they used.
- **DAIV's merge requests**: each counts for the person who asked for it, whose run first published it. When no person is known, as for a [service account's](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts) run, it counts for the assignee. Without an assignee, the merge counts and adds no developer.
- **Weeks**: Monday to Sunday, in the instance's [time zone](https://docs.daivagent.com/dev/reference/env-variables/#core). A week that ended counts once DAIV has fetched every repository again, or after a day.

### When there is no comparison

| The page says                                            | Why                                                                                                                                                       |
| -------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **DAIV hasn't opened a merge request yet**               | Impact begins with DAIV's first merge request                                                                                                             |
| **DAIV is fetching the merge history**                   | No repository's history is complete. The page checks again every minute                                                                                   |
| **The comparison needs 12 full weeks with DAIV**         | DAIV started less than 12 full weeks ago. The page says from which date the comparison shows                                                              |
| **No comparison is possible**                            | DAIV started less than 12 full weeks ago, and the history holds fewer than 12 full weeks before its start                                                 |
| **No comparison.**                                       | The history holds fewer than 12 full weeks before DAIV's start, or no developer was active in them. The page shows the figure for the last 12 weeks alone |
| **No delivery figure**                                   | No developer was active in the last 12 weeks                                                                                                              |
| **DAIV can no longer reach any repository it worked in** | They were deleted, or DAIV's access was removed                                                                                                           |

When GitLab or GitHub hasn't answered DAIV for an hour, the page says since when, and the figures stay on the last 12 weeks DAIV holds in full.

______________________________________________________________________

## Outcome of DAIV's merge requests

The outcome covers the merge requests the bot user opened, into any branch. A merge request is finished when it was merged or closed in the 12 weeks:

| On the page                           | What it counts                                                                                                                                          |
| ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Merged as DAIV wrote them**         | Merged, and no person added commits. It doesn't mean that the first attempt was accepted: people can have asked DAIV for changes                        |
| **Merged after people added commits** | Merged, with at least one commit from a person. Merge commits don't count, nor do the commits of [automated accounts and authors](#accounts-that-count) |
| **Closed without merging**            | Closed in the 12 weeks                                                                                                                                  |
| **Still open today after 30 days**    | Open now, and opened more than 30 days ago, however long ago. It is not part of the finished ones                                                       |

______________________________________________________________________

## Cost of a merged change

The figure is the model spend on code of the 12 weeks, divided by the changes with DAIV's code merged in the same weeks.

- **Spend on code**: every model call of the runs that worked on code, whether or not the run succeeded. A run worked on code when it had changes to publish, or when the agent edited a file in a repository. It includes runs in repositories where DAIV never opened a merge request. An attempt that edited files only through shell commands and then failed counts as other spend.
- **Merged changes**: the merges that brought in a commit of DAIV's that no earlier merge in the same repository had, into any branch and by anyone's merge request. Work merged into a development branch and later released into the default branch counts once, in the week of the first merge. A change that is squashed when it is merged and then cherry-picked to another branch through a merge request of its own counts twice, which makes the cost per change look lower. Changes in the merge requests of automated accounts count as opened by people.
- **Other model spend**: the rest, such as reviews, questions, session titles and repository memory. It is never divided by changes.

The cost is model spend only. Servers and people's time are not in it.

### When the cost says "at least"

| Reason                                                        | What the page shows                                                                                                                          |
| ------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| Some models have no price                                     | **At least** before the amounts, and the names of those models                                                                               |
| Some runs in the 12 weeks are from before DAIV recorded edits | **At least** before the cost and **up to** before other spend, because some failed attempts count as other spend. A note says when this ends |

With both reasons, other spend has neither word, because it can be too low or too high. "At least" amounts are rounded down and "up to" amounts up.

### When there is no cost

| The page says                                            | Why                                                                                                                                     |
| -------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| **No cost to show**                                      | No model used in the weeks has a price, no model that worked on code has one, or DAIV didn't work on code. The line under it says which |
| **No cost per merged change**                            | Changes were merged, but there was no spend on code in the same weeks                                                                   |
| An amount "of model spend on code, and no merged change" | There was spend on code, and nothing with DAIV's code was merged                                                                        |

### Why the counts differ

The three parts count different things, so their numbers can differ for the same weeks:

- **Outcome** counts every merged merge request the bot user opened. The cost counts only those that bring in work no earlier merge had, and adds the merge requests of people that hold DAIV's commits.
- **Delivery** counts merges with DAIV's code into default branches, whether or not the work was merged elsewhere before, and leaves out those of automated accounts. When its number differs from the merged changes, a line under the cost says so and gives the number of delivery.

### Difference from the spend figures

The cost of a merged change isn't **per run that changed code** on [Spend](https://docs.daivagent.com/dev/features/spend/#read-the-summary). That figure divides the spend of successful runs that changed code by those runs. **Impact** adds the attempts that failed, and divides by what was merged: several runs can work on one change, and some changes are never merged. Spend on code in a repository that **Impact** leaves out is in neither of its two amounts.

______________________________________________________________________

## Figures per repository

**Per repository** has one row for each repository DAIV worked in, also when none of its merge requests was merged. It covers the same 12 weeks as the figures above it:

| Column                              | What it shows                                                                                                                                                                                                             |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Repository**                      | Its path, which opens its sessions                                                                                                                                                                                        |
| **DAIV's merge requests**           | How many of the bot user's merge requests were not merged: closed in the 12 weeks, or open now after more than 30 days. Then a bar of all of them, how many were merged, and how many of those after people added commits |
| **Cost per merged change**          | The model spend on code in the repository for each [merged change](#cost-of-a-merged-change) there, and how many changes that is                                                                                          |
| **Delivery per developer per week** | The [delivery figure](#change-in-delivery) before and since DAIV started in the repository, its part with and without DAIV's code, and the merges and developers behind each period                                       |
| **People using DAIV**               | How many people started a run in the repository themselves in the 12 weeks                                                                                                                                                |

A repository whose history is still being fetched, or that DAIV can no longer reach, has a row that says so and no figures.

### Order of the rows

The repositories with the most merge requests that were not merged come first. Select a column heading to sort by it, or use the **Order** menu that replaces the headings on a narrow page. Each column sorts in one direction: highest cost, lowest delivery now, most people, or name from A to Z. The order is in the page's address, so you can bookmark or share it.

Repositories without the figure you sort by come after those that have it, then those whose history is being fetched, then those DAIV can no longer reach. With more than 10 repositories, the table shows the first 10 and a button that shows all.

### Each repository compares from its own start

DAIV can start in one repository months after another, so each row compares from DAIV's start in that repository: its first merge request there, or its first commit when that is earlier. A row can therefore show no comparison yet while the figure for all repositories has one. The row then says from which date it shows, or how much history there is before DAIV's start.

Rows don't add up to the delivery figure above them. A developer active in two repositories in one week counts once there, and once in each row.

### Cost in a row

A row holds only the repository's own spend on code. It says **at least** when one of the models that worked on code there has no price, or when a run there is from before DAIV recorded edits. A row has no cost when nothing was merged, there was no spend on code, or none of the models that worked on code has a price.

### Who counts as using DAIV

A person counts once in a repository, however many runs they started, from the chat, an issue, a merge request, the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) or [MCP](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md). A person who linked their platform account to DAIV is one person, whichever of the two started the run.

Service accounts and automated accounts don't count, nor do runs that nobody started: those of schedules, delegated work, pipelines and submodule merges.

______________________________________________________________________

## What the figures leave out

The last lines of the block say what is left out, with the numbers:

- From delivery, the merge requests of [automated accounts](#accounts-that-count), except the bot user's, and the repositories DAIV never worked in.
- From all three measures, repositories whose history is still being fetched, and those DAIV can no longer reach. The spend on code there is left out too.
- From the outcome and the merged changes, merge requests whose commits DAIV can't read. Delivery counts those as without DAIV's code. Closed and open ones stay in the outcome, which doesn't need their commits.

______________________________________________________________________

## Accounts that count

In the merge history, DAIV tells the work of people from the work of tools, such as a dependency bot. Administrators correct what it got wrong on **Accounts that count** (`/dashboard/insights/impact/accounts/`), which opens from the number of automated accounts at the end of **Impact**. It lists the accounts in the merge history:

| List                                  | What it holds                                                                                                                                           |
| ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Left out**                          | Automated accounts. Their merge requests and commits don't count as a person's                                                                          |
| **Counted**                           | Every other account, in alphabetical order, 50 to a page                                                                                                |
| **Commit authors without an account** | People and tools who added commits to DAIV's merge requests, and whose name and email match no account. DAIV shows this list only when it holds someone |

Beside each account is how many of its merge requests were merged, into any branch, since the history starts. DAIV reads the history in the background, so the page fills by itself. It checks each repository again about every six hours, or later while runs keep the worker busy.

DAIV leaves an account out when one of these is true:

- The git platform marks it as a bot.
- It belongs to a GitLab project or group access token.
- Its username is a known dependency bot's, such as `renovate` or `dependabot[bot]`.

The bot user, the account DAIV works with on the git platform, isn't listed, because its merge requests count for the person who asked for them.

To correct an account, turn its switch off or on. The change applies to the whole history, before and since DAIV, so on **Impact** it changes delivery in both periods, and whose commits count as added by people in the [outcome](#outcome-of-daivs-merge-requests). The row then says that an administrator left the account out or counted it, with the date. Your choice replaces what DAIV detected, and it stays when DAIV reads the account again.

A switch in **Commit authors without an account** applies to that author only. While it is off, their commits don't count as added by people in the [outcome](#outcome-of-daivs-merge-requests).

______________________________________________________________________

## What the history holds about people

The merge history covers everyone who contributed to the repositories DAIV worked in, also people who never signed in to DAIV. If you run a DAIV, you are responsible for this data, so tell those people about it where your rules ask for it.

| What DAIV keeps                                                                  | About whom                                                                                             |
| -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| Platform user ID, username, name and public email address                        | Whoever opened a merge request or was assigned to it. On GitHub, also whoever wrote one of its commits |
| The name and email address on the commits, and how many commits each author made | Authors of commits in merge requests updated since DAIV opened its first one                           |

Beside these, DAIV keeps the number, target branch, dates, outcome and commit IDs of each merge request.

**Who sees it:** administrators only. **Impact** shows totals and names nobody. **Accounts that count** shows names, usernames and how much each one merged or committed. No page shows an email address.

**When it goes:** DAIV keeps the history for as long as it can reach the repository, because the comparison needs the year before DAIV. Once the git platform has refused DAIV a repository for 30 days, DAIV deletes what it holds of it. An outage, a rate limit or a rejected token deletes nothing. People known from that repository only go with it, and so does your correction of them on **Accounts that count**. **Impact** still counts the repository among those DAIV can no longer reach.

If DAIV gets access to the repository back, it fetches the history again from the start, without the corrections it deleted. After more than 30 days without access to any repository, that is the whole history and every correction.

### Remove a person from the history

Whoever runs the server removes a person, with the [`remove_person`](https://docs.daivagent.com/dev/reference/management-commands/#remove_person) command. It erases the person's name, username and email addresses from the history of every repository. The figures on **Impact** stay the same, and the person is no longer on **Accounts that count**, so correct their account before you remove them if you need to.

Warning

A removal can't be undone. Copies in your database backups stay until you delete those backups.

1. See what the command would erase. Give a username when the person has an account on the git platform, and an email address when they only wrote commits:

   ```
   docker compose exec app django-admin remove_person <username-or-email> --dry-run
   ```

   Replace `<username-or-email>` with the person's username or one of their email addresses.

1. Check the account and the addresses it prints.

1. Run the command again without `--dry-run`.

1. If it lists commit authors left with the same name, and one of them is the same person, run it again with that author's address.

DAIV then keeps only the platform's user ID and, for each address, a code from which nobody can read the address. Later fetches recognize the person by these, by the account the platform links a commit to, and by the name their account has on the platform, so their merge requests and commits go on counting without a name. Someone removed by email address, without an account, is recognized by that address only: if they commit under another one, or open a merge request, remove them again.

The command covers the people in the merge history only. A DAIV user of the same person stays as it is, with their sessions and runs, and so do the path of a repository and the target branch of a merge request that have their username in them, such as `<username>/feature`.

### When the encryption key changes

The codes depend on the instance's [encryption key](https://docs.daivagent.com/dev/reference/env-variables/#external-url-and-encryption-key). After that key changes, DAIV can't recognize removed people by address, so it stops fetching the merge history and logs an error instead of storing them again. Restore the old key, or accept the new one:

```
docker compose exec app django-admin remove_person --accept-new-key
```

This drops the codes made with the old key, and the next fetch goes on. DAIV still recognizes the merge requests of removed people who have an account on the git platform, and the commits under that account's current name or public email address, or that GitHub links to the account. Other commits of removed people can come back with their name and email address. Remove these people again by the email address on those commits, also when you removed them by username before.

## Related pages

- [Merge metrics](https://docs.daivagent.com/dev/features/merge-metrics/index.md) — the lines and commits DAIV counts for each merge into a default branch, and [why they can differ from Impact](https://docs.daivagent.com/dev/features/merge-metrics/#difference-from-the-impact-figures)
- [Accounts and roles](https://docs.daivagent.com/dev/getting-started/accounts/index.md) — who is an administrator
