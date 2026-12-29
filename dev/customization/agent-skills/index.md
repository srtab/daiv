# Agent skills

Skills are modular capabilities that extend DAIV's agent with specialized knowledge and workflows. Each skill is a directory containing a `SKILL.md` file with instructions the agent follows when the skill is triggered.

DAIV ships with [built-in skills](https://docs.daivagent.com/dev/features/slash-commands/#built-in-skills). You can also write your own: for one repository, for everyone in all of them, or [for your own runs](#skills-for-your-own-runs).

## How skills work

Skills use a **progressive disclosure** pattern:

1. **At startup**, DAIV reads the `name` and `description` from each skill's YAML frontmatter (about 100 tokens per skill).
1. **When triggered**, DAIV reads the full `SKILL.md` content and follows its instructions.
1. **As needed**, the agent reads the supporting files bundled with the skill (scripts, templates, configs).

This keeps context usage minimal until a skill is needed.

## Directory structure

Skills can live in any of these directories at the repository root:

- `.agents/skills/`
- `.claude/skills/`
- `.cursor/skills/`

DAIV scans all three. When more than one holds a skill with the same name, `.agents/skills/` wins over `.claude/skills/`, which wins over `.cursor/skills/`.

```
my-repository/
├── .agents/
│   └── skills/
│       └── my-custom-skill/
│           ├── SKILL.md           # Required
│           └── scripts/
│               └── helper.py      # Optional supporting files
└── src/
```

DAIV does not copy built-in skills into your repository, and writes nothing to `.agents/skills/`. It loads them from its own global skills location (`/workspace/skills` inside the agent), a separate source next to the per-repository directories.

## Override priority

DAIV resolves a skill name in this order, highest priority first:

1. **Per-repository skills**, committed in the repository's `.agents/skills/`, `.claude/skills/` or `.cursor/skills/`.
1. **Custom global skills**, [mounted from the host or uploaded in the dashboard](#custom-global-skills).
1. **Built-in skills**, shipped with DAIV.
1. **Your own skills**, [uploaded for your own runs](#skills-for-your-own-runs).

A custom global skill overrides the built-in skill of the same name, and a per-repository skill overrides both. A skill of your own never overrides another: when a custom global or built-in skill has its name, yours doesn't load. A skill that is [disabled](#turn-a-skill-off-or-on) overrides nothing but your own. To override a built-in skill in one repository, commit a skill with the same name to that repository.

The skills and commands of [the plugins a run loads](https://docs.daivagent.com/dev/customization/plugins/#use-a-plugins-skills-and-commands) load last, under names that start with the plugin's, such as `hookify:list`, so they don't override the skills above. A plugin's skill applies over a repository skill only when that skill's own name is the same full name.

The agent's system prompt lists the global source as `Global Skills`, and marks the last source, `.agents/skills`, `(higher priority)`.

## Skill security

Use skills from trusted sources only

Skills give the agent instructions and access to scripts. Use only skills you wrote or got from a source you trust.

Before you commit or upload a skill:

- Audit every file in it.
- Review its scripts carefully, because the agent can run any executable code in a skill.
- Check its external references, because a skill that fetches data from external URLs adds risk.

## Create a skill

To add a skill to one repository, create a directory for it and commit it. You need write access to the repository.

1. In `.agents/skills/` at the repository root, create a directory named after the skill, with lowercase letters, digits and hyphens only (for example `changelog`).
1. In that directory, create `SKILL.md`.
1. Add the YAML frontmatter with a `name` that matches the directory name and a `description`.
1. Below the frontmatter, write the instructions the agent follows.
1. Optional: add supporting files next to `SKILL.md`, such as scripts or templates.
1. Commit the directory to the repository.

DAIV loads the skill in runs on a branch that contains it. To have the agent walk you through these steps instead, run `@daiv /skill-creator` (see [`/skill-creator`](https://docs.daivagent.com/dev/features/slash-commands/#skill-creator)).

### SKILL.md format

Every skill requires a `SKILL.md` file with YAML frontmatter:

```
---
name: my-skill
description: Brief description of what this skill does and when the agent should use it
---

# My Skill

## Instructions

1. First, do this
2. Then, do that
3. Finally, verify the result
```

Required fields:

| Field         | Constraints                                                                     | Description                                                                                                                |
| ------------- | ------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `name`        | Max 64 chars, lowercase alphanumeric and hyphens, must match the directory name | Unique identifier for the skill. This is what users type after `/`.                                                        |
| `description` | Max 1024 chars                                                                  | What the skill does **and when to use it**. The agent matches user requests against this text, so include trigger phrases. |

Optional fields:

| Field           | Description                                                                                                                                                                                                                                 |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `license`       | License name or reference to a bundled license file                                                                                                                                                                                         |
| `compatibility` | Environment requirements (max 500 chars)                                                                                                                                                                                                    |
| `metadata`      | Arbitrary key-value pairs for additional properties. DAIV reads `summary`, which [describes the skill to people](#write-a-summary-for-people), and `model` and `thinking_level`, which [set what it runs on](#run-a-skill-on-another-model) |
| `allowed-tools` | Space-delimited list of tool names the skill recommends using                                                                                                                                                                               |

### Write a good description

The `description` field is how the agent decides whether to use your skill. Include specific trigger phrases:

```
# Good: includes trigger phrases the agent can match
description: >
  Diagnose and fix CI/CD pipeline failures. Use when the user mentions
  "pipeline is failing", "CI broken", "fix the build", or "debug the tests".

# Bad: too vague for the agent to match
description: Helps with CI/CD issues.
```

### Write a summary for people

The description is written for the agent. To tell people what a built-in, uploaded or mounted skill does, set `metadata.summary` to one plain sentence:

```
---
name: changelog
description: >
  Update the CHANGELOG.md file when changes are made. Use when the user
  asks to "update the changelog" or "add a changelog entry".
metadata:
  summary: Adds a changelog entry for the change at hand.
---
```

The [**Skills** page](#find-a-skill-in-the-dashboard) lists the summary in place of the description, cut at 160 characters. The skill's own page shows it whole, with the description behind **Show what the agent reads**, and lists the phrases that the description puts in quotes under **Ask for it with**. Without a summary, the list shows the first sentence of the description, and the page shows the description. The summary never reaches the agent, so keep in the description what the agent needs to match a request.

### Write specific instructions

Tell the agent exactly what steps to follow:

```
## Instructions

1. Fetch the merge request diff using the platform tools
2. For each changed file, check for:
   - Missing error handling
   - Unvalidated inputs
   - Hardcoded credentials
3. Report findings grouped by severity (High / Medium / Low)
```

### Bundle supporting files

Skills can include helper scripts, templates and reference documents. Reference them by paths relative to the skill directory:

```
my-skill/
├── SKILL.md
├── scripts/
│   └── validate.py
└── templates/
    └── report.md
```

```
## Resources
- Run `scripts/validate.py` to check prerequisites
- Use `templates/report.md` as the output format
```

## Example: changelog skill

````
---
name: changelog
description: >
  Update the CHANGELOG.md file when changes are made. Use when the user
  asks to "update the changelog", "add a changelog entry", or after
  completing a feature implementation.
---

# Changelog Maintenance

## Instructions

1. Read `CHANGELOG.md` from the repository root
2. Determine the change type: Added, Changed, Fixed, Removed
3. Add an entry under the `## Unreleased` section
4. Follow the existing format and style in the file
5. Keep entries concise: one line per change

## Format

Use [Common Changelog](https://common-changelog.org/) format:

```markdown
## Unreleased

### Added
- New feature description
````

```

## Set branch and commit conventions

DAIV generates the branch names and commit messages for its changes. To make it follow your conventions, describe them in the repository's context file: `AGENTS.md`, or the file that `context_file_name` names in [`.daiv.yml`](https://docs.daivagent.com/dev/customization/repository-config/#repository-settings). `.daiv.yml` has no option for the conventions themselves.

1. Open the context file in the repository root.
2. Add a section for each convention you want DAIV to follow.
3. Commit the file.

For example:

```

## Branch naming

Use: pr/<issue-id>-<kebab-summary>

## Commit messages

Use: (<ISSUE-ID>) <type>: <summary> Where <type> is one of: feat, fix, chore, docs, refactor, test

```

The angle-bracket parts belong to the convention: DAIV fills in the issue ID, type and summary for each change.

Without a convention, DAIV names branches `<type>/<short-kebab-summary>` and writes commit subjects in the Conventional Commits style, `<type>: <short summary>`, with a type of feat, fix, chore, docs, refactor or test.

## Custom global skills

A custom global skill is available in **all repositories**, unlike a per-repository skill. It has the same format as a built-in skill, a directory containing a `SKILL.md` file. You add one in one of two ways:

- [Upload a ZIP archive](#upload-a-global-skill) in the dashboard, as an admin. An upload needs no mounted folder: DAIV keeps the archive on the media volume, which every container already shares.
- [Mount a directory](#mount-a-directory-of-global-skills) of skills into the containers, as the operator.

You can use both. When several skills have the same name, a run loads the repository's, else the one uploaded for everyone, else the mounted one, else the built-in one. A mounted skill loads in runs but isn't listed on the **Skills** page.

Each run loads the skills as they are when it starts, and keeps them until it ends. A skill you upload, replace, delete or edit in the mounted directory therefore changes from the next run on, in an open session too, without a container restart. If you replace or delete an uploaded skill while a run is still preparing its workspace, that run can go on without the skill.

### Mount a directory of global skills

1. On the host, create a directory with your skills, one subdirectory per skill:

```

custom-skills/ ├── my-workflow/ │ ├── SKILL.md │ └── scripts/ │ └── helper.py └── team-review/ └── SKILL.md

```
2. In your `docker-compose.yml` or `stack.yml`, mount the directory at `/home/daiv/data/skills` into `worker` and `worker-interactive`, which run the agent, and into `app`, which lists the skills in the composer. DAIV only reads it:

```

app: volumes: - ./custom-skills:/home/daiv/data/skills:ro worker: volumes: - ./custom-skills:/home/daiv/data/skills:ro worker-interactive: volumes: - ./custom-skills:/home/daiv/data/skills:ro

```
3. Recreate the three containers.

A service-level `volumes:` replaces the list it inherits, so keep each service's existing `media-volume` line (see [Deployment](https://docs.daivagent.com/dev/getting-started/deployment/index.md)). To mount the directory elsewhere, set `DAIV_AGENT_CUSTOM_SKILLS_PATH` (see [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#daiv-agent)).

### Upload a global skill

An upload replaces the uploaded skill of the same name

The new version loads for everyone, in every repository, and DAIV does not keep the old one. Download its ZIP archive first if you may need it.

You need an admin account and a ZIP archive that meets the [ZIP requirements](#zip-requirements).

1. In the sidebar, select **Settings** → **Skills**.
2. Select **Upload skill**.
3. Under **Who it’s for**, select **Everyone**.
4. Under **Skill ZIP**, select **Choose a ZIP**, or drop the archive there. DAIV checks it at once and shows the skill's name and description, or what to fix.
5. If DAIV says that the upload replaces a skill, read which one: an uploaded skill, with who uploaded it and when, one installed on the server, or one of DAIV's own. DAIV also says how many members have a skill of their own with that name: theirs stop loading.
6. Select **Upload**, or **Replace for everyone** when it replaces a skill.

DAIV opens the skill's page. A replaced skill keeps its status and its model. If someone else changes the skill between the check and your upload, DAIV stores nothing and shows what the upload would replace now, so you can decide again.

#### ZIP requirements

DAIV checks the archive when you choose it, and again before it stores it. It names the first requirement the archive breaks, and the file at fault:

| Constraint | Limit |
| --- | --- |
| Top-level directory | Exactly one, named after the skill (a valid slug: lowercase alphanumeric and hyphens, max 63 chars) |
| `SKILL.md` | Required at `<skill-name>/SKILL.md`, with `name` (matching the directory) and `description` in its frontmatter |
| Compressed size | 5 MiB max |
| Unpacked size | 25 MiB max |
| File count | 200 max |
| Path depth | 8 levels max |
| Per-file size | 1 MiB max |
| Allowed file types | `.md`, `.py`, `.json`, `.yaml`, `.yml`, `.txt`, `.sh`, `.toml`, `.png`, `.jpg`, `.jpeg`, `.svg`, `.gif` |

DAIV rejects an archive with a password, files compressed with a method other than Deflate (uncompressed files are fine), symlinks, absolute paths, `..` path traversal, hidden files and folders, a file or folder name over 255 bytes, and YAML aliases (`*name`) in the `SKILL.md` frontmatter. It drops `__pycache__`, `.pyc`, `.git` and `.gitignore` entries silently.

### Find a skill in the dashboard

Anyone who signs in can see which skills DAIV has and read them: in the sidebar, select **Settings** → **Skills**. The page lists your own skills first, then the ones for everyone and the built-in ones by name. Each row shows what the skill does, whose it is and its status, and on your own skills how many times they were used in the last 30 days. The owner is **You** for your own, **Everyone** for one uploaded for everyone, **Built in** for one that DAIV ships. A skill that is only mounted has no row and no page.

To find a skill, type part of its name, summary or description in **Search skills**, or filter the list by **Status** or **Owner**. The filters combine, and stay in the page's address, so you can bookmark or share them. The **Owner** filter lists the other members with a skill to admins only.

A skill's status says whether runs load it:

- **Active**: runs load it.
- **Disabled**: no run loads it, until someone [turns it on again](#turn-a-skill-off-or-on).

Two other things keep a skill from loading, whatever its status, and its row then says which:

- **Shadowed**: another skill has its name. An uploaded or mounted skill loads in place of the built-in one, and any skill for everyone, a disabled one included, keeps a skill of your own from loading. Each keeps its row and its page. The list and the **Status** filter show such a skill as **Shadowed** even when it is disabled too; its page shows both.
- **Its files are missing**: the uploaded skill's archive is gone from the media volume, so no run loads it. For a skill for everyone, the mounted or built-in skill of its name loads instead. Whoever may replace the skill can upload the archive again to restore it: an admin for a skill for everyone, its owner for a personal one.

### Read what a skill does

Select a skill in the list to open its page. It starts with the facts that apply to you:

- **Run it**: the command that runs the skill, with **Copy**. It's left out when typing the command would not run this skill.
- **Loads in**: whose runs load it, or **No runs**.
- **Added by**: who uploaded it and when, or **DAIV, built in**.
- **Model**: what the skill runs on, for whoever can [change it](#run-a-skill-on-another-model).
- **Used**: how often your runs used your own skill in the last 30 days. Admins have the **Usage** tab instead.

**What it does** follows, then **Files**, with `SKILL.md` open. Select a file to open it beside the list; on a phone, the list folds into a menu above the file. The open file is in the page's address, so you can link to it.

A Markdown file is shown formatted, and one over 60 lines with several second-level headings is folded into its parts. HTML in it is shown as text, and an image from another site as its description. DAIV never runs a skill's files in your browser.

### Turn a skill off or on

You can turn your own skills off and on. Only an admin can do it for the uploaded skills for everyone and the built-in ones, and it then applies to every repository and every person. Nobody can turn off the built-in `/plan`: DAIV starts every issue labelled `daiv` with it, so nothing changes before someone approves the plan.

1. On the **Skills** page, find the skill. A shadowed skill has no switch in the list: select it, and use the switch on its page.
2. Select its switch.
3. If DAIV asks whether to disable the skill for everyone, read what loads in its place, and select **Disable**.

The change applies to the runs that start from then on, in an open session too. A run already under way keeps the skills it started with.

While a skill is disabled:

- The suggestions after `/` in the chat composer, `/help` and the home page leave it out.
- When someone asks for it by name, DAIV answers that it is disabled, unless another skill of that name loads. A repository's own skill of the name still runs.
- The next skill in the [override order](#override-priority) loads instead: when you disable an uploaded `init`, the mounted one loads, else the built-in one, unless that one is disabled too. The skills people uploaded for themselves are the exception: they stay shadowed.
- A new version of it stays disabled, and so does the built-in skill when DAIV is upgraded.

A skill that only exists in repositories, or that you only mounted, has no switch: remove its folder instead. What turning off `/code-review` does to reviews is under [Review status](https://docs.daivagent.com/dev/features/pull-request-assistant/#review-status).

### Manage global skills in the dashboard

Admins see more on the same pages. A row also shows the skill's model, when one is set, how many times the skill was used in the last 30 days, and, on an uploaded skill, which built-in or mounted one it replaces. A skill's page also has tabs:

- **Overview**: the page every member sees, with the skill's model among its facts.
- **Models**: the models of `/code-review` and of each of its detectors. No other skill has this tab.
- **Usage**: [how often the skill is used](#see-how-a-skill-is-used), where and by whom.

Only admins can upload, replace, disable, download or delete a skill for everyone. To download an uploaded skill's original ZIP archive, select **Download zip** in its row's **⋯** menu or on its page. To replace it, select **Replace…** in that menu and [upload the new archive](#upload-a-global-skill).

#### See how a skill is used

The **Usage** tab counts the uses of one skill over the last 7, 30 or 90 days, starting at 30. The period is in the page's address, so you can bookmark or share it. The tab shows:

- **Totals**: the uses, the people and the repositories of the period, each compared with the same number of days before, then all the uses since the skill was added.
- **Uses**: a bar per day, or per seven days when the period is 90. Point at a bar, or move to it with the keyboard, to read its dates and its count.
- **Started from**, **Repositories** and **People**: the five with the most uses, then how many more there are and their uses together.
- **Recent runs**: the last eight runs that used the skill, whatever the period. Select one to open it in its session.

Each use counts for the person whose run made it and for what started that run, such as a chat or a schedule, not for whoever started the session. A skill someone uploaded for their own runs has one person, so its tab leaves the people total and the **People** list out.

**Not known** stands for what DAIV can't tell:

- Who made a use and what started its run, when the run was deleted or the use was recorded before you upgraded to a version that stores the run with each use.
- The person of a run that no DAIV user started, such as one from a mention by an account that nobody has linked, or whose user was deleted.

The people total leaves **Not known** out. An uploaded, a built-in and a personal skill of the same name each have their own counts, and a repository's own skill counts for none of them.

#### Delete an uploaded skill

Deleting removes the skill from every repository

DAIV does not keep a copy, so download the ZIP archive first if you may need it. A run already under way keeps the skill until it ends. When the skill replaced a mounted or built-in one, that one loads again, unless it is disabled.

To stop a skill from loading without losing it, [turn it off](#turn-a-skill-off-or-on) instead. You cannot delete a built-in skill.

1. On the **Skills** page, find the skill whose owner is **Everyone**.
2. Open its row's **⋯** menu and select **Delete**.
3. In the dialog, select **Delete**.

## Skills for your own runs

Every member can upload skills that only their own runs load. No admin has to add them, and no one else's runs get them.

DAIV loads your skills in each run that acts for you, on any repository: your chats, your scheduled jobs, the jobs you start through the API or MCP, and the runs you trigger from an issue or a merge or pull request. A run that acts for someone else, for a [service account](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts) or for nobody doesn't load them. In a session you share with other people, a later run for someone else goes without your skills, but the conversation and the repository's files keep what your run left there. Before that run starts, DAIV clears the scratchpad (`/workspace/tmp`) and all the long tool results it saved in the sandbox, whether or not they hold your skills' text.

Only you can replace, disable, download or delete your skill. Other members can't see it. Admins can open it, read its files, see how often it's used and set its model, but can't change anything else.

### Upload a skill for your own runs

You need a ZIP archive that meets the [ZIP requirements](#zip-requirements). You can have 50 skills at most, whose archives take up to 50 MB together.

1. In the sidebar, select **Settings** → **Skills**.
2. Select **Upload skill**.
3. If you're an admin, leave **Who it’s for** as it is. The form starts with your own runs, not **Everyone**.
4. Under **Skill ZIP**, select **Choose a ZIP**, or drop the archive there. DAIV checks it at once and shows the skill's name and description, or what to fix.
5. If DAIV says that yours won't load, a skill for everyone or a built-in one has its name. To use yours, rename its folder and the `name` in `SKILL.md`, zip it again and choose the new archive.
6. Select **Upload**. The button is **Upload anyway** when the skill won't load.

DAIV opens the skill's page. Your runs that start from now on load it, and typing `/` in the chat composer offers it.

If someone later adds a skill with the same name for everyone, yours stops loading, and the **Skills** page marks it **Shadowed**. It loads again when that skill is deleted. Disabling that skill doesn't bring yours back.

### Replace your skill

Replacing a skill removes its current version

DAIV doesn't keep the old version. Download its ZIP archive first if you may need it.

1. On the **Skills** page, find the skill whose owner is **You**.
2. Open its row's **⋯** menu and select **Replace…**.
3. Choose the new ZIP archive. Its folder must have the same name as the skill.
4. Check that DAIV says you already have a skill with that name, and select **Replace** followed by the skill's name.

A disabled skill stays disabled, and the skill keeps the model set on its page.

### Delete your skill

Deleting a skill can't be undone

DAIV doesn't keep a copy. Download the ZIP archive first if you may need it.

1. On the **Skills** page, find the skill whose owner is **You**.
2. Open its row's **⋯** menu and select **Delete**.
3. In the dialog, select **Delete**.

A run already under way keeps the skill until it ends. DAIV also deletes your skills when an admin deletes your account.

### Set the model of your skill

Your skill runs on the run's model, unless you or its file set another. You can set a model, a thinking level or both:

1. On the **Skills** page, select your skill.
2. Under **Model**, open the picker.
3. Pick the model and the **Effort**, and close the picker.

DAIV says **Model saved.**, and your runs that start from then on use it. To go back, pick the first option, **Use the run’s model**. When the file declares a model that DAIV can use, that option reads **Use the file’s model** and names it.

The model and the level each come from the first of these that sets the field: the skill's page, the file's [`metadata.model` and `metadata.thinking_level`](#run-a-skill-on-another-model), then the run. The choice belongs to this skill alone: no other skill of its name takes it, and an entry for its name in `.daiv.yml` or `DAIV_AGENT_SKILL_MODELS` doesn't apply to yours. An admin can set the model of your skill too, for your runs.

When the chosen model is no longer available, the page says so and names what the skill uses until you pick another.

## Run a skill on another model

Once the agent invokes a skill, its model calls run on the skill's model and thinking level until your next message. The model and the level each come from the first of these that sets the field: the skill's `models.skills` entry in the repository's `.daiv.yml`, its entry in the dashboard or in `DAIV_AGENT_SKILL_MODELS`, the skill file's `metadata.model` and `metadata.thinking_level`, then the run's. A skill with only a level runs the run's model at that level. [Skill and subagent models](https://docs.daivagent.com/dev/customization/repository-config/#skill-and-subagent-models) gives the order and the entry format. A skill someone uploaded for their own runs takes no entry: [its model is set on its page](#set-the-model-of-your-skill). For a plugin's skill, [the model set on its page](https://docs.daivagent.com/dev/customization/plugins/#set-the-model-of-a-plugins-skill) comes first.

Admins set the entry under **Model** on the skill's page, for every repository, built-in skills included, without copying or editing the skill file. For `/code-review`, it's on the **Models** tab, which also sets the model and level of each detector the skill ships. A detector without its own setting inherits the skill's (see [Subagent model precedence](https://docs.daivagent.com/dev/features/subagents/#subagent-model-precedence)). A skill that exists only in repositories, or that you only mounted, has no page: give it a model or thinking level with `DAIV_AGENT_SKILL_MODELS`, or with a `models.skills` entry in each repository's `.daiv.yml`.

A built-in, global or personal skill file can name its own model in `metadata.model`, as a model spec (`provider-slug:model`, as in [subagents](https://docs.daivagent.com/dev/features/subagents/index.md)), and its thinking level in `metadata.thinking_level`: one of `minimal`, `low`, `medium`, `high`, `xhigh` or `off`. `off` turns thinking off.

```

______________________________________________________________________

## name: changelog description: Update CHANGELOG.md for the current changes. metadata: model: openrouter:anthropic/claude-haiku-5.5 thinking_level: low

````

DAIV ignores a repository skill's `metadata.model` and `metadata.thinking_level`, because the file comes from the branch the run works on, which the author of a merge request controls.

A thinking level set at any step beats the run's, `daiv-max`'s included. The run's model serves any model call whose conversation no longer fits the skill model's context window. When the skill's model fails a call, the run's model serves that call and the rest of the skill's invocation, at the run's thinking level, before the run's fallback models. If the agent invokes the skill again later in the run, DAIV skips the model that failed and runs the next model in line at the skill's thinking level. Switching models starts a fresh prompt cache on each side, so a cheaper skill model pays off only for skills that do substantial work.

When a configured entry names a provider that is unknown, disabled or missing its API key, the skill runs on its `metadata.model`, else the run's model, and DAIV logs the failure at ERROR. A `metadata.model` that DAIV can't use keeps the run's model, logged the same way. DAIV drops an unknown thinking level and logs it as an error, and the rest of the entry still applies.```
````
