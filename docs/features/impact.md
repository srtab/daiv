---
description: "Correct which git platform accounts and commit authors DAIV counts as people, and which it leaves out as automated tools."
---

# Impact

DAIV keeps a history of every merge request (GitLab) or pull request (GitHub) in the repositories it worked in, from 52 weeks before the week it opened its first one. In that history, DAIV tells the work of people from the work of tools, such as a dependency bot. Administrators correct what it got wrong.

---

## Accounts that count

**Accounts that count** is a page for administrators, at `/dashboard/insights/impact/accounts/` on your DAIV address. It lists the accounts in the merge history:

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

To correct an account, turn its switch off or on. The change applies to the whole history, before and since DAIV. The row then says that an administrator left the account out or counted it, with the date. Your choice replaces what DAIV detected, and it stays when DAIV reads the account again.

A switch in **Commit authors without an account** applies to that author only. While it is off, their commits don't count as added by people.

## Related pages

- [Merge metrics](merge-metrics.md) — the lines and commits DAIV counts for each merge into a default branch
- [Accounts and roles](../getting-started/accounts.md) — who is an administrator
