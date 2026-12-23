---
description: Install a Claude Code plugin from a public git repository, review what it adds before anything installs, and remove it.
---

# Plugins

A Claude Code plugin packages skills, commands and other parts in one directory of a git repository. DAIV reads the same format as Claude Code, so a plugin needs no file written for DAIV. Before a plugin installs, DAIV shows you what it adds, what DAIV skips, and about how many tokens its skills add to a request.

A plugin you install is personal: only you see it, and only you can remove it. Installing one records it on your **Plugins** page. DAIV does not load the skills or commands of an installed plugin in runs.

## Install a plugin

You need the https URL of a public git repository. DAIV sends no credential when it fetches a plugin.

1. In **Settings → Plugins**, select **Install plugin**.
2. In **Repository URL**, enter the repository's https URL, such as `https://git.example.com/team/plugins`.
3. If you want another version than the default branch's, enter it in **Branch, tag or commit**. A commit is its full 40-character SHA.
4. If the plugin is not at the repository's root, enter its directory in **Subdirectory**, such as `plugins/hookify`.
5. Select **Fetch plugin**. DAIV fetches the repository in the background and opens the review. **Cancel** stops the fetch.
6. Check what the plugin adds and skips, then select **Install**. The plugin's page opens.

DAIV runs nothing from the repository while it fetches it. It does not run hooks or git filters, and it stores a Git LFS file as its pointer.

## What the review shows

The review reads the plugin at one commit and stores nothing until you select **Install**:

- **Source** holds the repository URL, the branch, tag or commit you entered, the commit it named, and the subdirectory.
- **What it adds** lists each skill and command with its full name, such as `/hookify:list`. **Hidden from the model** marks one that sets `disable-model-invocation: true`, and **Not in the / list** marks one that sets `user-invocable: false`.
- The token line estimates what the names and descriptions of its skills and commands add to a request, at four characters per token. Parts hidden from the model do not count.
- **Skipped** lists each part DAIV does not load, with its path and the reason.

**Install** fetches the reviewed commit again and installs it only when its files are the ones the review showed, even when the branch has moved since. A review is valid for one hour by default.

The plugin's page then shows its version: the `version` in its `plugin.json`, or the first 12 characters of the commit when it has none.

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

| Message | What to do |
|---------|------------|
| **Use an https git repository URL.** | Enter an https URL. DAIV does not fetch plugins over ssh, `git://` or `http://`. The same message appears for a branch, tag or commit that starts with `-`, and for a subdirectory that leaves the repository. |
| **Remove the user name and password.** | Take the credentials out of the URL. |
| **Not found.** | Check the URL and the branch, tag or commit. DAIV also gives this answer for a private repository, for a server that redirects to another URL than the same one with `.git` added, and for a host on an internal network that the site does not allow. |
| **It's larger than…** | The plugin holds more bytes or files than the site allows, or declares more parts than it allows files. Only the subdirectory you enter counts. |
| **The fetch took longer than…** | Try again, or ask an admin to raise the limit. |
| **It holds a link, a special file, or a path that leads outside the plugin's folder.** | Ask the plugin's author to fix it. A git submodule inside the plugin is refused too. |
| **Its plugin.json isn't valid.** | The message names the first problem. When it says no plugin was found, check the subdirectory. |
| **You already have a plugin named…** | Remove the one you have, then install the other. |
| **You have…, the most allowed.** | Remove a plugin first. |
| **This review expired.** | Fetch the plugin again. DAIV also gives this answer when the reviewed commit is gone from the repository. |

An operator sets the limits on size, files, time and plugins per person with the `PLUGINS_` variables in [Environment variables](../reference/env-variables.md#plugins).

## Remove a plugin

!!! warning
    Removing a plugin deletes it from DAIV. To have it again, you install it again.

1. In **Settings → Plugins**, open the plugin's menu and select **Remove**. The plugin's page has the same menu.
2. In the dialog, select **Remove**.

You can then install a plugin of the same name.

## See also

- [Agent skills](agent-skills.md): write the skills DAIV loads from a repository or for the whole site.
- [MCP tools](mcp-tools.md): connect the agent to external services.
