---
description: "Slash commands and skills DAIV responds to in issue and merge or pull request comments, including /plan and /code-review, plus your own custom skills."
---

# Slash commands and skills

DAIV responds to slash commands in issue and merge or pull request comments, and some also work in the dashboard chat. Built-in commands have fixed behavior. **Skills** are packaged instructions that give DAIV expertise for a specific task. You invoke both the same way:

```text
@daiv /<command> [arguments]
```

Use `/help` to list everything available where you are.

## Built-in commands

These commands have fixed behavior:

| Command | Scopes | Description |
|---------|--------|-------------|
| `/help` | Issues, MRs/PRs, dashboard chat | Lists all available commands and skills |
| `/agents` | Issues, MRs/PRs, dashboard chat | Lists available subagents with descriptions |
| `/clear` | Issues, MRs/PRs | Resets the conversation context to start fresh |

### /help

```text
@daiv /help
```

Lists the slash commands and skills available in the current scope: the built-in commands, and the built-in and custom skills of the repository. It leaves out [disabled skills](#disabled-skills).

Only the answer in a chat also lists [your own skills](../customization/agent-skills.md#skills-for-your-own-runs). In issues and merge or pull requests, where everyone with access to the repository can read the answer, `/help` leaves them out, but you can still use them there.

### /agents

```text
@daiv /agents
```

Lists the available subagents with their names and descriptions. See [Subagents](subagents.md) for details.

### /clear

```text
@daiv /clear
```

Starts a fresh conversation context for the current issue or merge/pull request. Use it when DAIV's context is stale or DAIV starts drifting. The earlier conversation stays in the session's history; DAIV stops seeing it.

### In the dashboard chat

`/help` and `/agents` are also registered for the global scope, so they work in the dashboard chat too. Typing `/` in the chat composer, as the hint above a new session's empty message box says, opens a list of suggestions with those commands, the global skills, your own skills, and the skills and commands of [the plugins that are on](../customization/plugins.md#use-a-plugins-skills-and-commands). Per-repository skills do not appear there: they live in the repository's sandbox, which DAIV cannot read while the page renders. Disabled skills do not appear there either. Two of a new session's [starter tasks](sessions.md#starter-tasks) put `/plan` and `/code-review` in the box for you.

## Built-in skills

DAIV ships with these built-in skills:

| Skill | Description |
|-------|-------------|
| `/plan` | Explores the codebase in read-only mode and produces an implementation plan |
| `/code-review` | Reviews a merge/pull request for correctness, security, performance, structure, changed tests, and your repository's custom review rules |
| `/security-audit` | Audits code for security vulnerabilities, injection flaws, hardcoded secrets, and risks |
| `/init` | Analyzes the repository and generates or updates an `AGENTS.md` guidance file |
| `/skill-creator` | Guides you through creating a new custom skill |

An admin can disable any of them except `/plan`, for everyone (see [Turn a skill off or on](../customization/agent-skills.md#turn-a-skill-off-or-on)).

### /plan

```text
@daiv /plan implement rate limiting for the API
```

DAIV explores the codebase without making any changes and posts a detailed implementation plan. DAIV runs it automatically when it addresses an issue without the `daiv-auto` label (see [Issue addressing](issue-addressing.md)).

### /code-review

```text
@daiv /code-review
```

Reviews the current merge/pull request diff for correctness, security, performance, structure, changed tests (when the diff touches test files), and your repository's [custom review rules](pull-request-assistant.md#custom-review-rules). Posts numbered findings grouped by severity, as a single report comment.

How it scores on the ReviewBench benchmark, and at what cost, is on the [Benchmarks](../reference/benchmarks.md) page.

### /security-audit

```text
@daiv /security-audit
```

Performs a dedicated security scan of the code changes, looking for injection flaws, hardcoded secrets, authentication issues, and data handling risks.

### /init

```text
@daiv /init
```

Analyzes the repository structure and generates an `AGENTS.md` file: short, repository-specific guidance for AI coding agents, covering verified commands, a repository map, invariants and pitfalls, and where changes usually go. If the file already exists, `/init` updates it to cut duplication and low-signal text.

### /skill-creator

```text
@daiv /skill-creator
```

Walks you through creating a custom skill for your repository. See [Agent skills](../customization/agent-skills.md) for more on custom skills.

## Disabled skills

When you ask only for a skill that is disabled, DAIV doesn't start the agent. It answers:

```text
`/code-review` is disabled, so I didn’t run it. An admin can turn it on again.
```

For a skill of your own, the answer leaves out the second sentence, because you can turn it on yourself. When one run takes several requests, DAIV handles the others and says that the skill is disabled. A skill of the same name in the repository still runs.

## Turn off slash commands

Slash commands are on by default. To turn them off for a repository, add this to its `.daiv.yml`:

```yaml
slash_commands:
  enabled: false
```

[Repository configuration](../customization/repository-config.md#feature-toggles) lists every feature toggle.

## Create a custom command

A custom slash command is a skill: creating the skill registers the command, with no separate step. To create a command named `/my-command`:

1. Create `.agents/skills/my-command/SKILL.md`, starting with YAML frontmatter.
2. In a comment, invoke it with `@daiv /my-command`.

The command then appears in `/help` next to the built-in ones. [Agent skills](../customization/agent-skills.md) explains how to write a skill.
