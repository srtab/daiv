# Plugins

A Claude Code plugin packages skills, commands, agents, MCP servers, hooks and other parts in one directory of a git repository or an archive. DAIV reads the same format as Claude Code, so a plugin needs no file written for DAIV. Before a plugin installs, DAIV shows you what it adds, what DAIV skips, and about how many tokens its skills add to a request.

A plugin is personal or global:

|                                                                                        | Personal plugin                 | Global plugin          |
| -------------------------------------------------------------------------------------- | ------------------------------- | ---------------------- |
| Who installs it                                                                        | Anyone, for themselves          | An admin, for everyone |
| Which runs can load it                                                                 | The runs that act for its owner | Every run              |
| Who sees it                                                                            | Its owner and the admins        | Everyone               |
| Who can set its status, refresh it, approve its updates and remove it                  | Its owner                       | Any admin              |
| Who can [read its skills and their files](#read-a-plugins-skill)                       | Its owner and the admins        | Everyone               |
| Who can [set the models of its skills and commands](#set-the-model-of-a-plugins-skill) | Its owner and the admins        | Any admin              |

## Install a plugin

You need the URL of a git repository, or of [an https archive](#install-from-an-archive).

1. In **Settings → Plugins**, select **Install plugin**. The form opens on **Git repository**.
1. If you are an admin, under **Who it’s for**, select the first card to install it for yourself, or [**Everyone**](#install-a-plugin-for-everyone). A member's plugin is always their own, so the form does not ask.
1. In **Repository URL**, enter the repository's https URL, such as `https://git.example.com/team/plugins`. For a repository on the GitLab or GitHub instance DAIV is connected to, its ssh URL works too, such as `git@gitlab.example.com:team/plugins.git`.
1. If you want another version than the default branch's, enter it in **Branch, tag or commit**. A commit is its full 40-character SHA. The plugin [updates](#how-a-plugin-updates) with a branch or a tag, and stays as it is at a commit.
1. If the plugin is not at the repository's root, enter its directory in **Subdirectory**, such as `plugins/hookify`.
1. Select **Fetch plugin**. DAIV fetches the repository in the background and opens the review. **Cancel** stops the fetch. DAIV fetches one plugin or marketplace at a time for each person.
1. Check what the plugin adds and skips. Under **When it loads**, keep **Active** or pick another [status](#choose-when-a-plugin-loads).
1. If the plugin has [options](#enter-a-plugins-options), enter their values under **Options**. An asterisk marks a required one.
1. Select **Install**. The plugin's page opens.

DAIV runs nothing from the repository while it fetches it. It does not run hooks or git filters, and it stores a Git LFS file as its pointer.

### Which repositories DAIV can fetch

The form names the host of the GitLab or GitHub instance DAIV is connected to. What DAIV fetches with credentials is the same on both platforms:

| Repository                                                              | How DAIV fetches it                                                   |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------- |
| On that host, among the repositories DAIV works on, and you can read it | With a short-lived token for that repository only. It can be private. |
| Any other repository on that host                                       | Without credentials, so it must be public.                            |
| On another host                                                         | Without credentials over https, so it must be public.                 |

DAIV knows what you can read once you have signed in with your GitLab or GitHub account ([Repository access](https://docs.daivagent.com/dev/getting-started/accounts/#repository-access)). Until then, you can install only from public repositories. An admin can install from any repository DAIV works on.

A private repository that DAIV does not work on answers **Not found**, even when you can read it. Give DAIV access to it first: on GitLab, add DAIV's user to the project as a Maintainer; on GitHub, add the repository to the App's installation. DAIV can fetch from it after its next repository access sync.

On GitLab, the short-lived token is a [project access token](https://docs.daivagent.com/dev/reference/env-variables/#gitlab). Where DAIV can't create one, it refuses the install instead of using a broader credential.

When DAIV used its own access, the review and the plugin's page show the repository, such as **Repository: team/plugins on GitLab**.

### Install from an archive

An archive is a tar file, compressed or not, or a zip file, at an https URL. You also need its SHA-256, which `sha256sum plugin.tar.gz` prints.

1. In **Settings → Plugins**, select **Install plugin**, then **Archive**.
1. If you are an admin, under **Who it’s for**, select the first card to install it for yourself, or [**Everyone**](#install-a-plugin-for-everyone).
1. In **Archive URL**, enter the archive's URL, such as `https://example.com/plugin.tar.gz`.
1. In **SHA-256**, enter its 64 hexadecimal characters.
1. Select **Fetch plugin**, check the review, then select **Install**.

DAIV downloads the archive without credentials, from the connected platform's host too, so its URL must be public. It follows redirects to other public https URLs. It unpacks the archive only when its SHA-256 is the one you entered.

The URL can be a signed one. DAIV uses its query, the part after `?`, to download the archive, and leaves it out of the plugin's page and of what it stores with the plugin.

When the archive holds a single directory and nothing beside it, that directory is the plugin's, as in the source archives GitLab and GitHub make. Otherwise the plugin is at the archive's root, as it is when that directory is the plugin's own `skills`, `commands` or `.claude-plugin`.

### Install a plugin for everyone

An admin who selects **Everyone** installs a global plugin. While it is **Active**, it loads in every run: each member's, a service account's, and a run that acts for nobody, such as one a webhook starts for a person DAIV does not know.

Every member can open a global plugin's page. The page shows its full source, the path of a private repository included.

The admins hold global plugins together. Two global plugins can't have the same name, whichever admins install them, and any admin can set the status of one, refresh it, approve its updates or remove it. A global plugin stays when the account of the admin who installed it is deleted.

### When a global and a personal plugin share a name

The global plugin applies and the personal one does not load, in runs, in the **Tools** menu and in the `/` list. This holds whatever the global plugin's status: while it is **Disabled**, neither loads. The personal plugin stays installed: its owner sees **Shadowed by global** and its name in the list, and can still remove it. It loads again, from its owner's next run, once an admin removes the global plugin.

The review says so before you install either one.

## See what members installed

For an admin, **Settings → Plugins** lists every member's personal plugins beside the global ones, with each plugin's owner. The owner filter above the list narrows it to one person's plugins.

An admin can open a member's plugin, read what it adds and where it comes from, [read the files of its skills](#read-a-plugins-skill), and [set the models of its skills and commands](#set-the-model-of-a-plugins-skill). The page shows them none of the option values the member entered. Only its owner can change the plugin's settings, refresh it, approve its updates or remove it. The list and the page show an admin the plugin's status, not that an update waits or that a refresh failed.

## Use a marketplace

A marketplace is a git repository that lists Claude Code plugins in `.claude-plugin/marketplace.json`. DAIV reads the same file as Claude Code. Only admins see marketplaces and install from them: on their **Plugins** page, the **Installed** tab lists the plugins and the **Marketplaces** tab the marketplaces. Adding a marketplace installs none of its plugins, and DAIV runs no command that it names.

### Add a marketplace

You need to be an admin, and the marketplace's GitHub `owner/repo` or git URL.

1. In **Settings → Plugins → Marketplaces**, select **Add marketplace**.
1. In **Repository**, enter where it is. `owner/repo` means a repository on GitHub, on a GitLab instance too. For any other host, enter the https URL. The ssh URL works for a repository on the GitLab or GitHub instance DAIV is connected to.
1. If you want another listing than the default branch's, enter it in **Branch, tag or commit**. A commit is its full 40-character SHA.
1. Select **Add marketplace**. DAIV fetches the repository in the background and opens the marketplace's page. **Cancel** stops the fetch.

If you leave the page while DAIV fetches, the marketplace shows in the **Marketplaces** tab once the fetch ends.

DAIV fetches a repository it works on with a short-lived token for that repository only, so it can be private. It fetches any other without credentials, so it must be public.

DAIV refuses a marketplace when:

- Its URL points to a `marketplace.json` file or an archive, or it is a local path. DAIV adds marketplaces from git repositories only.
- Its URL holds a password, or an https URL a user name.
- The repository has no `.claude-plugin/marketplace.json`, or the file isn't valid.
- Claude Code reserves its name for another marketplace, or a marketplace of that name is already added.
- It lists more than 10,000 plugins.
- It is over a limit on its size, its number of files or the number of marketplaces. An operator sets them with the [`PLUGINS_` variables](https://docs.daivagent.com/dev/reference/env-variables/#plugins).

### Find a plugin in a marketplace

1. In **Settings → Plugins → Marketplaces**, open the marketplace. Its page lists the plugins by name, 50 to a page.
1. Search by name, description, category or tag, or pick a **Category**. The page's address keeps both, so you can share or bookmark it.

A plugin that can't be installed says why, beginning with **Can’t install**:

- It comes from running a command, or it is an npm package.
- It is an archive that needs request headers, or that has no SHA-256.
- Its entry isn't valid.
- Its path leads outside the marketplace's repository.
- An earlier plugin in the marketplace has the same name.

**Installed** marks a plugin you installed from this marketplace, and opens its page. A plugin of the same name that came from somewhere else doesn't count.

### Install a plugin from a marketplace

You need to be an admin. A plugin from a marketplace is always [global](#install-a-plugin-for-everyone): it installs for everyone.

1. In **Settings → Plugins → Marketplaces**, open the marketplace and find the plugin.
1. Select **Review**. DAIV fetches the plugin in the background, then opens [the review](#what-the-review-shows). **Cancel** stops the fetch.
1. Check what the plugin adds and skips. Under **When it loads**, keep **Active** or pick another [status](#choose-when-a-plugin-loads).
1. If the plugin has [options](#enter-a-plugins-options), enter their values under **Options**.
1. Select **Install**. The plugin's page opens. **Cancel** takes you back to the marketplace, at the same search and page.

DAIV fetches the plugin with [the same access as any other install](#which-repositories-daiv-can-fetch), from where its entry says:

| The entry's source                  | What DAIV fetches                                                                                                   |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| A path, such as `./plugins/hookify` | That folder of the marketplace's repository, at the commit the listing shows                                        |
| `github`, `url` or `git-subdir`     | That repository, or its folder. The entry's `sha` comes before its `ref`. `owner/repo` means a repository on GitHub |
| `archive`                           | That archive, [without credentials](#install-from-an-archive) and only with the entry's SHA-256                     |

The plugin's page and the **Plugins** list name the marketplace it came from. From then on, [the plugin follows what the marketplace lists](#how-a-plugin-from-a-marketplace-updates).

### What the marketplace adds to a plugin

A marketplace's entry can describe a plugin and list parts of it. DAIV combines the entry with the plugin's own `plugin.json` as Claude Code does:

- The entry's description, author and homepage replace the plugin's. Its version applies only when `plugin.json` has none.
- The `commands`, `agents` and `skills` the entry lists load besides the plugin's own. When the plugin is the whole repository of the marketplace, the entry's `skills` load instead of the others, if any of their paths exists.
- For a plugin without a `plugin.json`, the entry stands in for it, with its MCP servers and options too. Beside a `plugin.json`, DAIV ignores those two in the entry.
- DAIV skips the parts of an entry that it [does not load from any plugin](#parts-daiv-does-not-load), and a path of the entry that is missing or of the wrong kind. The review lists them under **Skipped**.

An entry with `"strict": false` says that it lists every part itself. When the plugin's `plugin.json` exists and the entry lists parts too, DAIV refuses the plugin, as Claude Code does.

### When a marketplace's plugin doesn't install

The reason shows under the plugin's name in the marketplace, and nothing is installed. Most reasons are the ones of [any other install](#why-daiv-refuses-a-plugin). These come from the marketplace:

| Message                                                        | What to do                                                                                                      |
| -------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| **Not found. DAIV can't read…, where this plugin lives.**      | Give DAIV access to the repository the message names, or tell the marketplace's author that it is gone.         |
| **Its plugin.json and its marketplace entry both list parts…** | Ask the marketplace's author to remove `"strict": false` or the parts from the entry.                           |
| **This review expired. Select Review again.**                  | Select **Review** again. The review is too old, or what the marketplace lists for the plugin has changed since. |
| **…no longer lists…**                                          | The marketplace dropped the plugin since you opened the review.                                                 |
| **The marketplace… was removed.**                              | An admin removed the marketplace. Add it again to install from it.                                              |
| **Only admins can install plugins from marketplaces.**         | You are no longer an admin. Ask one to install the plugin.                                                      |

### Refresh a marketplace

DAIV checks each marketplace on the same schedule as [the installed plugins](#how-a-plugin-updates), with the same access as when you added it. When its branch or tag leads to another commit, the listing becomes that commit's. After each check that succeeds, DAIV checks the plugins installed from the marketplace.

To check now, open the marketplace and select **Refresh**, which its menu in the list has too. A message says how many installed plugins DAIV is now checking, or that the listing could not be checked. When no plugin comes from the marketplace, it says whether the listing changed.

A marketplace added at a commit reads **Pinned**, and its listing doesn't change. Its plugins that live in other repositories still follow their branches and tags. To follow another commit, remove the marketplace and add it again.

When a check fails, the marketplace keeps the last listing it had and counts under **need attention**. The plugins installed from it keep running without updates. Its page says why:

| The list reads                                                             | What happened                                                                                                                                                                                                 | What to do                                                                                                                              |
| -------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| **Refresh failed**                                                         | DAIV could not read the listing: nothing is at its address, the file isn't valid, the repository is too large, or the marketplace has another name. The banner has the reason and the time of the next check. | Wait for the next check, or select **Refresh**. If the marketplace has another name, remove it and add it again.                        |
| **Not updating**, and the page says DAIV can no longer read the repository | DAIV lost its access to the repository, or the repository was deleted.                                                                                                                                        | Give DAIV access back. DAIV updates the listing at its next check.                                                                      |
| **Not updating**, and the page says it leads to a different repository     | Another repository is now at the marketplace's address.                                                                                                                                                       | Remove the marketplace, then add it from the right URL. If the first repository comes back, DAIV updates the listing at its next check. |

### Remove a marketplace

Warning

Removing a marketplace deletes it and its listing for every admin. To browse it again, you add it again.

1. In **Settings → Plugins → Marketplaces**, open the marketplace's menu and select **Remove**.
1. In the dialog, check which installed plugins came from it, then select **Remove**. They stay installed and keep loading, but they stop updating.

To resume their updates, open one of the plugins and select **Add the marketplace again**, or add the marketplace yourself. It must have the same name and come from the same repository, at any branch, tag or commit. A message says how many plugins update again, from the next check on. A fork with the same name resumes none.

## What the review shows

The review reads the plugin at one commit, or one archive, and stores nothing until you select **Install**:

- **Source** holds the marketplace the plugin comes from, if any, the repository URL, the branch, tag or commit you entered, the commit it named, the subdirectory, and the platform repository when DAIV used its own access. For an archive, it holds the URL without its query, and the SHA-256.
- **What it adds** lists each skill, command and agent with its full name, such as `/hookify:list`. **Hidden from the model** marks one that sets `disable-model-invocation: true`, and **Not in the / list** marks one that sets `user-invocable: false`.
- **MCP servers** names each server, and the host it connects to or the option that holds the host. When the option has a default, it also names the host that default leads to, which is where DAIV connects if you leave the option empty. It warns about a host that resolves to an address DAIV can't connect to now. You can install the plugin anyway, and the server loads once that changes.
- **Hooks** lists each [hook](#use-a-plugins-hooks) DAIV runs: its event, its matcher and its `if` when it has them, and its command.
- **Options** has a field for each value the plugin asks for.
- The token line estimates what the names and descriptions of its skills and commands add to a request, at four characters per token. Parts hidden from the model do not count, and neither do its agents or the tools of its MCP servers.
- **Skipped** lists each part DAIV does not load, with its path and the reason.

**Install** fetches the reviewed commit or archive again and installs it only when its files are the ones the review showed, even when the branch has moved since. A review is valid for one hour by default.

The plugin's page then shows its version: the `version` in its `plugin.json`, else the one in its marketplace's entry, else the first 12 characters of the commit or of the archive's SHA-256.

## Choose when a plugin loads

Each plugin has one status, which its owner sets:

| Status        | When the plugin loads                                                 |
| ------------- | --------------------------------------------------------------------- |
| **Active**    | In every run, unless a chat, a hand-off or a schedule switches it off |
| **On-demand** | Only in a chat, a hand-off or a schedule that switches it on          |
| **Disabled**  | Never. The plugin stays installed                                     |

To change it, open the plugin's page, pick the status under **When it loads**, and select **Save changes**. In **Settings → Plugins**, the plugin's menu has the same choice under **Set status**. The change applies from each session's next run.

Runs that the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md), the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md) or a webhook starts go by the status alone, and so do the sessions a run [delegates to](https://docs.daivagent.com/dev/features/orchestration/index.md). They load every **Active** plugin and no **On-demand** one, whatever the session's switches say.

### Switch plugins for a chat, a hand-off or a schedule

The **Tools** menu, behind the plug in the message box, lists your plugins and [MCP servers](https://docs.daivagent.com/dev/customization/mcp-tools/index.md) in one list, by name. **On by default** holds the **Active** ones and **On demand** the **On-demand** ones. The number beside the plug is how many are on, and a dot shows that your switches differ from the statuses.

1. Select the plug.
1. Switch a plugin on or off. With more than 8 entries, **Filter by name…** narrows the list.
1. Send your message, hand off the task or save the schedule.

**Turn all off** switches off every plugin and server, and leaves the switches of [a plugin's own servers](#switch-a-plugins-mcp-servers) as they are. **Back to defaults** sets each switch back to its status. The `/` list follows your switches before you send.

What a switch affects depends on where you set it:

- **In a chat**, it applies from the session's next run, and stays until you change it. A message you send during a run applies its switches to the next one.
- **In a hand-off**, every session the hand-off starts keeps it.
- **In a schedule**, every run of the schedule uses it, those **Run now** starts included. When an admin selects **Run now** on a member's schedule, the run does not load that member's personal plugins.

The menu leaves out a **Disabled** plugin, a [shadowed](#when-a-global-and-a-personal-plugin-share-a-name) one, and one with nothing to load, because DAIV skips every part or its MCP servers, its only parts, are all **Disabled**. DAIV ignores a switch for a plugin that is gone. A session or a schedule keeps its switch for a plugin while that plugin is **Disabled**, and follows it again afterwards.

### Switch a plugin's MCP servers

A plugin's MCP servers sit under it in the **Tools** menu, each with its own switch. The arrow on the plugin's row shows and hides them, and the numbers in the menu do not count them.

A server loads only while its plugin is on. Switching the plugin off folds its servers, and switching it on again brings their switches back as they were. A server's switch lasts as long as its plugin's: in a chat until you change it, in a hand-off for every session it starts, and in a schedule for every run.

A server that can't load has no switch, and an amber dot marks its plugin. **Fix** opens the plugin's page, for the plugin's owner only.

## How a plugin updates

DAIV checks the source of every plugin installed from a repository's URL on a schedule, every 30 minutes by default, and fetches it once however many people installed from it. When the branch or tag you installed from leads to another commit, the plugin moves to that commit's version without you doing anything, unless the update [waits for you](#approve-an-update). Each run that starts afterwards uses the new version, in a session you already have open too. A run that is already going keeps the version it started with.

Your option values, the plugin's status and your switches stay as they are, and so does the status of each MCP server the plugin keeps. The value of an option that the new version no longer declares is deleted.

A plugin installed from an archive or from a 40-character commit is pinned: DAIV never checks it. To move it to another version, remove it and install it again. A plugin installed from a marketplace moves when [its marketplace](#how-a-plugin-from-a-marketplace-updates) names another commit or archive.

On the plugin's page, **Source** says when DAIV last checked and how often it does, or **Pinned · doesn't update**. For a plugin from a marketplace, it says that the plugin updates with its marketplace. An operator sets the schedule with [`PLUGINS_REFRESH_CRON`](https://docs.daivagent.com/dev/reference/env-variables/#plugins).

DAIV fetches an update with the same access as the install: with a short-lived token for the repository it used one for, and without credentials for any other. A personal plugin from a private repository updates only while you can read that repository.

### How a plugin from a marketplace updates

DAIV checks a plugin installed from a marketplace right after its marketplace, on the same schedule. The plugin moves to another version when:

- The marketplace's entry names another `ref`, `sha`, `sha256` or path in the same repository, or another archive on the same host.
- The entry is a path in the marketplace's repository, and the plugin's files there change.
- The entry's description, version, `commands`, `strict` or another field changes.
- The entry names a branch, a tag or nothing, and that leads to another commit of its repository.

The update [waits for an admin](#approve-an-update) in the same cases as any other, whether the change comes from the plugin's files or from the entry. An admin can approve an update that waits after the plugin's updates stopped too.

### When a marketplace renames a plugin

A marketplace can rename a plugin it lists, with `renames` in its `marketplace.json`. At its next check, DAIV follows the rename, through several steps if there are any, and the plugin moves to the new entry's version. When that version's `plugin.json` has another name too, or there is no `plugin.json`, the plugin takes the new name. DAIV also renames a plugin whose later version takes the name its marketplace lists it under.

From the next run on, the plugin's skills, commands and agents load under the new name, such as `/<new-name>:<skill>`. What you set for the plugin follows it:

- Its status, its option values and the status of each of its MCP servers.
- The switches for it and its servers in sessions, in schedules and in messages that wait for a run. They replace any switch for a member's personal plugin of the new name, which the renamed one [now shadows](#when-a-global-and-a-personal-plugin-share-a-name).
- The models set for its skills on their pages, and the site's own models for its skills and subagents.

What you wrote yourself keeps the old name, so change it where you use it:

- The prompt of a schedule that calls `/<old-name>:<skill>`.
- The models in a repository's `.daiv.yml`, and the ones an environment variable sets.

The usage counts of its skills start again under the new name.

When the update that renames a plugin [waits for approval](#approve-an-update), the banner lists the rename first, and the plugin keeps its old name until an admin approves it. Afterwards, the plugin's page says under **About** which name it had, which marketplace renamed it, and when.

### When a marketplace drops a plugin

A plugin that its marketplace no longer lists stays installed, and stops updating. A marketplace can instead ask to have such plugins removed, with `"forceRemoveDeletedPlugins": true` in its `marketplace.json`. Its page, and the review of each of its plugins, then say **The marketplace asks DAIV to remove a plugin that it stops listing.**

Warning

When such a marketplace drops a plugin, DAIV removes it at its next check without asking, with its option values and its MCP servers. Runs already going keep it until they finish.

DAIV removes a plugin only after it has read the marketplace's current listing. It keeps the plugin when the marketplace's check fails, when the plugin's entry isn't valid, when a rename leads to a plugin the marketplace doesn't list, and when the marketplace itself was removed. While any entry of the listing has no valid name, DAIV also keeps the plugins that are missing from it. A plugin whose rename waits for approval, or couldn't go through, stays too as long as the marketplace lists its new entry.

A marketplace that starts asking for removals later, or that you add again, also has the plugins it dropped before removed.

### See what marketplaces changed

For admins, a notice at the top of **Settings → Plugins** lists each plugin that a marketplace renamed or removed, with the date and the reason. **Show all** opens the ones after the first five. **Dismiss** clears the changes you see for every admin. What an admin did, such as removing a plugin or approving a rename, is not in the notice.

### Refresh a plugin now

1. In **Settings → Plugins**, open the plugin.
1. Select **Refresh**. The button reads **Checking…** until the check ends, and a message then says whether the plugin is up to date, has moved to another version, has an update that waits for you, or could not be checked.

For a plugin from a marketplace, DAIV checks the marketplace first, then the plugin.

The plugin's menu in the list has **Refresh** too. A pinned plugin has none, nor has one whose marketplace was removed, and the button on the page is off while the page has unsaved changes.

### Approve an update

An update waits for the plugin's owner when it would send data to another place or can't run without a value:

- It adds an HTTP or SSE MCP server.
- It changes the scheme, host or port that one of the plugin's MCP servers connects to. This includes a change to the default of an option that is part of that address, when you entered no value of your own.
- It sends an option marked `sensitive` that the plugin already had to an MCP server that did not get it before. The update does not wait when another of the plugin's servers, at the same scheme, host and port, already got the value.
- It no longer marks as `sensitive` an option that was, so the agent could read its value.
- It has a required option with no default, and you have not entered a value for it.

An update that adds or changes a [hook](#use-a-plugins-hooks) does not wait for that. DAIV installs it and [sends the owner a notice](https://docs.daivagent.com/dev/features/notifications/#what-produces-a-notification) with the new commands. When an update to a plugin with hooks changes only other files, such as a script that a hook starts, the notice lists all of the plugin's hooks.

Until you let an update in, runs keep the version you have. To let it in:

1. In **Settings → Plugins**, open the plugin that reads **Update waiting** or **Needs a value**.
1. In the banner at the top, check each change the update makes.
1. If the banner has fields, enter their values.
1. Select **Approve update**, **Save and update** or **Save and approve update**. The plugin moves to the new version, unless a value is still missing.

When the source moves to another commit while an update waits, the banner shows that version instead, and DAIV checks its changes again. An approval or a value you gave for the version it replaces does not carry over.

### When a plugin can't update

The plugin keeps the version it has, and its page tells its owner why:

| The list reads                                                                 | What happened                                                                                                                                                                                                                                                                   | What to do                                                                                                      |
| ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| **Refresh failed**                                                             | DAIV could not check the source: nothing is at its address, the plugin is too large or not valid, or the update gives the plugin a name that isn't [its marketplace's new one](#when-a-marketplace-renames-a-plugin). The banner has the reason and the time of the next check. | Wait for the next check, or select **Refresh**. If the plugin has another name, remove it and install it again. |
| **Not updating**, and the page says you no longer have access                  | You can no longer read the private repository the plugin comes from. For a global plugin, DAIV can no longer read it. It also reads so when the repository was deleted.                                                                                                         | Get access back, and DAIV updates the plugin at its next check. If the repository is gone, remove the plugin.   |
| **Not updating**, and the page says the source leads to a different repository | Another repository is now at the address the plugin comes from. DAIV does not check the plugin again.                                                                                                                                                                           | Remove the plugin, then install it from the right URL.                                                          |

A plugin installed from a marketplace can also stop for these reasons. It updates again at the first check after the cause is gone:

| The list reads     | What the page says                                                                                                                                                           | What to do                                                                                                                         |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| **Refresh failed** | The marketplace couldn't refresh.                                                                                                                                            | Open the marketplace and [mend what its page says](#refresh-a-marketplace).                                                        |
| **Refresh failed** | The plugin's `plugin.json` and its marketplace entry both list parts, its path leads outside the marketplace's repository, or its archive doesn't match the entry's SHA-256. | Ask the marketplace's author to correct the entry.                                                                                 |
| **Not updating**   | The marketplace stopped updating.                                                                                                                                            | Open the marketplace, which says why.                                                                                              |
| **Not updating**   | The marketplace gets the plugin from a different repository, or from an archive on a different host.                                                                         | Updates resume if the entry goes back. To follow it to its new place, remove the plugin and install it from the marketplace again. |
| **Not updating**   | The marketplace no longer lists the plugin.                                                                                                                                  | Keep the plugin as it is, or remove it. Updates resume if the marketplace lists it again.                                          |
| **Not updating**   | The marketplace renamed the plugin, but another global plugin has the new name.                                                                                              | Remove the other plugin. The rename goes through at the next check, or when an admin approves the update that waits.               |
| **Not updating**   | The marketplace renamed the plugin to one it doesn't list.                                                                                                                   | Ask the marketplace's author to correct `renames`.                                                                                 |
| **Not updating**   | DAIV can't use the marketplace's entry, for one of the reasons a plugin [can't be installed](#find-a-plugin-in-a-marketplace).                                               | Ask the marketplace's author to correct the entry.                                                                                 |
| **Not updating**   | The marketplace was removed.                                                                                                                                                 | Select **Add the marketplace again**.                                                                                              |

### What the list shows

In **Settings → Plugins**, a plugin that needs its owner shows that in place of its status, and counts under **need attention** at the top. When several apply, the list shows the first of these:

1. **Shadowed by global** and the plugin's name: [a global plugin has the same name](#when-a-global-and-a-personal-plugin-share-a-name). This one counts under the plugin's status.
1. **Needs a value**: the plugin, or an update that waits, has a required option without a value.
1. **Update waiting**: an update waits for approval.
1. **Refresh failed**: the last check failed.
1. **Not updating**: DAIV stopped updating the plugin.

Everyone else who sees the plugin sees its status only.

## Enter a plugin's options

A plugin declares the values it needs, such as an access token or a region, as `userConfig` options. The person who installs it enters them in the review, and only the plugin's owner can change them afterwards. For a global plugin, that is any admin.

1. In **Settings → Plugins**, open the plugin.
1. Under **Options**, enter the values. An option that takes a list takes one entry per line, and an option for a file or a directory takes its path as text.
1. Select **Save changes**. Runs that start from then on use the values.

An option you leave empty takes its default. The field shows that default, unless the option is `sensitive`. A plugin with an empty required option that has no default reads **Needs a value** in its owner's list.

How DAIV treats a value depends on whether the plugin marks the option `sensitive`:

|                                             | Sensitive option                    | Any other option                       |
| ------------------------------------------- | ----------------------------------- | -------------------------------------- |
| In the plugin's skills, commands and agents | A placeholder that names the option | The value                              |
| In a request to the plugin's MCP servers    | The value                           | The value                              |
| In the plugin's hooks                       | Nothing                             | The value                              |
| On the plugin's page                        | **keep existing**, never the value  | The value, for the plugin's owner only |

DAIV encrypts every value at rest, and in what the plugin's MCP servers return, it replaces a sensitive value of six characters or more with `${user_config.<option>}`. To replace a stored sensitive value, enter another one. An empty field keeps the one you have.

## Use a plugin's skills and commands

DAIV loads the global plugins that are [on](#choose-when-a-plugin-loads), and your own in the runs that act for you. A run that acts for someone else, or for a service account, does not load your personal plugins, even in a session you started.

Each skill and command has its plugin's name in front, such as `hookify:list`. A command in a subdirectory has the directory too: `commands/db/migrate.md` in the plugin `acme` is `acme:db:migrate`.

- **To start one yourself**, type `/` in the chat box and pick it from the list. The plugins that are on come after DAIV's own commands and skills, and typing `/hookify:` shows that plugin's. The list leaves out one that sets `user-invocable: false`.
- **To let the agent choose**, describe the task. The agent sees the name and description of each skill and command, except one that sets `disable-model-invocation: true`: it starts that one only when you name it.

What you type after the name fills `$ARGUMENTS`, and each word of it fills a numbered placeholder. As in Claude Code, counting starts at 0: `$0` and `$ARGUMENTS[0]` are the first word. DAIV's other skills count from 1. DAIV does not fill the named placeholders a skill declares in its `arguments` frontmatter.

DAIV also fills these variables in the text:

| Variable                  | Value                                                                                                                                                                                          |
| ------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `${CLAUDE_PLUGIN_ROOT}`   | The plugin's directory in the run, `/workspace/plugins/<plugin>`.                                                                                                                              |
| `${user_config.<option>}` | [The option's value](#enter-a-plugins-options), or its default, each of at most 16,384 characters. Nothing when it has neither. For an option marked `sensitive`, a placeholder that names it. |

Every other variable stays as written, `${CLAUDE_PLUGIN_DATA}` included. DAIV does not run a command written as `` !`command` `` and does not insert a file written as `@path`: the agent reads both as text.

When a plugin's skill and a repository's skill have the same full name, the plugin's applies.

### Read a plugin's skill

Each skill and command of an installed plugin has a page of its own, which shows the version of the plugin that runs load. A plugin's skills are not on the **Skills** page.

Everyone can read a global plugin's skills

Every signed-in user can read all the files in the folder of a global plugin's skill, even when the plugin comes from a private repository they have no access to. Admins can read those of every member's plugin.

1. In **Settings → Plugins**, select the plugin.
1. On the **Skills** or **Commands** tab, select the skill or command.

The page starts with the facts that apply to you:

- **Run it**: the command that runs it, with **Copy**. It's left out when typing the command would not run it for you.
- **Loads in**: whose runs load it, or **No runs**, with the reason above the facts.
- **Plugin**: the plugin it comes from, and its version.
- **Model**: what it runs on, for whoever can [change it](#set-the-model-of-a-plugins-skill).
- **Used**: how often your runs used it in the last 30 days, when the plugin is your own. Admins have [the **Usage** tab](#see-how-a-plugins-skill-is-used) instead.

**What it does** follows, with **Who can start it** when the agent or the `/` list doesn't offer it. **Files** then shows the skill's folder with `SKILL.md` open, [as on the page of any other skill](https://docs.daivagent.com/dev/customization/agent-skills/#read-what-a-skill-does). A command shows its one file, or its text when that is in `plugin.json` or in its marketplace's `marketplace.json`. The page shows only the size of a file over 1 MB, and it folds the folders of a skill with more than 50 files. Files elsewhere in the plugin are not shown, and nothing can be downloaded.

### Set the model of a plugin's skill

A plugin's skill or command runs on the run's model unless a model is set for it. DAIV ignores a model named in the skill's own file. You can set a model, a thinking level or both for the skills of your own plugins. An admin can do it for every plugin's.

1. [Open the page of the skill or command](#read-a-plugins-skill).
1. Under **Model**, open the picker.
1. Pick the model and the **Effort**, and close the picker.

DAIV says **Model saved.**, and the runs that start from then on use it. To go back, pick the first option: **Use the run’s model**, or **Use the site’s model** when `DAIV_AGENT_SKILL_MODELS` has an entry for the skill's full name.

The model set on the page comes before an entry for the skill's full name in `.daiv.yml` or in `DAIV_AGENT_SKILL_MODELS`. [Skill and subagent models](https://docs.daivagent.com/dev/customization/repository-config/#skill-and-subagent-models) gives the whole order. The choice belongs to this one plugin: a plugin of the same name that someone else installed doesn't take it. It stays when the plugin updates, as long as the new version has the skill, and is deleted when you remove the plugin.

The plugin's page shows the chosen model beside each skill and command, to whoever can change it.

### See how a plugin's skill is used

On the plugin's page, each skill and command shows how many times it was used in the last 30 days: to you on your own plugins, and to admins on every plugin. For admins, its page also has a **Usage** tab with [the same figures as any other skill's](https://docs.daivagent.com/dev/customization/agent-skills/#see-how-a-skill-is-used). On a personal plugin, the tab leaves out the people, since only its owner's runs load it.

Uses are counted for each plugin apart, so two people's plugins of the same name don't share a count. A use recorded without its plugin counts for none. When there is one since the install, the last total says from which date it counts, instead of **since it was added**.

### The plugin's files in a run

The agent reads the plugin's files at `/workspace/plugins/<plugin>/`, scripts and references included, and its file tools can't change them. In a run with a [sandbox](https://docs.daivagent.com/dev/features/sandbox/index.md), a command can run the plugin's scripts. A change a command makes to those files lasts until the session's next run, which restores them. A run without a sandbox reads the files but has no shell to run them.

The sandbox image needs `tar`, `gzip`, `find` and `head`. When DAIV can't put a plugin in a run, the run goes on without it, the agent is told which plugin is missing, and DAIV logs the reason at ERROR.

## Use a plugin's agents

A plugin's agents are [subagents](https://docs.daivagent.com/dev/features/subagents/index.md) that the main agent can hand work to, in the runs that load the plugin. Each has its plugin's name in front, such as `hookify:checker`. An agent in a subdirectory has the directory too: `agents/review/style.md` in the plugin `acme` is `acme:review:style`. The [`/agents`](https://docs.daivagent.com/dev/features/slash-commands/#agents) command lists them with the other subagents.

The main agent picks one from its description. To have a certain one do the work, name it in your message, such as "Use `hookify:checker` to check the rules".

DAIV fills [the same variables](#use-a-plugins-skills-and-commands) in an agent's text as in a skill's. From its frontmatter, DAIV uses `name`, `description`, `model`, `tools` and `disallowedTools`, and ignores every other field, such as `skills`, `effort`, `maxTurns`, `memory`, `background` and `isolation`.

To see what each agent runs on and which tools it can use, open the plugin's page, then its **Agents** tab. The tab goes by the site's settings, so a repository that sets its own models can differ.

### The model an agent runs on

| `model` in the agent's file               | The model in DAIV                                                                          |
| ----------------------------------------- | ------------------------------------------------------------------------------------------ |
| `sonnet`                                  | The model `daiv` runs on: the repository's `models.agent` model, else the site's           |
| `opus` or `fable`                         | The site's `daiv-max` model                                                                |
| `haiku`                                   | The [explore subagent's](https://docs.daivagent.com/dev/features/subagents/#explore) model |
| `inherit`, a full model id, or no `model` | The run's model                                                                            |

An operator can choose another model for one agent, by its full name: see [Subagent model precedence](https://docs.daivagent.com/dev/features/subagents/#subagent-model-precedence). When DAIV can't use the model, the agent runs on the run's model and DAIV logs the reason at ERROR.

### The tools an agent gets

An agent whose file lists `tools` gets only the DAIV tools those names stand for. Without `tools`, or with `*` in it, the agent gets the tools of the [general-purpose subagent](https://docs.daivagent.com/dev/features/subagents/#general-purpose). DAIV then takes away what `disallowedTools` names, even when `tools` names it too.

| Claude Code tool                        | DAIV tools                         |
| --------------------------------------- | ---------------------------------- |
| `Read`                                  | `read_file` and `ls`               |
| `Write`                                 | `write_file`                       |
| `Edit`, `MultiEdit`                     | `edit_file`                        |
| `Glob`                                  | `glob`                             |
| `Grep`                                  | `grep`                             |
| `Bash`                                  | `bash`                             |
| `WebSearch`                             | `web_search`                       |
| `WebFetch`                              | `web_fetch`                        |
| `TodoWrite`                             | `write_todos`                      |
| `mcp__plugin_<plugin>_<server>__<tool>` | That tool of a plugin's MCP server |
| `mcp__plugin_<plugin>_<server>__*`      | Every tool of that server          |

Any other name in `tools` stands for no tool, such as `Agent`, `Task`, `Skill`, `LSP` or a rule like `Bash(git *)`, and the agent runs without it. The **Agents** tab strikes it through and marks it **Not in DAIV**.

In `disallowedTools`, a rule like `Bash(rm *)` takes away the whole tool, because DAIV does not check single commands. `mcp__plugin_<plugin>_<server>` takes away every tool of that server, and `mcp__*` every MCP tool. A name that stands for no DAIV tool takes nothing away, and the **Agents** tab marks it the same way.

An agent never gets a tool the run does not have: no `bash` without a [sandbox](https://docs.daivagent.com/dev/features/sandbox/index.md), and no tool of an MCP server that is off.

## Use a plugin's MCP servers

DAIV loads the plugin's MCP servers of the types `http`, `streamable-http` and `sse`, in the runs that load the plugin. DAIV's worker opens the connections, not the sandbox. The agent sees each tool under the name Claude Code gives it, `mcp__plugin_<plugin>_<server>__<tool>`, such as `mcp__plugin_devkit_docs__search`. DAIV leaves out a tool whose full name is longer than 64 characters and logs it at WARNING.

Each server has a status of its own, which works like [the plugin's](#choose-when-a-plugin-loads) while the plugin is on. A server is **Active** when you install its plugin. To change it:

1. In **Settings → Plugins**, open the plugin, then its **MCP servers** tab.
1. Pick the server's status.
1. Select **Save changes**.

DAIV fills `${CLAUDE_PLUGIN_ROOT}` and `${user_config.<option>}` in a server's URL and headers when it connects, sensitive values included. It fills nothing from its own environment.

The server's host must resolve, and only to public addresses or to the [internal networks](https://docs.daivagent.com/dev/reference/env-variables/#internal-networks) an admin allows, for a global plugin too. DAIV checks it again each time it connects.

A server reads **Can’t load** in the **Tools** menu and on the plugin's page when it uses an option without a value, when the options don't make a valid URL or header, or lead to another host than the one the plugin names, or when DAIV can't connect to its host's address. The plugin's page and the server's own page tell the plugin's owner which. A run goes on without that server, with the rest of the plugin. The run's [**Setup** list](https://docs.daivagent.com/dev/features/sessions/#chat-workspace) names the server, and DAIV logs the reason at WARNING.

The servers also appear on the [**MCP servers** page](https://docs.daivagent.com/dev/customization/mcp-tools/#plugin-servers), read-only.

## Use a plugin's hooks

A hook is a command that a plugin runs when something happens in a session. DAIV runs the hooks for four events, in the runs that load the plugin:

- **`SessionStart`** hooks give the agent what they print when a session starts. This is how a plugin such as `superpowers` tells the agent how to work before it starts.
- **`UserPromptSubmit`** hooks run for each message, before the agent reads it. They add context to the message, or [block it](#when-a-hook-blocks-a-message).
- **`PreToolUse`** hooks run before the agent, or one of its subagents, uses a tool. They [block the call, change its input or add context to its result](#when-hooks-check-a-tool-call).
- **`PostToolUse`** hooks run after a tool call that succeeded. They [comment on the result, replace it or end the turn](#when-hooks-read-a-tools-result).

All four work in every kind of session, also where nobody watches the run: chats, issues, merge requests, schedules and the jobs API.

There is nothing to switch on. To see a plugin's hooks and their commands, open its page, then the **Hooks** tab.

### When a session's hooks run

DAIV compares a hook's `matcher` with the reason the session starts:

| Reason    | When the hook runs                                                                                 |
| --------- | -------------------------------------------------------------------------------------------------- |
| `startup` | In the first run of the session that has the plugin on                                             |
| `clear`   | In the first run after [`/clear`](https://docs.daivagent.com/dev/features/slash-commands/index.md) |
| `compact` | After DAIV has summarized a long conversation, before the agent goes on                            |

A hook runs once for each. A run that a built-in slash command answers starts no hook. When you [stop a chat run](https://docs.daivagent.com/dev/features/sessions/#chat-workspace) before DAIV answers, DAIV takes the hooks' text back with your message, and those hooks run again with your next one. They also run again after a hook [blocks the message](#when-a-hook-blocks-a-message) they ran with. When the sandbox stays busy for a minute or refuses to start these hooks, the run goes on, DAIV logs it at ERROR, and the session's next run tries again.

The text goes to the agent with the message it belongs to, under the plugin's name, and stays in every later request of the session. The session page, the APIs and the repository's memory don't show it. A run without the plugin, such as another person's, does not get it. The text is there again when a run has the plugin again.

### When a message's hooks run

The `UserPromptSubmit` hooks run once per run, after the `SessionStart` hooks that are due. They have no matcher: DAIV ignores one the plugin sets. A run that a built-in slash command answers starts none.

A hook reads the message without the lines in which DAIV says who sent it. When one run takes several messages, or an earlier run stopped before its message was checked, it reads them all, with a blank line between. When DAIV words the request itself, such as to fix a failed pipeline, it reads DAIV's words. It doesn't read the title and description of an issue, or DAIV's own summary of what happened since the session's last run, which quotes comments that aren't addressed to DAIV. Those go to the agent unchecked.

What a hook prints goes to the agent as the text of a `SessionStart` hook does.

### When a hook blocks a message

A hook blocks a message when it ends with exit code 2, or prints JSON with `"decision": "block"`. The run then ends before the agent starts, and it counts as **Done**. DAIV replies where the run answers, with the plugin's name and up to 500 characters of the hook's reason in a code block:

- With `"decision": "block"`, the reason is the `reason` in the hook's JSON.
- With exit code 2 and no such reason, it is what the hook printed to standard error, or else any `reason` in its JSON.

When the hook read several messages, it blocks them all. No later run gives the agent a blocked message or the reply, and the repository's memory leaves both out. They stay in these places:

- The session page shows both.
- On GitLab or GitHub, the message stays where someone wrote it. The agent can still find it there with its platform tools.
- DAIV writes the session's title from the message and reads the message to [classify the finished run](https://docs.daivagent.com/dev/features/notifications/#what-produces-a-notification). Both use a model.

If the message holds a secret, revoke the secret and delete the message from the platform.

When a hook blocks a message anywhere but in a chat, DAIV [sends the plugin's owner a notice](https://docs.daivagent.com/dev/features/notifications/#what-produces-a-notification), at most one a day for each plugin.

A hook ends the turn instead when it prints `"continue": false`. DAIV replies with the plugin's name and the `stopReason`, and the agent doesn't start. The message isn't blocked: later runs read it. A run without the plugin reads only that a plugin's hook ended the turn, not the reason. When one hook blocks the message and another ends the turn, the message is blocked.

When the sandbox stays busy for a minute or refuses to start these hooks, nothing could check the message. The run ends as **Failed**, DAIV asks for the message again, and the agent never reads the unchecked one.

### When hooks check a tool call

DAIV compares the `matcher` of a `PreToolUse` or `PostToolUse` hook with the name Claude Code gives the tool:

| DAIV's tool                                         | Name for the matcher    |
| --------------------------------------------------- | ----------------------- |
| `bash`                                              | `Bash`                  |
| `read_file`, `write_file`, `edit_file`              | `Read`, `Write`, `Edit` |
| `ls`, `glob`, `grep`                                | `LS`, `Glob`, `Grep`    |
| `web_search`, `web_fetch`                           | `WebSearch`, `WebFetch` |
| `write_todos`                                       | `TodoWrite`             |
| `skill`                                             | `Skill`                 |
| `task`                                              | `Agent` or `Task`       |
| `ask_user_question`                                 | `AskUserQuestion`       |
| Any other, such as `gitlab` or an MCP server's tool | The same as in DAIV     |

A hook's `if` narrows this with one permission rule, such as `Bash(git push *)` or `Edit(src/**)`. When DAIV can't tell whether the rule fits a call, the hook runs. The rule goes by what the call says: `Bash(rm *)` doesn't fit `/bin/rm x` or `bash -c 'rm x'`, as in Claude Code, and a path rule doesn't fit a symbolic link to the path. In a [multi-repository session](https://docs.daivagent.com/dev/features/jobs-api/#multi-repository-sessions), a relative path rule fits at any depth in the repositories other than the main one. A skill or command you start with `/<skill>` is a call to the `skill` tool, so it runs the hooks for `Skill`.

A hook answers with an exit code or with JSON, as in Claude Code:

- **Block the call**: exit code 2, `"permissionDecision": "deny"` or `"decision": "block"`. The tool doesn't run, and the agent reads the reason.
- **Ask a person**: `"ask"` and `"defer"` block the call too, because DAIV can't collect an approval.
- **Change the input**: `updatedInput` replaces the whole input of a call to `bash`, `read_file`, `ls`, `write_file`, `edit_file`, `glob` or `grep`. The agent reads that the plugin changed it, and the session's page keeps showing the call as the agent wrote it. For any other tool, or when any hook gives an input the tool can't take, the call is blocked. When several hooks change the input, the last one counts. The hooks have all checked the agent's own input, so none checks the new one.
- **Add context**: the agent reads `additionalContext` beside the tool's result. Other text the hook prints isn't passed on.
- **End the turn**: `"continue": false` lets the call finish, unless a hook blocks it. DAIV then replies with the plugin's name and the `stopReason`, and publishes the work as after any turn. In a subagent, only the subagent ends, and the main agent reads why.

When hooks disagree, a block wins, then `"defer"`, then `"ask"`, then `"allow"`.

Only runs with the plugin give the agent the plugin's name, the reason and the added context. Another person's run reads that a plugin's hook blocked the call, not which one or why.

When the sandbox stays busy for a minute or refuses to start these hooks, the call doesn't run, and the agent is told to try again.

Warning

A hook is not a security boundary. The agent's commands run in the same sandbox and can change the hook's files. A hook that answers `"allow"` or changes an input doesn't lift DAIV's own limits, such as the [command policy](https://docs.daivagent.com/dev/features/sandbox/#command-policy).

### When hooks read a tool's result

A `PostToolUse` hook runs once after each call that succeeded, of the agent or of a subagent. Its `matcher` and `if` work as for [`PreToolUse`](#when-hooks-check-a-tool-call), by the input the tool ran with. It doesn't run after a call that failed, that a hook blocked or that DAIV refused. A `bash` command that ends with an exit code other than 0 is a failed call.

A hook answers with an exit code or with JSON, as in Claude Code:

- **Comment on the result**: the agent reads the `reason` of `"decision": "block"`, the `additionalContext`, or what a hook that ends with exit code 2 printed to standard error. It reads them beside the result, with the plugin's name. Other text the hook prints isn't passed on.
- **Replace the result**: `updatedToolOutput` takes the place of the result. For an MCP server's tool, `updatedMCPToolOutput` does the same when `updatedToolOutput` isn't set. When several hooks replace the result, the last one counts.
- **End the turn**: `"continue": false` works as for `PreToolUse`. The call's result stays.

DAIV uses a replacement whatever its shape: text stays text, and what doesn't have the shape of the tool's own result becomes JSON. The agent, the session page, the repository's memory and later runs get the replacement only, without the images or files of the tool's own result. The session page shows a call's result once its hooks are done.

Know these limits before you use a hook to hide something:

- The call has already happened. A replaced result doesn't undo a command, a request or a file the tool wrote. Output that the agent asked `gitlab` or `gh` to write to a file, and files DAIV saved from an MCP server's result, also stay in the sandbox, where the agent can still read them.
- The replacement stays for everyone in the session, also in runs without the plugin. Every run's agent reads that a plugin's hook replaced the result, but not which one.
- A [trace](https://docs.daivagent.com/dev/reference/monitoring/#trace-runs-with-langsmith) keeps the tool's own result.
- When the hook fails or can't start, the agent and the session page get the tool's own result. A hook whose JSON passes 64 KB has failed.
- The result of a question the agent asked with `ask_user_question` isn't replaced. The hook's comments on it still count.

Only runs with the plugin give the agent the plugin's name and comments. The repository's memory leaves out a result that a hook of your own plugin replaced, and reads one that a global plugin replaced.

### What a hook gets

Every hook runs in the run's [sandbox](https://docs.daivagent.com/dev/features/sandbox/index.md), in `/workspace/repo`, with the network access of its environment. A hook without `args` runs as a shell command, with `sh`. A hook with `args` starts the program directly, after DAIV has filled `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_PLUGIN_DATA}`, `${CLAUDE_PROJECT_DIR}` and `${user_config.<option>}` in its command and arguments.

| Variable                        | Value                                                                                                                                                            |
| ------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CLAUDE_PLUGIN_ROOT`            | The plugin's directory in the run, `/workspace/plugins/<plugin>`                                                                                                 |
| `CLAUDE_PROJECT_DIR`            | `/workspace/repo`                                                                                                                                                |
| `CLAUDE_PLUGIN_DATA`            | A folder where the plugin's hooks can keep files. It lasts as long as the session's sandbox, and is emptied when a run acts for another person than the last one |
| `CLAUDE_PLUGIN_OPTION_<OPTION>` | The value of [an option](#enter-a-plugins-options), its name in capitals. Not set for a `sensitive` option, or for one without a value                           |
| `CLAUDE_CODE_REMOTE`            | `true`                                                                                                                                                           |

On its standard input, a hook gets a JSON object with `session_id`, `cwd`, `hook_event_name`, `permission_mode`, which is always `default`, and `transcript_path`, which is always empty. A `SessionStart` hook also gets the `source`, a `UserPromptSubmit` hook the `prompt`, and a `PreToolUse` or `PostToolUse` hook the `tool_name`, `tool_input` and `tool_use_id`, with `agent_id` and `agent_type` when a subagent makes the call. The `tool_input` has the fields of Claude Code's tool, such as a `timeout` in milliseconds, and an MCP tool's own. No field names the person.

A `PostToolUse` hook also gets the `tool_response`:

| Tool      | `tool_response`                                                                                                      |
| --------- | -------------------------------------------------------------------------------------------------------------------- |
| `Bash`    | An object with `stdout`, `stderr`, `interrupted` and `isImage`. `stdout` holds all the output, and `stderr` is empty |
| `Write`   | An object with `filePath` and `type`, which is always `create`                                                       |
| `Edit`    | An object with `filePath`, `oldString`, `newString` and `replaceAll`                                                 |
| Any other | The result's text, without its images or files                                                                       |

DAIV cuts each text in it at 100,000 characters.

A hook can change its sandbox, so DAIV keeps a session's sandbox only while the runs have every plugin whose hooks may have run in it. A run without one of them, because it acts for someone else or the plugin was switched off or removed, starts a new sandbox. The new sandbox starts from the repository, so anything installed in the old one, and anything a stopped turn left uncommitted, is lost.

The sandbox image needs `setsid`, `mkfifo` and `base64`, which the common base images have.

### What a hook may take and print

DAIV runs the hooks of all plugins for one event at the same time, and the agent waits for them. Hooks for tool calls the agent makes at the same time run one call after the other.

- A `SessionStart` hook has 60 seconds, or the `timeout` it sets, up to 180 seconds.
- A `UserPromptSubmit` hook has 30 seconds, or the shorter `timeout` it sets.
- A `PreToolUse` or `PostToolUse` hook has 25 seconds, or the shorter `timeout` it sets.
- The agent gets at most 10,000 characters from one hook, and 30,000 from all hooks of one event together. A text that was cut says so.
- DAIV reads the first 64 KB a hook prints. A `UserPromptSubmit`, `PreToolUse` or `PostToolUse` hook whose JSON is longer has failed.
- A plugin can have 50 hooks. DAIV skips the rest.

An operator lowers these limits, or turns every hook off, with the [`PLUGINS_` variables](https://docs.daivagent.com/dev/reference/env-variables/#plugins).

A hook that takes too long, prints JSON that isn't valid, or ends with an exit code other than 0 or 2 has failed. So has a `UserPromptSubmit` hook that ends with exit code 2 because its script is missing. The run or the call goes on without the hook's answer, and DAIV logs the plugin's id and the reason at WARNING, never what the hook printed.

A `UserPromptSubmit` hook that sets `"onFailure": "block"` blocks the message when it fails, and DAIV's reply says that the hook failed. A `PreToolUse` hook that sets it blocks the call, and the agent reads that the hook failed. After a `PostToolUse` hook that sets it, the call's result stays, and the agent reads beside it that the hook failed.

When a hook takes too long three times in a row, the rest of the run doesn't ask it again, unless it sets `"onFailure": "block"`. The calls a `PreToolUse` hook checks then run unchecked by it, and the results a `PostToolUse` hook replaces stay as they are.

### When hooks don't run

The run's [**Setup** list](https://docs.daivagent.com/dev/features/sessions/#chat-workspace) names the plugins with hooks that did not run, for one of these reasons:

- The run has no sandbox.
- DAIV could not put the plugin in the sandbox.
- An operator turned hooks off with `PLUGINS_HOOKS_ENABLED`. The agent then doesn't get the text of earlier hooks either.
- A hook [took too long three times in a row](#what-a-hook-may-take-and-print). The list then gains the plugin during the run, and the plugin's other hooks still run.

### How hooks differ from Claude Code

- DAIV runs hooks for `SessionStart`, `UserPromptSubmit`, `PreToolUse` and `PostToolUse` only. A session never starts for the reason `resume` or `fork`.
- The [time limits](#what-a-hook-may-take-and-print) are DAIV's own.
- `UserPromptSubmit` hooks run once per run, also when the run takes several messages, and not for built-in slash commands.
- `PreToolUse` hooks can change the input of the sandbox's tools only, and `"ask"` and `"defer"` block the call.
- `PostToolUse` hooks don't get `duration_ms` or `mcp_server`. A replacement in another shape than the tool's own result is used too.
- `CLAUDE_PLUGIN_DATA` goes with the session's sandbox.
- `CLAUDE_ENV_FILE` is not set, so a hook can't set variables for later commands.
- DAIV ignores the messages a hook has for people, such as `systemMessage`. From a `SessionStart` hook's JSON it reads only `additionalContext`.
- The hooks an entry of a marketplace lists run besides the plugin's own, also for the same event.

## Parts DAIV does not load

DAIV lists these parts under **Skipped** and installs the rest of the plugin:

- Hooks for any event but `SessionStart`, `UserPromptSubmit`, `PreToolUse` and `PostToolUse`, and hooks of any type but `command`
- A `SessionStart` or `UserPromptSubmit` hook that sets `if`
- A hook that sets `async` or a `shell` other than Bash, whose shell command names an option as `${user_config.<option>}`, or whose arguments use a `sensitive` option
- A `SessionStart`, `PreToolUse` or `PostToolUse` hook whose `matcher` is not a valid pattern, is longer than 1,000 characters, repeats a part a set number of times, such as `a{3}`, or puts a `+` after more than four groups, such as `(a|b)+`. A pattern in verbose mode, `(?x)`, can hold no `{` and at most four `+`
- Hooks in the frontmatter of a skill, a command or an agent
- MCP servers of any type but `http`, `streamable-http` and `sse`, such as the ones that run a command
- An MCP server that sets `headersHelper`, that uses a variable other than `${CLAUDE_PLUGIN_ROOT}` and the plugin's own options, or whose URL names `localhost` or an address that is neither public nor in an allowed internal network
- LSP servers
- Output styles, themes and workflows
- Monitors and channels
- The `bin/` directory
- A skill, command or agent whose frontmatter is not valid or is larger than 64 KB, or whose name Claude Code does not allow
- An agent with no `description`, or whose `tools` or `disallowedTools` is neither text nor a list of names
- A command with the same name as a skill, and the second of two parts of one kind that share a name

## Why DAIV refuses a plugin

A refusal appears above **Fetch plugin**, with what you entered kept in the form.

| Message                                                                                | What to do                                                                                                                                                                                                                                                                                                                                                                     |
| -------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Use a git repository URL, or an https archive with its SHA-256.**                    | Enter an https URL, or an ssh URL on the connected platform's host. DAIV does not fetch from other hosts over ssh, `git://` or `http://`. The same message appears for a branch, tag or commit that starts with `-`, for a subdirectory that leaves the repository, and for a download that is neither a tar nor a zip file.                                                   |
| **Remove the user name and password.**                                                 | Take the credentials out of the URL. DAIV uses its own access to the connected platform.                                                                                                                                                                                                                                                                                       |
| **DAIV couldn't fetch with its access to…**                                            | Ask an admin. DAIV can't create a token for the repository, or the platform refuses it or does not answer. DAIV logs the reason at ERROR.                                                                                                                                                                                                                                      |
| **DAIV is still fetching another plugin or marketplace for you.**                      | Wait for that fetch to end, then try again.                                                                                                                                                                                                                                                                                                                                    |
| **The archive's SHA-256 doesn't match the one you gave.**                              | Check that the SHA-256 is of the file at that URL. If it is, the file changed since.                                                                                                                                                                                                                                                                                           |
| **Not found.**                                                                         | Check the URL and the branch, tag or commit. DAIV also gives this answer for a private repository that you can't read or [DAIV does not work on](#which-repositories-daiv-can-fetch), for a git server that redirects to another URL than the same one with `.git` added, and for a host on an internal network that the site does not allow, except the connected platform's. |
| **It's larger than…**                                                                  | The plugin holds more bytes or files than the site allows, or declares more parts than it allows files. Only the subdirectory you enter counts.                                                                                                                                                                                                                                |
| **The fetch took longer than…**                                                        | Try again, or ask an admin to raise the limit.                                                                                                                                                                                                                                                                                                                                 |
| **It holds a link, a special file, or a path that leads outside the plugin's folder.** | Ask the plugin's author to fix it. A git submodule inside the plugin is refused too.                                                                                                                                                                                                                                                                                           |
| **Its plugin.json isn't valid.**                                                       | The message names the first problem. When it says no plugin was found, check the subdirectory.                                                                                                                                                                                                                                                                                 |
| **You already have a plugin named…**                                                   | Remove the one you have, then install the other.                                                                                                                                                                                                                                                                                                                               |
| **You have…, the most allowed.**                                                       | Remove a plugin first.                                                                                                                                                                                                                                                                                                                                                         |
| **A global plugin named… is already installed.**                                       | Remove the global plugin, then install the other, or install yours for yourself only.                                                                                                                                                                                                                                                                                          |
| **The instance has… global plugins, the most allowed.**                                | Remove a global plugin first.                                                                                                                                                                                                                                                                                                                                                  |
| **This review expired.**                                                               | Fetch the plugin again. DAIV also gives this answer when the reviewed commit is gone from the repository, or you can no longer read the repository.                                                                                                                                                                                                                            |

An operator sets the limits on size, files, time and number of plugins with the `PLUGINS_` variables in [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#plugins).

## Remove a plugin

Warning

Removing a plugin deletes it from DAIV, its stored files included unless someone else has installed the same ones. To have it again, you install it again.

1. In **Settings → Plugins**, open the plugin's menu and select **Remove**. The plugin's page has the same menu.
1. In the dialog, select **Remove**.

Its option values, and the models set for its skills and commands, are deleted with it. Its skills and commands are gone from the `/` list of any page opened next, and, with its agents and MCP servers, from the next run that would load it. A run that is already going keeps it. You can then install a plugin of the same name.

## See also

- [Agent skills](https://docs.daivagent.com/dev/customization/agent-skills/index.md): write the skills DAIV loads from a repository or for the whole site.
- [MCP tools](https://docs.daivagent.com/dev/customization/mcp-tools/index.md): connect the agent to external services.
