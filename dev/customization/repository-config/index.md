# Repository configuration

A `.daiv.yml` file in the root of a repository's default branch changes how DAIV behaves in that repository: who can trigger it, which features run, and which models it uses. A repository without the file uses the defaults on this page and the site-wide settings.

## Full example

```
# Repository settings
default_branch: main
context_file_name: "AGENTS.md"
suggest_context_file: true
session_link: true

# Access control
allowed_usernames:
  - alice
  - bob

# Files whose diff content the commit and merge request writer does not see
omit_content_patterns:
  - "*.min.js"
  - "*.svg"
  - "*.lock"

# Feature toggles
issue_addressing:
  enabled: true

pull_request_assistant:
  enabled: true
  review_status: true

slash_commands:
  enabled: true

pipeline_watch:
  enabled: true
  max_attempts: 3

orchestration:
  enabled: false

memory:
  enabled: true

# Submodules and Git LFS content
checkout:
  submodules: true
  lfs: true

# Model overrides
models:
  agent:
    model: "openrouter:anthropic/claude-sonnet-5.5"
    fallback_model: "openrouter:openai/gpt-6.1-sol"
    thinking_level: "medium"
  diff_to_metadata:
    model: "openrouter:anthropic/claude-sonnet-5.5"
    fallback_model: "openrouter:openai/gpt-6.1-sol"
  skills:
    code-review: "openrouter:anthropic/claude-sonnet-5.5"
  subagents:
    cr-security: "openrouter:anthropic/claude-opus-5.5"
```

## How DAIV reads the file

