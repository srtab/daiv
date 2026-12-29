# Accounts and roles

DAIV's web dashboard requires you to sign in. Every signed-in user has one of two roles, **admin** or **member**, which decide what they can see and change. Members manage their own work: agent runs, chats, schedules, API keys and the skills only their runs load. Admins also manage the deployment: users, site configuration, schedule templates, and the skills, MCP servers, plugins and sandbox environments for everyone.

DAIV does not offer email-and-password signup. Signup through your Git platform is off by default: an admin turns it on with **Open social signup**, described in [Turn on OAuth login](https://docs.daivagent.com/dev/reference/site-configuration/#turn-on-oauth-login). Otherwise an admin creates each user, who then signs in with a one-time email code, a passkey, or the Git platform account when OAuth login is on.

## Roles

DAIV has two roles. New users are members.

| Capability                                                                                                                                                                                                                         | Member                                                                            | Admin                             |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- | --------------------------------- |
| Start and view agent runs and chats                                                                                                                                                                                                | On the repositories they can access (see [Repository access](#repository-access)) | On every repository               |
| Create and view [scheduled jobs](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md)                                                                                                                                  | Their own, on repositories they can write to                                      | Everyone's, on every repository   |
| Create API keys                                                                                                                                                                                                                    | Their own                                                                         | Their own                         |
| Revoke API keys                                                                                                                                                                                                                    | Their own                                                                         | Any user's key                    |
| Manage notification channels                                                                                                                                                                                                       | Their own                                                                         | Their own                         |
| **Users**: create, edit and delete users                                                                                                                                                                                           | No                                                                                | Yes                               |
| Decide who can sign in with the Git platform, in the **Users** page's **Sign-in** view (see [Turn on OAuth login](https://docs.daivagent.com/dev/reference/site-configuration/#turn-on-oauth-login))                               | No                                                                                | Yes                               |
| **Service accounts**: create, rename, deactivate and delete them, and manage their API keys and personal MCP servers                                                                                                               | No                                                                                | Yes                               |
| **Configuration**: edit the site configuration                                                                                                                                                                                     | No                                                                                | Yes                               |
| **Schedule templates**: create, edit and delete them                                                                                                                                                                               | No                                                                                | Yes                               |
| **Skills**: open the list, a skill's instructions and its files                                                                                                                                                                    | Their own, the built-in ones and those for everyone                               | All, including every member's own |
| [Upload, replace, download and delete skills for their own runs](https://docs.daivagent.com/dev/customization/agent-skills/#skills-for-your-own-runs)                                                                              | Their own                                                                         | Their own                         |
| [Set the model of a skill someone uploaded for their own runs](https://docs.daivagent.com/dev/customization/agent-skills/#set-the-model-of-your-skill)                                                                             | Their own                                                                         | Every member's                    |
| [Upload, replace, download and delete skills for everyone](https://docs.daivagent.com/dev/customization/agent-skills/#upload-a-global-skill), and set the models of those and of the built-in ones                                 | No                                                                                | Yes                               |
| See how often each skill is used                                                                                                                                                                                                   | No                                                                                | Yes                               |
| Add and change the global MCP servers every user gets                                                                                                                                                                              | No                                                                                | Yes                               |
| Install, refresh and remove the global [plugins](https://docs.daivagent.com/dev/customization/plugins/#install-a-plugin-for-everyone), approve their updates, and set when they load                                               | No                                                                                | Yes                               |
| [Read the skills of a plugin](https://docs.daivagent.com/dev/customization/plugins/#read-a-plugins-skill), with their files                                                                                                        | Their own plugins and the global ones                                             | Every plugin                      |
| [Set the models of a plugin's skills and commands](https://docs.daivagent.com/dev/customization/plugins/#set-the-model-of-a-plugins-skill)                                                                                         | Their own plugins                                                                 | Every plugin                      |
| See every member's personal plugins                                                                                                                                                                                                | No                                                                                | Yes                               |
| Create and change global sandbox environments                                                                                                                                                                                      | No                                                                                | Yes                               |
| Change the [sandbox settings](https://docs.daivagent.com/dev/features/sandbox/#change-the-sandbox-settings) on the **Sandbox environments** page                                                                                   | No                                                                                | Yes                               |
| Consolidate a repository's memory on demand                                                                                                                                                                                        | No                                                                                | Yes                               |
| [Turn memory on or off](https://docs.daivagent.com/dev/features/memory/#turn-memory-on-or-off) and change the [memory settings](https://docs.daivagent.com/dev/features/memory/#change-the-memory-settings) on the **Memory** page | No                                                                                | Yes                               |

The admin-only pages are under **Admin** in the sidebar's **Settings** menu, the cog beside your account.

## Repository access

A member sees and acts on a repository only when they have access to it on the connected Git platform, GitLab or GitHub. DAIV mirrors each user's repository membership from the platform and checks it before it shows or runs anything on a repository. There is no separate DAIV-side permission to manage. Admins skip these checks, but they too can start runs only on repositories DAIV can work on: the ones the sync lists, where the bot user is a Maintainer on GitLab or DAIV's GitHub App is installed. Until the first sync has run, admins can start runs on any repository.

DAIV checks two tiers, matched to the platform's own roles:

| Tier      | Required platform role                                           | Gates                                                                                                                                                                                                                                                                                                                                                                                                                            |
| --------- | ---------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Read**  | GitLab Reporter or above, GitHub read (or higher) collaborator   | Repository and branch pickers, the [memory dashboard](https://docs.daivagent.com/dev/features/memory/index.md), and the MCP `list_repositories` tool.                                                                                                                                                                                                                                                                            |
| **Write** | GitLab Developer or above, GitHub write (or higher) collaborator | Starting an agent run or chat, and creating or running a [scheduled job](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md), from the dashboard, the Jobs API or MCP. Labelling an issue for DAIV or mentioning it on the platform, with or without a DAIV account, unless the repository's [`allowed_usernames`](https://docs.daivagent.com/dev/customization/repository-config/#access-control) decides instead. |

A repository a user cannot read never appears in a listing. A repository they can read but not write to appears, and DAIV rejects their run, chat and schedule attempts with a "not accessible" message.

DAIV learns what a user can access on the platform only after that user signs in with their Git platform account once, and matches the platform account to the DAIV user by email. A user an admin created, who has only ever signed in with an email code, has no repository access until they sign in with GitLab or GitHub once.

A periodic sync copies repository membership from the platform, so a permission change on the platform takes effect at the next sync, not immediately. [Git platform](https://docs.daivagent.com/dev/reference/env-variables/#git-platform) gives the sync schedule and how long DAIV keeps trusting access data after a sync fails.

A service account has no platform account, so this section does not apply to it: an admin lists the repositories it may work on, as [Service accounts](#service-accounts) describes.

## Sign in

The login page is at `/accounts/login/`. A user signs in with any of these methods:

- **Email code.** Works without further setup, as long as DAIV can send email.
- **Git platform account.** Works once an admin has turned on OAuth login.
- **Passkey.** Works once the user has added one.

### Sign in with an email code

DAIV emails a one-time code that signs a user in without a password. Admin-created users and the first admin use this method.

1. On the login page, enter the email address of your DAIV account and select **Continue with email**. DAIV sends no code to any other address.
1. Read the code in the email DAIV sends. The code expires after 5 minutes and accepts 3 attempts.
1. Enter the code and select **Verify & sign in**.

Without an SMTP server, set `EMAIL_BACKEND` to `django.core.mail.backends.console.EmailBackend` and read the code from the app's log with `docker compose logs app`. [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#authentication) lists the email settings. When DAIV can't reach the mail server, the sign-in page says so for any address. When the server refuses the email, for example because it needs a username and password, the page asks for the code as usual, so that nobody can tell which addresses have an account. The app's log holds the error in both cases.

### Sign in with GitHub or GitLab

DAIV offers the platform it is connected to, **GitHub** or **GitLab** including a self-managed GitLab, and never both at once. On the login page, select **Continue with GitHub** or **Continue with GitLab**.

With **Open social signup** off, create each permitted user under **Admin** → **Users** with the email address their Git platform account confirms. For GitLab, DAIV checks the profile's `confirmed_at` to verify that this primary email address is confirmed before it looks up an existing account. Matching ignores case and keeps the existing user's role. If GitLab sends no confirmation or an invalid one, DAIV does not link the account by email. An account already linked to a platform user ID stays linked when the platform email changes.

DAIV checks again, before it saves a new account, that signup is open. A pending signup form cannot create a second user by replacing an email address that already exists.

To turn on Git platform sign-in, [create the OAuth app](#create-the-oauth-app), then follow [Turn on OAuth login](https://docs.daivagent.com/dev/reference/site-configuration/#turn-on-oauth-login).

### Sign in with a passkey

A passkey is Touch ID, Face ID, Windows Hello or a security key. After a user signs in, they add one in the sidebar, under **Settings** → **You** → **Passkeys**. On the login page they then select **Sign in with a passkey**. Email sign-in stays available, so a lost passkey does not lock the user out.

Before a user adds, renames or removes a passkey, DAIV asks them to confirm who they are with an emailed code, with their password if they have one, or with a passkey they already have. A confirmation lasts 5 minutes. A user whose GitLab account has an unconfirmed email address must sign in with an email code once before they can manage passkeys.

DAIV sends the code only to the email address on the user's DAIV account, never to a second address on their GitHub account or one an admin replaced. The code needs working email: when DAIV can't send it, the page says so and the app's log holds the error. A user with a password or a passkey can confirm with that instead.

### Create the OAuth app

Create an OAuth app on your Git platform to get the client ID and client secret that DAIV needs for OAuth login. You need an account that can create the app on that platform, and the URL DAIV is served from (`DAIV_EXTERNAL_URL`), for example `https://daiv.example.com`.

To create the app on GitHub:

1. Open [github.com/settings/developers](https://github.com/settings/developers).
1. Select **OAuth Apps** → **New OAuth App**.
1. In **Application name**, enter a name, for example `DAIV`.
1. In **Homepage URL**, enter your DAIV URL, for example `https://daiv.example.com`.
1. In **Authorization callback URL**, enter your DAIV URL followed by `/accounts/github/login/callback/`, for example `https://daiv.example.com/accounts/github/login/callback/`.
1. Select **Register application**.
1. Copy the **Client ID**.
1. Select **Generate a new client secret**, and copy the secret.

To sign in through a GitHub App instead, such as the one DAIV uses for your repositories, give it the callback and the email permission that sign-in needs:

1. On GitHub, open **Developer settings** → **GitHub Apps** and select **Edit** next to the app.
1. In **Callback URL**, add your DAIV URL followed by `/accounts/github/login/callback/`.
1. Under **Permissions & events** → **Account permissions**, set **Email addresses** to **Read-only**, and select **Save changes**.
1. On the **General** page, copy the **Client ID**.
1. Select **Generate a new client secret**, and copy the secret.

Without **Email addresses**, GitHub refuses DAIV's request for the user's email addresses, and every sign-in ends on **Authentication failed**. Users who authorized the app before you added the permission approve it on GitHub at their next sign-in.

To create the app on GitLab:

1. Open **Admin Area** → **Applications** or **User Settings** → **Applications**.
1. Add a new application.
1. In **Name**, enter a name, for example `DAIV`.
1. In **Redirect URI**, enter your DAIV URL followed by `/accounts/gitlab/login/callback/`, for example `https://daiv.example.com/accounts/gitlab/login/callback/`.
1. Under **Scopes**, select `read_user`.
1. Select **Save application**.
1. Copy the **Application ID** and the **Secret**.

Enter the client ID and secret in the **Users** page's **Sign-in** view, where DAIV calls the secret **Auth Client Secret**: [Turn on OAuth login](https://docs.daivagent.com/dev/reference/site-configuration/#turn-on-oauth-login) gives the steps, and [Authentication](https://docs.daivagent.com/dev/reference/env-variables/#authentication) lists the variables that override the same fields and lock them.

## The first admin

A new DAIV install has no users, so it has no admin. Two paths create the first one: the first Git platform sign-in, and a command in a shell.

### Make the first OAuth sign-in the admin

With OAuth login on and no user in DAIV, the first person who signs in with the Git platform account gets an account even when **Open social signup** is off, and DAIV makes them an admin. DAIV makes a new account an admin whenever the install has no admin, not whenever it has no user. If two people sign in at the same moment, both become admins rather than neither.

### Create the first admin from a shell

Use this path when OAuth login is off. The [`bootstrap_admin`](https://docs.daivagent.com/dev/reference/management-commands/#bootstrap_admin) command refuses to run if an admin already exists, or if a user with that email already exists: promote that user from **Users** instead.

1. Run the command, replacing `admin@example.com` with the admin's email address:

   ```
   docker compose exec app django-admin bootstrap_admin admin@example.com
   ```

1. [Sign in with an email code](#sign-in-with-an-email-code) as that address.

[Deployment](https://docs.daivagent.com/dev/getting-started/deployment/index.md) covers the first-run setup, including email.

## Manage users

Admins manage users under **Admin** → **Users**, at `/accounts/users/`. The page opens on its **Users** view, beside a **Sign-in** view that [turns on OAuth login](https://docs.daivagent.com/dev/reference/site-configuration/#turn-on-oauth-login) and opens signup. The list searches by name or email address and filters by role or to [service accounts](#service-accounts), with a count beside each filter. Each row shows the user's role and whether the account is **Active** or **Inactive**. Select a row to open the user.

### Create a user

1. Under **Admin** → **Users**, select **Create user**.
1. In **Name**, **Email** and **Role**, enter the user's details.
1. Select **Create user**.

DAIV emails the user a welcome message with a sign-in link. The new account has no password: the user signs in with an email code, a passkey, or the Git platform account.

### Edit a user

1. Under **Admin** → **Users**, select the user.
1. Change **Name**, **Email**, **Role** or **Active**. Change **Role** to promote a member to admin or demote an admin to member.
1. Select **Save changes**.

After you change **Email**, DAIV no longer accepts the old address for sign-in by email code, to confirm access to passkeys, or to match a Git platform account that has not signed in before. A code DAIV already sent to the old address stops working.

DAIV keeps at least one active admin. You cannot deactivate your own account, and you cannot demote or delete the last active admin: promote another user first.

### Deactivate a user

Deactivate a user when you may want to restore their access later.

1. Under **Admin** → **Users**, select the user.
1. Clear **Active**.
1. Select **Save changes**.

An inactive user cannot sign in, and DAIV links no Git platform account to them. Their API keys and MCP tokens stop working at once, not at the next sync. DAIV keeps their history and the runs they own.

### Delete a user

Delete a user only when you will never restore their access. Deactivating keeps their history and ownership of runs: see [Deactivate a user](#deactivate-a-user).

Deleting a user cannot be undone

Deleting removes the user's account, their API keys and the data associated with them. Their [spend records](https://docs.daivagent.com/dev/features/spend/index.md) stay, under the name they had, so past totals do not change. You cannot delete your own account.

1. Under **Admin** → **Users**, select the user.
1. Open the **More actions** menu and select **Delete user**.
1. In the dialog, select **Delete user**.

## Service accounts

A service account is a DAIV account for an integration rather than for a person. The integration calls DAIV with the service account's API keys, and the service account keeps working when the person who set it up leaves.

A service account has a name and nothing else a person has:

- It has no email address, no password and no role. DAIV sends it no email.
- It signs in through no flow: DAIV refuses an email code, a Git platform sign-in and a passkey for it. It authenticates only with its API keys.
- It is never an admin, so its keys never open an admin page or endpoint.
- It cannot subscribe to a [scheduled job](https://docs.daivagent.com/dev/features/scheduled-jobs/#subscribers).

A job its keys submit on one of [its repositories](#list-a-service-accounts-repositories) runs as the service account. Its runs show under its name in [spend](https://docs.daivagent.com/dev/features/spend/index.md), it has its own [rate limit](https://docs.daivagent.com/dev/features/jobs-api/#rate-limiting) bucket at the site's jobs rate, and its runs load its own [MCP servers](#give-a-service-account-mcp-servers). A job of its that starts a new session runs on its [default model and thinking level](#set-a-service-accounts-default-model-and-thinking-level) where the job names none. The jobs keep working after the person who set it up is deactivated.

Its keys see only the service account's own sessions, runs, spend records and session files, on every API, and [answer](https://docs.daivagent.com/dev/features/sessions/#who-can-answer-a-session) only its own sessions. They never see a person's.

A service account gets no notifications: the people who hear its runs get them in its place. When a run ends, DAIV picks them once:

- The run's eligible subscribers: the people [subscribed](#subscribe-people-to-a-service-accounts-repositories) to its session's main repository on the service account's list who are active and can read every repository of the session, the submodules DAIV fetched in it included.
- When none is eligible, every active admin, marked **As admin**.

They get the [notifications](https://docs.daivagent.com/dev/features/notifications/#what-produces-a-notification) of its runs and of the runs of the [schedules it owns](https://docs.daivagent.com/dev/features/scheduled-jobs/#subscribers), a batch summary over the runs they hear, and the notices that DAIV [paused](https://docs.daivagent.com/dev/features/sessions/#the-session-inbox) one of its sessions or that the [CI watch](https://docs.daivagent.com/dev/features/pipeline-watch/#notifications) gave up on one of its merge requests. Every active admin gets the notice that one of its schedules [can't run](https://docs.daivagent.com/dev/features/scheduled-jobs/#when-a-schedule-cant-run). Its sessions show in their [Needs you](https://docs.daivagent.com/dev/features/sessions/#home), and its session's page tells an admin who heard it as an admin **You got this as an admin.** DAIV fixes who hears a run when the run ends: someone subscribed, promoted or given access later does not hear it, and someone unsubscribed or demoted later still gets its notifications. Only a [waiting question](#when-a-waiting-question-moves-to-the-admins) changes hands afterwards, in **Needs you**.

Only admins manage service accounts. Under **Admin** → **Users**, a service account's row shows **Service account** in place of the role, and how many repositories it lists, how many API keys it can use and when it was created in place of an email. The **Service account** filter lists only service accounts, and the **Member** filter lists only people.

### Create a service account

Each service account needs a name no other service account has. DAIV ignores letter case when it compares names, so `RT` and `rt` are the same name.

1. Under **Admin** → **Users**, select **Create service account**.
1. In the title, enter a name, for example the integration's name.
1. Select **Create service account**.

DAIV opens the service account's page. Add the repositories it may work on there, then create an API key for the integration.

### Rename a service account

1. Under **Admin** → **Users**, open the menu on the service account's row and select **Manage**.
1. In the title of its page, change the name.
1. Press **Enter**, or leave the field.

DAIV saves the name at once. **Esc** puts the saved name back, and DAIV keeps the saved name when you clear the field or enter another service account's name.

### List a service account's repositories

A service account reaches only the repositories on its list that DAIV can reach: the ones in DAIV's repository catalog, which the access sync keeps. A job its keys submit on any other repository answers `404` on the [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) and the chat API, and a not-found error on the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md), as a repository that does not exist would. While the list is empty, every job it submits answers as not found.

To add a repository:

1. On the service account's page, under **Repositories**, select **Add repository**.
1. Search for the repository and select it.

The picker offers only repositories DAIV can reach, and leaves out the ones already listed.

To remove a repository, select the remove button on its row and confirm. DAIV stops accepting the service account's jobs on it at once; select **Add repository** to list it again.

When DAIV can no longer reach a listed repository, for example after the bot user loses access to it, its row says so, and the service account's jobs on it answer as not found until DAIV can reach it again.

### Subscribe people to a service account's repositories

Each repository on a service account's list has its own subscribers: the people who hear the service account's runs on it. A run with no [eligible](#service-accounts) subscriber reaches every active admin instead. A subscriber who can write every repository of the service account's session can also [answer it](https://docs.daivagent.com/dev/features/sessions/#who-can-answer-a-session), as themselves.

To subscribe someone:

1. On the service account's page, under **Repositories**, select **Add subscriber** on the repository's row, or the add button beside its subscribers.
1. Search for the person by name, email or username, and select them.

The picker lists active people only, never a service account or someone already subscribed. A person who can't subscribe stays in the list, greyed, with the reason: **No GitLab account linked** or **No GitHub account linked** when they have not signed in with the connected Git platform, or `Can't read` and the repository when they can't read it. Someone who can read but not write it can subscribe, marked **read-only**.

To unsubscribe someone, select the remove button on their chip. DAIV saves each change at once.

A subscriber's chip shows what they can do on the repository now:

- **read-only**: they can read it but not write it.
- **can't read now**: they lost read access, or their Git platform account is no longer linked. They don't hear its runs until they can read it again.
- **inactive**: their account is deactivated. They don't hear its runs until it is active again.

A subscription stays when its person loses access or is deactivated, so they hear the runs again once they are back. Under the row, a note says when every admin hears its runs: **No subscribers** when it has none, and **No subscriber can read this repository now** when none of its subscribers can.

Removing a repository from the list removes its subscribers too: the remove dialog names them.

### When a waiting question moves to the admins

A question a service account's run asked stays in the [Needs you](https://docs.daivagent.com/dev/features/sessions/#home) of the subscribers who heard it while they are active and subscribe to the session's main repository. Once none of them does, the question moves to every active admin, marked **As admin**. This happens when you remove the repository from the list, or unsubscribe, deactivate or delete the last of them. The session's page then tells an admin why, under **You got this as an admin.**

The question goes back to a subscriber who heard it once you subscribe them again or activate them. DAIV sends no notification when a question moves either way. A subscriber who loses read access stops seeing the question, but doesn't pass it to the admins.

Only questions move. Failures, findings and paused sessions stay with the people DAIV picked when the run ended.

### Create and revoke a service account's API keys

To create a key:

1. On the service account's page, under **API keys**, enter a name for the key.
1. In **Expires**, select **Never expires**, **In 30 days**, **In 90 days** or **In 1 year**.
1. Select **Create key**.
1. Copy the key into the integration.

DAIV shows the whole key only once. Each row in **API keys** shows when the key expires. In its last 14 days, a key's row reads **Expires in** and the days left. Once a key expires, DAIV rejects it and marks its row **Expired**: create the next key before then.

To revoke a key, select **Revoke** on its row, then **Revoke** in the dialog. DAIV rejects the key at once and keeps it in the list, marked **Revoked**.

### When a service account's key is about to expire

Every 15 minutes, DAIV checks the keys of the active service accounts. Every active admin gets a [notification](https://docs.daivagent.com/dev/features/notifications/#what-produces-a-notification) when a key enters its last 14 days, and another when it expires. Each names the service account, the key and its expiry date, and opens the account's page at **API keys**. Each key alerts on its own: two keys that expire together send two notifications of each kind. A key that has already expired when DAIV first finds it sends only the second notification.

While a key is in its last 14 days, every active admin's [Needs you](https://docs.daivagent.com/dev/features/sessions/#home) lists a **Key expiring** item for it, with the days left as the key's row counts them. Once the key expires, a **Key expired** item takes its place. The key's row is the only mark on the account's page: its header and its row under **Admin** → **Users** show nothing more.

DAIV raises no alert for a revoked key, a key that never expires or a person's key. To clear a key's alert, create the next key, put it in the integration, then revoke the old key. Creating the next key doesn't clear the alert, because only revoking the old one shows that the integration no longer uses it.

While a service account is inactive, its keys raise no alert and their items leave **Needs you**. When you activate it again, the items come back, and the next check sends only the notifications a key hasn't sent yet, such as the expired notification of a key that expired while the account was inactive. Deleting a service account deletes its keys and their items.

### Set a service account's default model and thinking level

A service account's default model and thinking level run the new sessions its jobs start, ahead of each repository's [`.daiv.yml` models](https://docs.daivagent.com/dev/customization/repository-config/#model-overrides), unless a job names its own `agent_model` or `agent_thinking_level`. A job that continues a session, with `thread_id` or on a merge request a session already owns, keeps that session's model. A schedule the service account owns runs on them where the schedule names no model or thinking level. With nothing set, the account's jobs choose their model as a person's do: `.daiv.yml`, then the site default.

1. On the service account's page, under **Model**, select the model pill.
1. Optional: under **Effort**, select a thinking level.
1. Optional: select a model, which also closes the picker. The rest of the picker works as in [Pick a model and effort](https://docs.daivagent.com/dev/features/sessions/#pick-a-model-and-effort).
1. If the picker is still open, close it.

DAIV saves both values when the picker closes with a change, and a change reaches only the sessions the account starts afterwards. With only a thinking level set, the pill shows **Repository or site default** and the level. To clear both, select **Use the default**.

DAIV keeps the saved values and shows **DAIV can't use** and the model under the pill when you pick a model it can't use now: one whose provider is switched off or has no API key, or one it can't parse.

### A service account that can't run

While a service account's default model can't be used, for example after its provider is switched off, DAIV refuses every job of its that starts a new session and names no `agent_model`: `400` on the [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/#error-responses) and on the chat API's hand-off, and an error on the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md). DAIV checks the repositories first, so a job on a repository out of its reach still answers as not found. Its jobs that name a model, and the ones that continue a session, still run. A chat the account opens itself through the chat API never uses the default model: naming no model, it runs on the repository's or the site's. A schedule it owns fails on its own, as [When a schedule can't run](https://docs.daivagent.com/dev/features/scheduled-jobs/#when-a-schedule-cant-run) describes.

On the first refused job, every active admin gets one [notification](https://docs.daivagent.com/dev/features/notifications/#what-produces-a-notification) naming the account and the model, and a **Can't run** item in their [Needs you](https://docs.daivagent.com/dev/features/sessions/#home) that opens the account's page. Later refused jobs send nothing more until the state ends. While it lasts, the account's page shows a **Can't run** badge and a banner saying since when, its **Model** pill is marked stale, and its row under **Admin** → **Users** shows **Can't run**. An inactive service account shows **Inactive** and none of these.

The state ends when an admin saves the account's model, another one or **Use the default**, or when DAIV accepts a job of its on the default model again or one of its schedules starts on it, for example after its provider is switched back on. A later refused job notifies every active admin again.

### Deactivate a service account

Deactivate a service account to have DAIV reject its integration's calls at once, for example when a key leaks.

1. On the service account's page, select **Deactivate**.
1. In the dialog, select **Deactivate**.

The page shows **Inactive**. While a service account is inactive:

- DAIV rejects all its API keys on the [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md), the chat, sessions and spend APIs and the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md).
- Its [schedules don't start](https://docs.daivagent.com/dev/features/scheduled-jobs/#how-scheduled-runs-start) at their scheduled times.
- DAIV starts no run to [fix CI](https://docs.daivagent.com/dev/features/pipeline-watch/#how-it-works) on its merge requests.
- Its failing schedules, its **Can't run** state and its keys leave every admin's [Needs you](https://docs.daivagent.com/dev/features/sessions/#home).

The jobs it already submitted carry on: a queued one still runs, and a finished delegated batch still resumes the run that delegated it.

Select **Activate** to accept its keys again; revoked and expired keys stay rejected. Its items that still apply return to **Needs you**. DAIV doesn't start the CI fixes the account missed.

### Give a service account MCP servers

A service account's runs load every global MCP server and its own personal servers, never a person's. To add one, select **Add server** under **MCP servers** on its page. [Personal servers](https://docs.daivagent.com/dev/customization/mcp-tools/#personal-servers) describes what every admin can change on them.

### Delete a service account

Deleting a service account cannot be undone

Deleting removes the service account, its API keys, its MCP servers, its schedules and its repository list with its subscribers. Its sessions stay without an owner, and its [spend records](https://docs.daivagent.com/dev/features/spend/index.md) stay under its name.

1. On the service account's page, open the **More actions** menu and select **Delete**.
1. In the dialog, select **Delete service account**.

## Account pages

Every signed-in user, member or admin, has these pages. All but **Home** are under **You** in the sidebar's **Settings** menu, the cog beside your account.

| Page                      | Route                    | What it does                                                                                                                                            |
| ------------------------- | ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Home**                  | `/dashboard/`            | Your landing page after sign-in, with a link to **Team insights**.                                                                                      |
| **API keys**              | `/accounts/api-keys/`    | Create and revoke personal API keys for programmatic access.                                                                                            |
| **Notification channels** | `/accounts/channels/`    | Choose how DAIV notifies you about your agent runs. [Notifications](https://docs.daivagent.com/dev/features/notifications/index.md) lists the channels. |
| **Passkeys**              | `/accounts/mfa/`         | Add and remove the passkeys you sign in with.                                                                                                           |
| **Preferences**           | `/accounts/preferences/` | Choose the language of DAIV's pages, emails and notifications for you. See [Choose your language](#choose-your-language).                               |

API keys authenticate calls to the [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) and the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md). The list shows your own keys, each with its state: **Active**, **Expires in** and the days left in its last 14 days, **Expired** or **Revoked**. A member sees only their own keys. An admin can select **Everyone** to list every user's keys with their owners, where **Owner inactive** marks a key DAIV rejects because its owner is deactivated, and **Mine** to go back.

### Choose your language

DAIV's pages are in English or Portuguese (Portugal), and each person chooses theirs. A text DAIV has no Portuguese for shows in English. Dates and numbers follow the same choice, so in Portuguese a date reads 20/12/2026 and a number 1.234,5.

1. In the sidebar, open **Settings** and select **Preferences**.
1. In **Language**, select a language, or **Instance default** to follow the instance default.
1. Select **Save preferences**. The page reloads in the language you chose.

Until you choose one, you see the instance default, which an admin sets in **Configuration** → **General** or with [`DAIV_LANGUAGE`](https://docs.daivagent.com/dev/reference/env-variables/#language). The sign-in pages are in the instance default too.

Your choice also sets the language of the emails DAIV sends you and of your notifications on every channel. A notification keeps the language it was written in, so one written before you change languages arrives in the old one. An email to an address no account has, such as a sign-in code, is in the instance default.

What DAIV posts on GitLab and GitHub, such as the note that it could not address an issue or the footer of a merge request it opens, is in the instance default, whoever asked. So are its fixed replies on an issue or a merge request, such as `/help`. Your choice does not change the language the agent writes its own replies in, and the public pages and the blog stay in English.

## Related pages

- **Deployment**

  ______________________________________________________________________

  Install DAIV, configure email, and create the first admin.

  [Deployment](https://docs.daivagent.com/dev/getting-started/deployment/index.md)

- **Platform setup**

  ______________________________________________________________________

  Connect DAIV to GitLab or GitHub, the same platform used for OAuth login.

  [Platform setup](https://docs.daivagent.com/dev/getting-started/platform-setup/index.md)

- **Jobs API**

  ______________________________________________________________________

  Authenticate programmatic agent runs with a personal API key.

  [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md)
