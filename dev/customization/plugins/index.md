# Plugins

A Claude Code plugin packages skills, commands and other parts in one directory of a git repository or an archive. DAIV reads the same format as Claude Code, so a plugin needs no file written for DAIV. Before a plugin installs, DAIV shows you what it adds, what DAIV skips, and about how many tokens its skills add to a request.

A plugin is personal or global:

|                                      | Personal plugin                 | Global plugin          |
| ------------------------------------ | ------------------------------- | ---------------------- |
| Who installs it                      | Anyone, for themselves          | An admin, for everyone |
| Which runs can load it               | The runs that act for its owner | Every run              |
| Who sees it                          | Its owner and the admins        | Everyone               |
| Who can set its status and remove it | Its owner                       | Any admin              |

## Install a plugin

You need the URL of a git repository, or of [an https archive](#install-from-an-archive).

1. In **Settings → Plugins**, select **Install plugin**. The form opens on **Git repository**.
1. If you are an admin, under **Who it’s for**, select the first card to install it for yourself, or [**Everyone**](#install-a-plugin-for-everyone). A member's plugin is always their own, so the form does not ask.
1. In **Repository URL**, enter the repository's https URL, such as `https://git.example.com/team/plugins`. For a repository on the GitLab or GitHub instance DAIV is connected to, its ssh URL works too, such as `git@gitlab.example.com:team/plugins.git`.
1. If you want another version than the default branch's, enter it in **Branch, tag or commit**. A commit is its full 40-character SHA.
1. If the plugin is not at the repository's root, enter its directory in **Subdirectory**, such as `plugins/hookify`.
1. Select **Fetch plugin**. DAIV fetches the repository in the background and opens the review. **Cancel** stops the fetch. DAIV fetches one plugin at a time for each person.
1. Check what the plugin adds and skips. Under **When it loads**, keep **Active** or pick another [status](#choose-when-a-plugin-loads).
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

The admins hold global plugins together. Two global plugins can't have the same name, whichever admins install them, and any admin can set the status of one or remove it. A global plugin stays when the account of the admin who installed it is deleted.

### When a global and a personal plugin share a name

The global plugin applies and the personal one does not load, in runs, in the **Tools** menu and in the `/` list. This holds whatever the global plugin's status: while it is **Disabled**, neither loads. The personal plugin stays installed: its owner sees **Shadowed by global** and its name in the list, and can still remove it. It loads again, from its owner's next run, once an admin removes the global plugin.

The review says so before you install either one.

## See what members installed

For an admin, **Settings → Plugins** lists every member's personal plugins beside the global ones, with each plugin's owner. The owner filter above the list narrows it to one person's plugins.

An admin can open a member's plugin and read what it adds and where it comes from. Only its owner can set its status or remove it.

## What the review shows

The review reads the plugin at one commit, or one archive, and stores nothing until you select **Install**:

- **Source** holds the repository URL, the branch, tag or commit you entered, the commit it named, the subdirectory, and the platform repository when DAIV used its own access. For an archive, it holds the URL without its query, and the SHA-256.
- **What it adds** lists each skill and command with its full name, such as `/hookify:list`. **Hidden from the model** marks one that sets `disable-model-invocation: true`, and **Not in the / list** marks one that sets `user-invocable: false`.
- The token line estimates what the names and descriptions of its skills and commands add to a request, at four characters per token. Parts hidden from the model do not count.
- **Skipped** lists each part DAIV does not load, with its path and the reason.

**Install** fetches the reviewed commit or archive again and installs it only when its files are the ones the review showed, even when the branch has moved since. A review is valid for one hour by default.

The plugin's page then shows its version: the `version` in its `plugin.json`, or the first 12 characters of the commit or of the archive's SHA-256 when it has none.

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

**Turn all off** switches off every plugin and server. **Back to defaults** sets each switch back to its status. The `/` list follows your switches before you send.

What a switch affects depends on where you set it:

- **In a chat**, it applies from the session's next run, and stays until you change it. A message you send during a run applies its switches to the next one.
- **In a hand-off**, every session the hand-off starts keeps it.
- **In a schedule**, every run of the schedule uses it, those **Run now** starts included. When an admin selects **Run now** on a member's schedule, the run does not load that member's personal plugins.

The menu leaves out a **Disabled** plugin, a [shadowed](#when-a-global-and-a-personal-plugin-share-a-name) one, and one whose parts DAIV all skips. DAIV ignores a switch for a plugin that is gone. A session or a schedule keeps its switch for a plugin while that plugin is **Disabled**, and follows it again afterwards.

## Use a plugin's skills and commands

DAIV loads the global plugins that are [on](#choose-when-a-plugin-loads), and your own in the runs that act for you. A run that acts for someone else, or for a service account, does not load your personal plugins, even in a session you started.

Each skill and command has its plugin's name in front, such as `hookify:list`. A command in a subdirectory has the directory too: `commands/db/migrate.md` in the plugin `acme` is `acme:db:migrate`.

- **To start one yourself**, type `/` in the chat box and pick it from the list. The plugins that are on come after DAIV's own commands and skills, and typing `/hookify:` shows that plugin's. The list leaves out one that sets `user-invocable: false`.
- **To let the agent choose**, describe the task. The agent sees the name and description of each skill and command, except one that sets `disable-model-invocation: true`: it starts that one only when you name it.

What you type after the name fills `$ARGUMENTS`, and each word of it fills a numbered placeholder. As in Claude Code, counting starts at 0: `$0` and `$ARGUMENTS[0]` are the first word. DAIV's other skills count from 1. DAIV does not fill the named placeholders a skill declares in its `arguments` frontmatter.

DAIV also fills these variables in the text:

| Variable                  | Value                                                                                                                                                   |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `${CLAUDE_PLUGIN_ROOT}`   | The plugin's directory in the run, `/workspace/plugins/<plugin>`.                                                                                       |
| `${user_config.<option>}` | The option's `default`, of at most 16,384 characters, or nothing when it has none. For an option marked `sensitive`, a note that DAIV does not show it. |

Every other variable stays as written, `${CLAUDE_PLUGIN_DATA}` included. DAIV does not run a command written as `` !`command` `` and does not insert a file written as `@path`: the agent reads both as text.

When a plugin's skill and a repository's skill have the same full name, the plugin's applies.

### The plugin's files in a run

The agent reads the plugin's files at `/workspace/plugins/<plugin>/`, scripts and references included, and its file tools can't change them. In a run with a [sandbox](https://docs.daivagent.com/dev/features/sandbox/index.md), a command can run the plugin's scripts. A change a command makes to those files lasts until the session's next run, which restores them. A run without a sandbox reads the files but has no shell to run them.

The sandbox image needs `tar`, `gzip`, `find` and `head`. When DAIV can't put a plugin in a run, the run goes on without it, the agent is told which plugin is missing, and DAIV logs the reason at ERROR.

## Parts DAIV does not load

DAIV lists these parts under **Skipped** and installs the rest of the plugin:

- Agents
- Hooks
- MCP servers, of every transport
- LSP servers
- Output styles, themes and workflows
- Monitors and channels
- The `bin/` directory
- A skill, command or agent whose frontmatter is not valid or is larger than 64 KB, or whose name Claude Code does not allow
- A command with the same name as a skill, and the second of two parts of one kind that share a name

DAIV also refuses a plugin that declares a required `userConfig` option without a `default`, because it does not collect option values.

## Why DAIV refuses a plugin

A refusal appears above **Fetch plugin**, with what you entered kept in the form.

| Message                                                                                | What to do                                                                                                                                                                                                                                                                                                                                                                     |
| -------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Use a git repository URL, or an https archive with its SHA-256.**                    | Enter an https URL, or an ssh URL on the connected platform's host. DAIV does not fetch from other hosts over ssh, `git://` or `http://`. The same message appears for a branch, tag or commit that starts with `-`, for a subdirectory that leaves the repository, and for a download that is neither a tar nor a zip file.                                                   |
| **Remove the user name and password.**                                                 | Take the credentials out of the URL. DAIV uses its own access to the connected platform.                                                                                                                                                                                                                                                                                       |
| **DAIV couldn't fetch with its access to…**                                            | Ask an admin. DAIV can't create a token for the repository, or the platform refuses it or does not answer. DAIV logs the reason at ERROR.                                                                                                                                                                                                                                      |
| **DAIV is still fetching another plugin for you.**                                     | Wait for that fetch to end, then try again.                                                                                                                                                                                                                                                                                                                                    |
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

Its skills and commands are gone from the `/` list of any page opened next, and from the next run that would load it. A run that is already going keeps it. You can then install a plugin of the same name.

## See also

- [Agent skills](https://docs.daivagent.com/dev/customization/agent-skills/index.md): write the skills DAIV loads from a repository or for the whole site.
- [MCP tools](https://docs.daivagent.com/dev/customization/mcp-tools/index.md): connect the agent to external services.