DAIV always reads `.daiv.yml` from the platform's default branch, whatever the `default_branch` option says. It caches the file for 1 hour per repository, and a push to the default branch clears the cache, so a change you merge takes effect after that push. If the file is missing, DAIV uses the defaults. If DAIV cannot parse one of its values, it logs an error and uses the defaults for the whole file except `allowed_usernames`. If the file isn't UTF-8 text, or DAIV cannot parse the file itself or `allowed_usernames`, it logs an error and [lets no one trigger DAIV](#access-control) until the file is fixed, and it reads such a file again after 5 minutes instead of an hour. Model entries under `models.skills` and `models.subagents` are the exception: DAIV checks them when a run uses them, so a typo there never drops the rest of the file.

## Repository settings

| Option                 | Type          | Default            | Description                                                                                                                                                                                                                                                                |
| ---------------------- | ------------- | ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `default_branch`       | `str \| null` | Repository default | Base branch for merge requests.                                                                                                                                                                                                                                            |
| `context_file_name`    | `str \| null` | `"AGENTS.md"`      | Name of the [AGENTS.md](https://agents.md/) guidance file. Set to `null` to disable.                                                                                                                                                                                       |
| `suggest_context_file` | `bool`        | `true`             | Suggest creating the context file when DAIV opens a merge request and the file is missing. See [AGENTS.md suggestion](https://docs.daivagent.com/dev/features/issue-addressing/#agentsmd-suggestion).                                                                      |
| `session_link`         | `bool`        | `true`             | Link back to the DAIV sessions that produced the changes, from the description of merge requests DAIV opens and from a `DAIV-Session` trailer on every commit. See [Linking back to sessions](https://docs.daivagent.com/dev/features/sessions/#linking-back-to-sessions). |

The context file tells DAIV about your repository's structure, conventions and constraints. Generate one with the `/init` skill; see [Slash commands and skills](https://docs.daivagent.com/dev/features/slash-commands/#init). For branch names and commit messages, see [Set branch and commit conventions](https://docs.daivagent.com/dev/customization/agent-skills/#set-branch-and-commit-conventions).

`suggest_context_file` and `session_link` also have site-wide switches in [Site configuration](https://docs.daivagent.com/dev/reference/site-configuration/index.md). DAIV applies them only when both the repository and the site allow them, so `true` here cannot turn on a feature the site turned off.

## Access control

Access control decides who can trigger DAIV on this repository by labelling an issue for it or mentioning it on an issue or a merge request.

| Option              | Type        | Default | Description                                                                                                                    |
| ------------------- | ----------- | ------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `allowed_usernames` | `list[str]` | `[]`    | Usernames allowed to trigger DAIV, whatever their role. When empty, a label or a mention needs write access to the repository. |

```
allowed_usernames:
  - alice
  - bob
  - charlie
```

When the list is empty or omitted, only accounts with write access to the repository can label an issue for DAIV or mention it: Developer or above on GitLab, and write, maintain or admin on GitHub. Guests, Reporters, read-only collaborators and accounts outside the repository can't, on a public repository too. DAIV reads these roles from its [repository access sync](https://docs.daivagent.com/dev/getting-started/accounts/#repository-access), so a new member can trigger DAIV once the next sync has run. The same goes for everyone on a repository that was renamed or moved, because the sync records roles under the repository's path.

When the list names users, only they can trigger DAIV through issues, comments, merge request reviews and [CI identity tokens](https://docs.daivagent.com/dev/features/jobs-api/#ci-identity-tokens), whatever their role. To let someone without write access trigger DAIV, list them, along with everyone else who should keep triggering it. The same goes for automation that isn't a member or collaborator of the repository and so has no role there, such as a GitHub App or `github-actions[bot]` adding the label, or GitLab's Service Desk bot opening an issue. Username matching is case-insensitive. When `.daiv.yml` isn't UTF-8 text, or it or this list can't be parsed, for example a single name that isn't in a list, no one can trigger DAIV until it is fixed.

DAIV checks the account the platform names, not the one in the webhook: the author of the comment, the account that last added the DAIV label, or the author of an issue opened with it. A comment or a label the platform has no record of starts nothing. Reopening an issue that has a DAIV label starts nothing either, because whoever reopens it didn't label it.

Warning

The allowlist decides who can **trigger** DAIV, not who it reads. On a merge request a DAIV session owns, a comment that doesn't mention DAIV is remembered from anyone and shown to that session's next run as context (see [Pull request assistant](https://docs.daivagent.com/dev/features/pull-request-assistant/#a-merge-request-daiv-published)). On a public repository, treat those comments as untrusted input.

## Omitted diff content

`omit_content_patterns` lists files whose changes stay in the diff, but whose content DAIV replaces with a placeholder before the diff reaches the model that writes commit messages and merge request descriptions. It keeps large generated files out of that model's input.

| Option                  | Type        | Default                                                        | Description                                                                                               |
| ----------------------- | ----------- | -------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| `omit_content_patterns` | `list[str]` | `["*package-lock.json", "*pnpm-lock.yaml", "*.lock", "*.svg"]` | Path patterns whose diff content is left out of generated commit messages and merge request descriptions. |

Patterns follow [fnmatch](https://docs.python.org/3/library/fnmatch.html) syntax and match against the file's path in the repository.

## Feature toggles

All features are on by default. To turn one off, set its `enabled` option to `false`:

```
issue_addressing:
  enabled: false

pull_request_assistant:
  enabled: false

slash_commands:
  enabled: false
```

| Section                  | Option          | Default   | Description                                                                                                                                                                                                                                                                                                                                       |
| ------------------------ | --------------- | --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `issue_addressing`       | `enabled`       | `true`    | [Issue addressing](https://docs.daivagent.com/dev/features/issue-addressing/index.md)                                                                                                                                                                                                                                                             |
| `pull_request_assistant` | `enabled`       | `true`    | [Pull request assistant](https://docs.daivagent.com/dev/features/pull-request-assistant/index.md)                                                                                                                                                                                                                                                 |
| `pull_request_assistant` | `review_status` | `true`    | [Review status](https://docs.daivagent.com/dev/features/pull-request-assistant/#review-status): show a running `/code-review` as a commit status on GitLab or a check run on GitHub, on the commit it reviews, and on GitLab as a 👀 reaction on the merge request. Set it to `false` to stop adding them; an entry already shown still finishes. |
| `slash_commands`         | `enabled`       | `true`    | [Slash commands and skills](https://docs.daivagent.com/dev/features/slash-commands/index.md)                                                                                                                                                                                                                                                      |
| `pipeline_watch`         | `enabled`       | `true`    | [Pipeline watch](https://docs.daivagent.com/dev/features/pipeline-watch/index.md): set it to `false` to stop DAIV watching CI on the merge requests it publishes.                                                                                                                                                                                 |
| `pipeline_watch`         | `max_attempts`  | site-wide | [Pipeline watch](https://docs.daivagent.com/dev/features/pipeline-watch/index.md): the maximum number of fix attempts before DAIV hands the merge request back. DAIV caps it at the site-wide limit.                                                                                                                                              |
| `orchestration`          | `enabled`       | `true`    | [Orchestration](https://docs.daivagent.com/dev/features/orchestration/index.md): let the agent delegate sub-jobs to other repositories, or to new sessions on this one.                                                                                                                                                                           |
| `memory`                 | `enabled`       | `true`    | Repository memory: capture observations from finished runs, consolidate them, and give them to later runs. Set it to `false` to opt this repository out.                                                                                                                                                                                          |

`pipeline_watch.enabled` and `memory.enabled` apply only while the matching site-wide setting is on too: **Pipeline Watch** in [Site configuration](https://docs.daivagent.com/dev/reference/site-configuration/index.md), and the [switch at the top of the **Memory** page](https://docs.daivagent.com/dev/features/memory/#turn-memory-on-or-off). The other toggles apply to the repository alone.

## Submodules and LFS

By default DAIV clones the repository alone: submodule directories are empty and files Git LFS tracks hold their pointer text. The `checkout` section turns on each one for this repository.

```
checkout:
  submodules: true
  lfs: true
```

| Section    | Option       | Default | Description                                                                                                                                                                                                                                                                                                   |
| ---------- | ------------ | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `checkout` | `submodules` | `false` | Check out the repository's submodules, nested ones included, at the commits the branch records, and publish the changes inside those the run's person can write as merge requests in their own repositories.                                                                                                  |
| `checkout` | `lfs`        | `false` | Download the content of LFS-tracked files, in the repository and in the submodules DAIV checked out, up to the operator's limit, `CODEBASE_LFS_MAX_CLONE_BYTES` (see [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/index.md)). Files past the limit keep their pointer text. |

Each repository of a session, the main one and each extra one, follows its own `.daiv.yml`. Nested submodules follow the repository that started the clone: DAIV reads a submodule's own `.daiv.yml` only for its default branch, omitted diff content and context file name, never for its `checkout` section. At the start of every run the agent is told which submodules and LFS files DAIV fetched, which it left out and why, and which submodules it may change.

### What DAIV fetches, and with whose access

DAIV checks out a submodule only when all of these hold:

- One `.gitmodules` entry alone declares its path.
- Its URL is on the run's git platform: an HTTPS or SSH URL on the same host, or a relative URL. DAIV fetches it over HTTPS whatever the URL's scheme, and never contacts another host or uses another protocol.
- Its repository is one DAIV works on: in the repository list DAIV syncs, which on GitLab means DAIV's bot user is a Maintainer of the project. Only there can DAIV mint a credential for that repository alone.
- The person the run belongs to can read the repository, as DAIV's repository access records it. DAIV records members only, so a public or internal repository counts only for its members. For a run a DAIV user started, the rules that decide which repositories that user sees apply; for a label, mention or pipeline from a platform account, that account's access applies; for a run DAIV starts on its own, the session owner's.

Each submodule is fetched with a short-lived credential minted for its repository alone, never the main repository's. LFS content comes only from the platform's own LFS API: an `lfs.url` in the repository's `.lfsconfig` is ignored. In a sandbox, DAIV downloads it when it starts the session's sandbox, and a later turn that reuses that sandbox keeps what was downloaded then. A submodule or LFS file DAIV can't fetch never fails the run: its directory stays empty, or the file keeps its pointer text, and the agent is told why.

### Which submodule changes DAIV publishes

DAIV publishes the changes inside a checked-out submodule when the run's person can write its repository, and every submodule between it and the repository that contains it is published too. Changes inside any other submodule are read-only and stay out of the publish. A session publishes each repository from one checkout only: the session's own repository when a submodule is also the main or an extra repository, else the first checkout of it.

When the agent changed files inside a published submodule, DAIV:

1. Publishes the innermost submodules first, each to a merge request in its own repository. The merge request targets the branch `.gitmodules` names for that submodule when its repository has that branch, and the repository's default branch otherwise.
1. Records each submodule, in the repository that contains it, at exactly the commit it pushed, in that repository's own merge request.
1. Links the merge requests to each other. The merge request of the repository that records a submodule lists the submodule's under **Merge first**.

A submodule whose publish fails leaves the commit its parent records as it was, and the run's reply names it. Later turns of the session continue on each submodule's branch and update the same merge request. On GitLab, each submodule's project needs DAIV's webhook, as every project DAIV works on does, so DAIV learns when a submodule's merge request merges.

### After a submodule's merge request merges

Merge a submodule's merge request before the merge request that records it. When the submodule's merge request is squashed or rebased as it merges, the commit DAIV recorded is no longer on any of that repository's branches. DAIV then wakes the session and records the commit the merge produced: in the parent's open merge request, or in a new one from the default branch when the parent's merge request already merged. When the parent's branch no longer records the commit DAIV pushed, DAIV changes nothing. Either way the session says what DAIV did. A merge commit that keeps DAIV's commit needs no change, and DAIV starts no run for it.

### What DAIV doesn't publish

- Changes to LFS-tracked files, new ones included, in the repository or in a submodule DAIV publishes.
- Changes inside read-only submodules.
- Adding, removing or moving a submodule. Edits to `.gitmodules` are published like any other file.
- Files and folders DAIV has no permission to read, such as a database's data folder that a container created. This applies to every repository, with or without submodules and LFS.

DAIV publishes the rest of the run's changes, and the run's reply names what it left out and why. A turn whose only changes are left out publishes nothing.

## Model overrides

A repository can use different models from the site's, for example smaller models on simple projects and larger ones on complex projects. A model is written as a model spec such as `openrouter:anthropic/claude-sonnet-5.5`; see [LLM providers](https://docs.daivagent.com/dev/getting-started/llm-providers/index.md).

The model for a run comes from the first source in this list that sets one, highest priority first:

1. **A model picked for the run**, in the [model picker](https://docs.daivagent.com/dev/features/sessions/#pick-a-model-and-effort) or as `agent_model` through the API and MCP. A picker left on its default picks none.
1. **A service account's default model**, for a job of that account that starts a new session and names no model, set in the **Model** section of the account's page (see [Service accounts](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts)).
1. **The `daiv-max` issue label**, described in [Issue addressing](https://docs.daivagent.com/dev/features/issue-addressing/#max-mode). Max mode uses the site's max thinking level, not `thinking_level`.
1. **The `models` section of `.daiv.yml`.**
1. **Site settings**: environment variables or the Site Configuration page.

DAIV tries the model from the highest source that sets one first. The `models.agent` model and fallback follow it, or the site's models where the file sets none. DAIV skips one of those that it can't use, for example because its provider is switched off.

### Agent

The main DAIV agent handles issue addressing, pull request assistance and all interactive tasks.

| Option                        | Type                                                          | Default      | Description                               |
| ----------------------------- | ------------------------------------------------------------- | ------------ | ----------------------------------------- |
| `models.agent.model`          | `str`                                                         | site setting | Primary model.                            |
| `models.agent.fallback_model` | `str`                                                         | site setting | Fallback if the primary model fails.      |
| `models.agent.thinking_level` | `"minimal" \| "low" \| "medium" \| "high" \| "xhigh" \| null` | site setting | Thinking depth. Set to `null` to disable. |

A model picked for a single run is tried first, with the model and fallback above after it, and a thinking level picked for a run beats `thinking_level`. A service account's default model and thinking level count as picked for the runs of the sessions its jobs start.

### Diff to metadata

The diff to metadata agent generates pull request titles, descriptions and commit messages from diffs.

| Option                                   | Type  | Default      | Description                          |
| ---------------------------------------- | ----- | ------------ | ------------------------------------ |
| `models.diff_to_metadata.model`          | `str` | site setting | Primary model.                       |
| `models.diff_to_metadata.fallback_model` | `str` | site setting | Fallback if the primary model fails. |

### Skill and subagent models

Run a skill or a subagent on a chosen model, at a chosen thinking level, in this repository, by name. An entry overrides the site's entry for the same name field by field: an entry that sets only a model keeps the site entry's level, and the other way round. Every other site entry still applies. Site entries are set in the dashboard: a skill's on its page, the code-review skill's and its detectors' on the **Models** tab there, and the general-purpose and explore subagents' under **Configuration** → **Agent** → **Subagent models**. Each of those rows has a model picker with an **Effort**, including **Off**, and a row left on its default shows what it inherits.

| Option                    | Type                                     | Default    | Description                                                                                        |
| ------------------------- | ---------------------------------------- | ---------- | -------------------------------------------------------------------------------------------------- |
| `models.skills.<name>`    | `str \| {model, thinking_level} \| null` | site entry | Model and thinking level for the skill's model calls, from its invocation until your next message. |
| `models.subagents.<name>` | `str \| {model, thinking_level} \| null` | site entry | Model and thinking level for every call the subagent makes.                                        |

An entry is a string, which sets the model only, or a mapping with either or both of `model` and `thinking_level`. `thinking_level` is one of `minimal`, `low`, `medium`, `high`, `xhigh` or `off`, in any letter case. `off` turns thinking off and stops the level from being inherited from a later step; an unset level inherits.

```
models:
  skills:
    code-review: {thinking_level: medium}
    plan: null   # unset: the site entry, if any, applies
  subagents:
    cr-security: {thinking_level: xhigh}
    cr-correctness: {model: "openrouter:anthropic/claude-opus-5.5", thinking_level: high}
    cr-tests: {thinking_level: off}
    my-repo-subagent: "openrouter:z-ai/glm-5.2"   # a string sets the model only
```

Replace `<name>` with the name of a skill or subagent. An entry doesn't apply to a skill of that name that someone [uploaded for their own runs](https://docs.daivagent.com/dev/customization/agent-skills/#set-the-model-of-your-skill): `.daiv.yml` sets no model for it. A model or level [set on the page of a plugin's skill](https://docs.daivagent.com/dev/customization/plugins/#set-the-model-of-a-plugins-skill) wins over the entry for its full name here. For a given name, the model and the thinking level each resolve in this order, first step that sets the field wins, and a model from one step combines with a level from another:

- **A skill:**
  1. this repository's entry;
  1. the site's entry (on the skill's page);
  1. `metadata.model` and `metadata.thinking_level` in a built-in or global skill file (a repository skill's metadata is ignored);
  1. the run's model and thinking level.
- **A plugin's skill or command**, by its full name, such as `hookify:list`:
  1. the choice on its own page, in the plugin;
  1. this repository's entry;
  1. the site's entry, in `DAIV_AGENT_SKILL_MODELS`;
  1. the run's model and thinking level.
- **A code-review detector** (`cr-*`):
  1. this repository's entry;
  1. the site's entry;
  1. `model` and `thinking_level` in the detector's charter;
  1. the `code-review` skill's model and thinking level, resolved as above;
  1. the run's model and thinking level.
- **The explore subagent:**
  1. this repository's entry;
  1. the site's entry;
  1. its built-in model, `openrouter:anthropic/claude-haiku-5.5` (a model only);
  1. the run's thinking level, and the run's model when Haiku cannot be built.
- **The general-purpose subagent:**
  1. this repository's entry;
  1. the site's entry;
  1. the run's model and thinking level.
- **A custom subagent:**
  1. this repository's entry;
  1. the site's entry;
  1. `model` and `thinking_level` in its file;
  1. the run's model and thinking level.
- **A plugin's agent**, by its full name, such as `hookify:checker`:
  1. this repository's entry;
  1. the site's entry;
  1. [the model its `model` stands for](https://docs.daivagent.com/dev/customization/plugins/#the-model-an-agent-runs-on) (a model only);
  1. the run's model and thinking level.

A model picked for the run, `daiv-max`, or an exact model passed to the jobs API does not override a configured model. A thinking level set at any step beats the run's level, `daiv-max`'s included. The fallback models keep the site's fallback thinking level.

DAIV checks the values when a run uses them, not when the file loads, so a typo never drops the rest of `.daiv.yml`. An unknown `thinking_level` is dropped and logged as an error, and the rest of the entry still applies; so is a key other than `model` and `thinking_level`, such as a misspelled `thinking`. A model that can't be used falls back to the model the file declares (for a detector, then the `code-review` skill's model), else the run's model, not to the site entry, and DAIV logs the failure as an error. Only a model set on a plugin skill's page falls back to the entries after it. Names that match no skill or subagent are ignored. See [Agent skills](https://docs.daivagent.com/dev/customization/agent-skills/#run-a-skill-on-another-model) and [Subagents](https://docs.daivagent.com/dev/features/subagents/#subagent-model-precedence).
