# Sandbox

The sandbox is the isolated runtime where DAIV's agent runs shell commands: tests, linters, dependency installs, build scripts and git inspection. [daiv-sandbox](https://github.com/srtab/daiv-sandbox/), a companion service, starts and manages it. The agent reaches it through the `bash` tool, and a command policy decides which commands it may run.

## What the agent can do

With a sandbox, the agent can:

- Run tests and linters to validate changes.
- Install and update dependencies (npm, pip, uv and others), which needs [network access](#prerequisites).
- Inspect git state (`git status`, `git diff`, `git log`).
- Execute build scripts and generators.
- Run any command that the [command policy](#command-policy) allows.

## Prerequisites

The agent runs commands only when it has a sandbox, and installs only when the sandbox has network access:

- **A base image.** A run has a sandbox only when its [sandbox environment](https://docs.daivagent.com/dev/features/sandbox-environments/index.md) sets a base image. When no environment matches the run (none selected, none bound to the repository, and no global default), the run has no sandbox and the agent gets no `bash` tool. A fresh install seeds a global **Default** environment, so a fresh install starts with a sandbox. See [How an environment is resolved](https://docs.daivagent.com/dev/features/sandbox-environments/#how-an-environment-is-resolved).
- **Network access for installs.** Installing or updating dependencies reaches package registries such as npm and PyPI. A sandbox has no outbound network access unless its environment has **Network** set to **On**, and it reaches the public registries through that environment's **Package registries** switch, so these commands fail until both are on. See [Package registries](https://docs.daivagent.com/dev/features/sandbox-environments/#package-registries).

## Sandbox session lifetime

A sandbox session works on the repository's code and keeps its state between commands, so the agent can install a dependency in one step and use it in the next.

When a run ends, whether it finished, failed or stopped, DAIV stops the sandbox session. The next turn of the same session restarts it, so what the agent installed is still there. When that turn acts for someone else, DAIV first clears the scratchpad (`/workspace/tmp`) and all the long tool results it saved in the sandbox, since they can hold text of a [skill](https://docs.daivagent.com/dev/customization/agent-skills/index.md) or a [plugin](https://docs.daivagent.com/dev/customization/plugins/index.md) that only the last person has. The turn starts from a fresh sandbox instead when the session's [environment changed](https://docs.daivagent.com/dev/features/sandbox-environments/#change-an-environment), when the turn doesn't have a plugin whose [hooks](https://docs.daivagent.com/dev/customization/plugins/#use-a-plugins-hooks) may have run in the old one, or when the sandbox service no longer has it.

## Command timeouts

Each command times out after 5 minutes. The agent can give a command it expects to run longer, such as a full test suite or a build, a longer timeout, up to the sandbox timeout (`DAIV_SANDBOX_TIMEOUT`, see [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#sandbox-client-side)). A sandbox timeout below 5 minutes lowers the default too. A timed-out command ends with exit code `124`.

The sandbox kills a timed-out command and every process it started. DAIV adds advice to its output: run it again with a larger timeout when there is room, or narrow it down.

## Command policy

Not every command is safe for an AI agent to run. DAIV checks each command against a command policy before it reaches the sandbox. A command DAIV cannot parse is blocked, and the agent gets the reason.

### Built-in rules

DAIV always blocks the following commands. No setting overrides them.

| Category                | Blocked commands                                                                                                                                                                                                                                                                                        |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Git history mutation    | `git commit`, `git push`, `git reset`, `git rebase`, `git merge` (except `git merge --no-commit --no-ff <ref>` with no flag that commits or fast-forwards, and `git merge --abort`), `git pull`, `git cherry-pick`, `git revert`, `git am`, `git reflog delete`, `git filter-branch`, `git filter-repo` |
| Branch switching        | `git checkout`, `git switch`                                                                                                                                                                                                                                                                            |
| Git index manipulation  | `git add`, `git stage`, `git hash-object`, `git update-index`, `git read-tree`, `git commit-tree`                                                                                                                                                                                                       |
| Destructive operations  | `git clean`, `git restore .`                                                                                                                                                                                                                                                                            |
| Branch and tag deletion | `git branch -D` and `git branch --delete`, `git tag -d` and `git tag --delete`                                                                                                                                                                                                                          |
| Git configuration       | `git config`                                                                                                                                                                                                                                                                                            |
| Platform CLI tools      | `gitlab`, `gh`, `python -m gitlab`                                                                                                                                                                                                                                                                      |

DAIV commits, pushes and manages branches through its own tools, so the sandbox is for everything else. DAIV pushes the branch the run started on, so the agent cannot switch branches and restores files with `git restore <path>` instead of `git checkout`.

The agent can still merge a branch in, for example to resolve a merge request's conflicts with its target branch. It runs `git merge --no-commit --no-ff <ref>` and resolves the conflicts, and DAIV commits the result as a merge commit at the end of the turn, listing the files that conflicted. If a conflicted file still contains conflict markers, DAIV commits and pushes nothing, and says so in its reply.

The policy checks every command in the invocation, including those in chains, pipelines, `if` and `case` statements, loops, subshells and functions. It looks past leading variable assignments, so `HUSKY=0 git commit` is blocked. It does not look inside command or process substitutions (`$(…)`, backticks, `<(…)`), variable expansions (`git $cmd`), `bash -c` or `eval` strings, or wrappers such as `env`, and it compares words exactly as written, so `/usr/bin/git push`, `\git push` and `git "push"` pass. It is a guardrail that stops the agent's plain invocations, not a security boundary.

### Global rules

An operator can block more commands with `DAIV_SANDBOX_COMMAND_POLICY_DISALLOW`, a JSON array such as `["curl", "npm publish"]`. See [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#sandbox-client-side) for the variable. Each entry is a command name followed by the arguments that must appear after it, in that order but not necessarily next to each other, so `npm publish` also blocks `npm run publish`.

- For `git`, the first argument must be the git subcommand itself: `git revert` blocks `git -C repo revert` but not `git log --grep revert`.
- When a git option the policy does not know comes before the subcommand, the rule matches its arguments anywhere, so an unfamiliar option cannot hide a blocked subcommand.
- Matching ignores case and the order of bundled short flags, so `rm -rf` also blocks `rm -fr`.

`DAIV_SANDBOX_COMMAND_POLICY_ALLOW` takes the same format and has no effect (see [Precedence](#precedence)).

The policy is global: there is no per-repository or per-environment policy. DAIV ignores a `sandbox.command_policy` section left in `.daiv.yml` from v2.0.0 without a warning, so move its `disallow` entries to `DAIV_SANDBOX_COMMAND_POLICY_DISALLOW`.

### Precedence

DAIV checks the rules in this order and stops at the first that applies:

1. **Built-in rules** always win and cannot be overridden.
1. **Configured disallow rules** from `DAIV_SANDBOX_COMMAND_POLICY_DISALLOW` cannot be overridden by an allow rule.
1. **Configured allow rules** from `DAIV_SANDBOX_COMMAND_POLICY_ALLOW` allow only what step 4 already allows, so they change nothing.
1. **Default**: every other command is allowed.

## Change the sandbox settings

Admins change how DAIV uses the sandbox service, for the whole site, in the **Sandbox environments** page's **Settings** view. It holds the timeout of sandbox requests, the API key DAIV sends to the service, and the [browser](https://docs.daivagent.com/dev/features/browser/index.md) switch with its memory and CPU limits. [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#sandbox-client-side) describes each setting, with its default and the `DAIV_SANDBOX_*` variable that sets the same value. A setting whose variable is set is locked in the view.

1. In the sidebar, select **Settings** → **Sandbox environments**.
1. At the top of the page, select **Settings**.
1. Change the fields.
1. Select **Save changes**. DAIV shows "Settings saved."

The view also shows the [sandbox service's status](#sandbox-service-status).

## Sandbox service status

The **Settings** view of the **Sandbox environments** page shows admins what the sandbox service reports about itself. DAIV asks the service when the view or the form of a sandbox environment opens, and when a run starts that can use the [browser](https://docs.daivagent.com/dev/features/browser/index.md), needs a sandbox with [Docker](https://docs.daivagent.com/dev/features/sandbox-environments/#docker), or reaches the [package registries](https://docs.daivagent.com/dev/features/sandbox-environments/#package-registries), and keeps the answer for 5 minutes, or for 1 minute when the service does not answer. No answer stops a run from starting.

- **Version.** DAIV requires daiv-sandbox 1.0 or later. While the service reports an older version, the view shows `DAIV requires daiv-sandbox 1.0 or later, and the sandbox service reports v0.6.1. Runs still start, but upgrade the sandbox service.`, with the reported version in place of `v0.6.1`, whatever the **Browser** setting. DAIV logs the same message at ERROR each time it asks. A version that does not read as a release number, such as a commit build's `sha-badc0cc`, gets no warning. The [deployment requirements](https://docs.daivagent.com/dev/getting-started/deployment/#requirements) name the sandbox image to run.
- **Sandbox runtime.** The container runtime of the sandbox node that answered: `runsc` is gVisor, and `runc` shares the host kernel with the code the agent runs. The sandbox uses `runsc` when Docker has gVisor registered, as the [deployment requirements](https://docs.daivagent.com/dev/getting-started/deployment/#requirements) describe.
- **Docker in sandboxes.** Whether the service can give a sandbox a Docker engine, for the environments that turn [Docker](https://docs.daivagent.com/dev/features/sandbox-environments/#docker) on: **Supported** or **Not supported**.
- **Clock warning.** When the node reports that timers in its sandboxes may fire early or late, for example because the host's clock source does not suit gVisor, the view shows `The sandbox service reports:` and the node's warning under **Browser**.

When the service does not answer, or does not report on its node, the view shows neither the runtime nor a clock warning. When the service does not answer, the view does not show **Docker in sandboxes** either.

## Sandbox configuration

A sandbox environment holds a sandbox's base image, CPUs, memory, network access and environment variables, not `.daiv.yml`. See [Sandbox environments](https://docs.daivagent.com/dev/features/sandbox-environments/index.md) to create one and to see how DAIV picks the environment for a run.
