---
description: "Create custom agent skills for DAIV: SKILL.md directories with specialized instructions and workflows that the agent follows when they are triggered."
---

# Agent skills

Skills are modular capabilities that extend DAIV's agent with specialized knowledge and workflows. Each skill is a directory containing a `SKILL.md` file with instructions the agent follows when the skill is triggered.

DAIV ships with [built-in skills](../features/slash-commands.md#built-in-skills). You can also write your own, for one repository or for all of them.

## How skills work

Skills use a **progressive disclosure** pattern:

1. **At startup**, DAIV reads the `name` and `description` from each skill's YAML frontmatter (about 100 tokens per skill).
2. **When triggered**, DAIV reads the full `SKILL.md` content and follows its instructions.
3. **As needed**, the agent reads the supporting files bundled with the skill (scripts, templates, configs).

This keeps context usage minimal until a skill is needed.

## Directory structure

Skills can live in any of these directories at the repository root:

- `.agents/skills/`
- `.claude/skills/`
- `.cursor/skills/`

DAIV scans all three. When more than one holds a skill with the same name, `.agents/skills/` wins over `.claude/skills/`, which wins over `.cursor/skills/`.

```text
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
2. **Custom global skills**, [mounted from the host or uploaded in the dashboard](#custom-global-skills).
3. **Built-in skills**, shipped with DAIV.

A custom global skill overrides the built-in skill of the same name, and a per-repository skill overrides both. To override a built-in skill in one repository, commit a skill with the same name to that repository.

The skills and commands of [the plugins a run loads](plugins.md#use-a-plugins-skills-and-commands) load last, under names that start with the plugin's, such as `hookify:list`, so they don't override the skills above. A plugin's skill applies over a repository skill only when that skill's own name is the same full name.

The agent's system prompt lists the global source as `Global Skills`, and marks the last source, `.agents/skills`, `(higher priority)`.

## Skill security

!!! warning "Use skills from trusted sources only"
    Skills give the agent instructions and access to scripts. Use only skills you wrote or got from a source you trust.

Before you commit or upload a skill:

- Audit every file in it.
- Review its scripts carefully, because the agent can run any executable code in a skill.
- Check its external references, because a skill that fetches data from external URLs adds risk.

## Create a skill

To add a skill to one repository, create a directory for it and commit it. You need write access to the repository.

1. In `.agents/skills/` at the repository root, create a directory named after the skill, with lowercase letters, digits and hyphens only (for example `changelog`).
2. In that directory, create `SKILL.md`.
3. Add the YAML frontmatter with a `name` that matches the directory name and a `description`.
4. Below the frontmatter, write the instructions the agent follows.
5. Optional: add supporting files next to `SKILL.md`, such as scripts or templates.
6. Commit the directory to the repository.

DAIV loads the skill in runs on a branch that contains it. To have the agent walk you through these steps instead, run `@daiv /skill-creator` (see [`/skill-creator`](../features/slash-commands.md#skill-creator)).

### SKILL.md format

Every skill requires a `SKILL.md` file with YAML frontmatter:

```markdown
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

| Field | Constraints | Description |
|-------|-------------|-------------|
| `name` | Max 64 chars, lowercase alphanumeric and hyphens, must match the directory name | Unique identifier for the skill. This is what users type after `/`. |
| `description` | Max 1024 chars | What the skill does **and when to use it**. The agent matches user requests against this text, so include trigger phrases. |

Optional fields:

| Field | Description |
|-------|-------------|
| `license` | License name or reference to a bundled license file |
| `compatibility` | Environment requirements (max 500 chars) |
| `metadata` | Arbitrary key-value pairs for additional properties. DAIV reads `summary`, which [describes the skill to people](#write-a-summary-for-people), and `model` and `thinking_level`, which [set what it runs on](#run-a-skill-on-another-model) |
| `allowed-tools` | Space-delimited list of tool names the skill recommends using |

### Write a good description

The `description` field is how the agent decides whether to use your skill. Include specific trigger phrases:

```yaml
# Good: includes trigger phrases the agent can match
description: >
  Diagnose and fix CI/CD pipeline failures. Use when the user mentions
  "pipeline is failing", "CI broken", "fix the build", or "debug the tests".

# Bad: too vague for the agent to match
description: Helps with CI/CD issues.
```

### Write a summary for people

The description is written for the agent. To tell people what a built-in, uploaded or mounted skill does, set `metadata.summary` to one plain sentence:

```yaml
---
name: changelog
description: >
  Update the CHANGELOG.md file when changes are made. Use when the user
  asks to "update the changelog" or "add a changelog entry".
metadata:
  summary: Adds a changelog entry for the change at hand.
---
```

The [**Skills** page](#find-a-skill-in-the-dashboard) shows the summary in place of the description, and cuts it at 160 characters in the list. Without a summary, the list shows the first sentence of the description. The summary never reaches the agent, so keep in the description what the agent needs to match a request.

### Write specific instructions

Tell the agent exactly what steps to follow:

```markdown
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

```text
my-skill/
├── SKILL.md
├── scripts/
│   └── validate.py
└── templates/
    └── report.md
```

```markdown
## Resources
- Run `scripts/validate.py` to check prerequisites
- Use `templates/report.md` as the output format
```

## Example: changelog skill

````markdown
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
```
````

## Set branch and commit conventions

DAIV generates the branch names and commit messages for its changes. To make it follow your conventions, describe them in the repository's context file: `AGENTS.md`, or the file that `context_file_name` names in [`.daiv.yml`](repository-config.md#repository-settings). `.daiv.yml` has no option for the conventions themselves.

1. Open the context file in the repository root.
2. Add a section for each convention you want DAIV to follow.
3. Commit the file.

For example:

```markdown
## Branch naming
Use: pr/<issue-id>-<kebab-summary>

## Commit messages
Use: (<ISSUE-ID>) <type>: <summary>
Where <type> is one of: feat, fix, chore, docs, refactor, test
```

The angle-bracket parts belong to the convention: DAIV fills in the issue ID, type and summary for each change.

Without a convention, DAIV names branches `<type>/<short-kebab-summary>` and writes commit subjects in the Conventional Commits style, `<type>: <short summary>`, with a type of feat, fix, chore, docs, refactor or test.

## Custom global skills

A custom global skill is available in **all repositories**, unlike a per-repository skill. It has the same format as a built-in skill, a directory containing a `SKILL.md` file. You add one in one of two ways:

- [Upload a ZIP archive](#upload-a-global-skill) in the dashboard, as an admin. An upload needs no mounted folder: DAIV keeps the archive on the media volume, which every container already shares.
- [Mount a directory](#mount-a-directory-of-global-skills) of skills into the containers, as the operator.

You can use both. When several skills have the same name, a run loads the repository's, else the uploaded one, else the mounted one, else the built-in one. A mounted skill loads in runs but isn't listed on the **Skills** page, which holds only uploaded and built-in skills.

Each run loads the skills as they are when it starts, and keeps them until it ends. A skill you upload, replace, delete or edit in the mounted directory therefore changes from the next run on, in an open session too, without a container restart. If you replace or delete an uploaded skill while a run is still preparing its workspace, that run can go on without the skill.

### Mount a directory of global skills

1. On the host, create a directory with your skills, one subdirectory per skill:

    ```text
    custom-skills/
    ├── my-workflow/
    │   ├── SKILL.md
    │   └── scripts/
    │       └── helper.py
    └── team-review/
        └── SKILL.md
    ```

2. In your `docker-compose.yml` or `stack.yml`, mount the directory at `/home/daiv/data/skills` into `worker` and `worker-interactive`, which run the agent, and into `app`, which lists the skills in the composer. DAIV only reads it:

    ```yaml
    app:
      volumes:
        - ./custom-skills:/home/daiv/data/skills:ro
    worker:
      volumes:
        - ./custom-skills:/home/daiv/data/skills:ro
    worker-interactive:
      volumes:
        - ./custom-skills:/home/daiv/data/skills:ro
    ```

3. Recreate the three containers.

A service-level `volumes:` replaces the list it inherits, so keep each service's existing `media-volume` line (see [Deployment](../getting-started/deployment.md)). To mount the directory elsewhere, set `DAIV_AGENT_CUSTOM_SKILLS_PATH` (see [Environment variables](../reference/env-variables.md#daiv-agent)).

### Upload a global skill

!!! warning "An upload replaces the uploaded skill of the same name"
    The new version loads for everyone, in every repository, and DAIV does not keep the old one. Download its ZIP archive first if you may need it.

You need an admin account and a ZIP archive that meets the [ZIP requirements](#zip-requirements).

1. In the sidebar, select **Settings** → **Skills**.
2. Select **Upload skill**.
3. Under **Skill ZIP**, select **Choose a ZIP**, or drop the archive there. DAIV checks it at once and shows the skill's name and description, or what to fix.
4. If DAIV says that the upload replaces a skill, read which one: an uploaded skill, with who uploaded it and when, one installed on the server, or one of DAIV's own.
5. Select **Upload**, or **Replace for everyone** when it replaces a skill.

DAIV opens the skill's page. A replaced skill keeps its model. If someone else changes the skill between the check and your upload, DAIV stores nothing and shows what the upload would replace now, so you can decide again.

#### ZIP requirements

DAIV checks the archive when you choose it, and again before it stores it. It names the first requirement the archive breaks, and the file at fault:

| Constraint | Limit |
|------------|-------|
| Top-level directory | Exactly one, named after the skill (a valid slug: lowercase alphanumeric and hyphens, max 63 chars) |
| `SKILL.md` | Required at `<skill-name>/SKILL.md`, with `name` (matching the directory) and `description` in its frontmatter |
| Compressed size | 5 MiB max |
| Unpacked size | 25 MiB max |
| File count | 200 max |
| Path depth | 8 levels max |
| Per-file size | 1 MiB max |
| Allowed file types | `.md`, `.py`, `.json`, `.yaml`, `.yml`, `.txt`, `.sh`, `.toml`, `.png`, `.jpg`, `.jpeg`, `.svg`, `.gif` |

DAIV rejects an archive with a password, symlinks, absolute paths, `..` path traversal, hidden files and folders, and a file or folder name over 255 bytes. It drops `__pycache__`, `.pyc`, `.git` and `.gitignore` entries silently.

### Find a skill in the dashboard

Anyone who signs in can see which skills DAIV has and read them: in the sidebar, select **Settings** → **Skills**. The page lists the uploaded and the built-in skills by name. Each row shows what the skill does and whose it is: **Everyone** for an uploaded skill, **Built in** for one that DAIV ships. A skill that is only mounted has no row and no page.

A row whose skill doesn't load says why:

- **Shadowed**: an uploaded or mounted skill has the name of the built-in one and loads instead. Both the uploaded skill and the built-in one keep their row and their page.
- **Its files are missing**: the uploaded skill's archive is gone from the media volume, so no run loads it, and the mounted or built-in skill of its name loads instead. An admin can upload the archive again to restore it.

Select a skill to open its page:

- **SKILL.md**: the skill's instructions.
- **Files**: the files in the skill.

### Manage global skills in the dashboard

Admins see more on the same pages. A row also shows the skill's model, when its entry names one, how many times the skill was used in the last 30 days, and, on an uploaded skill, which built-in or mounted one it replaces. A skill's page also shows its lifetime invocation count and two more tabs:

- **Models**: the model and thinking level the skill runs on (see [Run a skill on another model](#run-a-skill-on-another-model)).
- **Usage**: the invocations over the last 30 days, and the latest runs that invoked the skill, each linking to its run in its session.

Only admins can upload, replace, download or delete a skill. To download an uploaded skill's original ZIP archive, select **Download zip** in its row's **⋯** menu or on its page. To replace it, select **Replace…** in that menu and [upload the new archive](#upload-a-global-skill).

#### Delete an uploaded skill

!!! warning "Deleting removes the skill from every repository"
    DAIV does not keep a copy, so download the ZIP archive first if you may need it. A run already under way keeps the skill until it ends. When the skill replaced a mounted or built-in one, that one loads again.

You cannot delete a built-in skill.

1. On the **Skills** page, find the skill whose owner is **Everyone**.
2. Open its row's **⋯** menu and select **Delete**.
3. In the dialog, select **Delete skill**.

## Run a skill on another model

Once the agent invokes a skill, its model calls run on the skill's model and thinking level until your next message. The model and the level each come from the first of these that sets the field: the skill's `models.skills` entry in the repository's `.daiv.yml`, its entry on the **Models** tab or in `DAIV_AGENT_SKILL_MODELS`, the skill file's `metadata.model` and `metadata.thinking_level`, then the run's. A skill with only a level runs the run's model at that level. [Skill and subagent models](repository-config.md#skill-and-subagent-models) gives the order and the entry format.

The **Models** tab of a skill's page, which only admins see, changes a skill's model and thinking level for every repository, built-in skills included, without copying or editing the skill file. On `/code-review` it also sets the model and level of each detector the skill ships, and a detector without its own setting inherits the skill's (see [Subagent model precedence](../features/subagents.md#subagent-model-precedence)). A skill that exists only in repositories, or that you only mounted, has no page: give it a model or thinking level with `DAIV_AGENT_SKILL_MODELS`, or with a `models.skills` entry in each repository's `.daiv.yml`.

A built-in or global skill file can name its own model in `metadata.model`, as a model spec (`provider-slug:model`, as in [subagents](../features/subagents.md)), and its thinking level in `metadata.thinking_level`: one of `minimal`, `low`, `medium`, `high`, `xhigh` or `off`. `off` turns thinking off.

```yaml
---
name: changelog
description: Update CHANGELOG.md for the current changes.
metadata:
  model: openrouter:anthropic/claude-haiku-5.5
  thinking_level: low
---
```

DAIV ignores a repository skill's `metadata.model` and `metadata.thinking_level`, because the file comes from the branch the run works on, which the author of a merge request controls.

A thinking level set at any step beats the run's, `daiv-max`'s included. The run's model serves any model call whose conversation no longer fits the skill model's context window. When the skill's model fails a call, the run's model serves that call and the rest of the skill's invocation, at the run's thinking level, before the run's fallback models. If the agent invokes the skill again later in the run, DAIV skips the model that failed and runs the next model in line at the skill's thinking level. Switching models starts a fresh prompt cache on each side, so a cheaper skill model pays off only for skills that do substantial work.

When a configured entry names a provider that is unknown, disabled or missing its API key, the skill runs on its `metadata.model`, else the run's model, and DAIV logs the failure at ERROR. A `metadata.model` that DAIV can't use keeps the run's model, logged the same way. DAIV drops an unknown thinking level and logs it as an error, and the rest of the entry still applies.
