# Sandbox environments

A sandbox environment is a named, reusable [sandbox](https://docs.daivagent.com/dev/features/sandbox/index.md) runtime: a base image, CPU and memory limits, an egress policy, encrypted environment variables, and the repositories it applies to. You define it once, and DAIV reuses it for every run, chat, scheduled job, and API or MCP call that lands in a matching repository.

An environment is how you give the agent a toolchain image, outbound network access to install dependencies, or a secret such as an API token or a private registry credential. When no environment matches a run (none selected, none bound to the repository, and no global default), the run has no sandbox and the agent gets no `bash` tool.

To manage environments, select **Settings** → **Sandbox environments** in the sidebar (`/dashboard/sandbox-envs/`). **Settings** is the cog beside your account at the bottom of the sidebar. **Global environments** lists the shared environments, and **My environments** lists yours. For admins these lists are the page's **Environments** view, beside a **Settings** view that [changes the sandbox settings](https://docs.daivagent.com/dev/features/sandbox/#change-the-sandbox-settings) for the whole site. Each row shows the environment's name and base image, the repositories it claims, its owner, and when DAIV uses it:

| State                    | When DAIV uses the environment                   |
| ------------------------ | ------------------------------------------------ |
| **Default**              | It is the [global default](#global-default).     |
| A number of repositories | A run targets one of the repositories it claims. |
| **When selected**        | Someone selects it for a run.                    |

You can act only on the environments you manage: select a row to change its environment, or open its **⋯** menu for every action.

## Scopes

An environment has one of two scopes:

| Scope      | Who sees it | Who manages it |
| ---------- | ----------- | -------------- |
| **User**   | Only you    | You            |
| **Global** | Everyone    | Administrators |

Any signed-in user creates, changes and deletes their own User environments. Only administrators create, change and delete Global environments, and only they can make one the default. Other users see Global environments in the list and can select them for a run. In the form, the **Scope** choice offers only **Personal** to other users, and offers **Shared with everyone** (a Global environment) to administrators as well.

When DAIV picks an environment for a repository, a User environment that claims the repository wins over a Global one, so you can override an organization-wide setup for the repositories you care about.

### Global default

One Global environment can be the default. DAIV falls back to it when no other environment matches a repository, and it supplies the CPUs, memory and environment variables that other environments leave unset (see [How an environment is resolved](#how-an-environment-is-resolved)). A fresh install seeds a global environment named **Default** with a base image, set as the default. With no global default, a run that matches no environment has no sandbox.

To make an environment the global default, as an administrator:

Changing the default replaces sandboxes

The default's settings flow into the effective runtime of every session that inherits from it, so making another environment the default replaces those sessions' sandboxes on their next turn, and anything installed in them or left uncommitted is lost.

1. In **Global environments**, find the environment.
1. Open its **⋯** menu and select **Make default**. The environment's state becomes **Default**.

You cannot delete the global default: DAIV shows `Set another global environment as default before deleting this one.` Make another environment the default first.

## Create an environment

You need a base image for the environment, such as `python:3.14`. To let the agent install dependencies, set **Network** to **On**, which allows the public [package registries](#package-registries). For anything else the agent must reach, such as a private registry, you also need the host names.

1. In the sidebar, select **Settings** → **Sandbox environments**.
1. Select **New environment**. The **New sandbox environment** drawer opens.
1. Fill in the fields in the table below, starting with **Name** and **Base image**.
1. Select **Save**. The drawer closes, and the environment appears in its list.

If a value isn't valid, the drawer stays open and moves to the first error. If you close the drawer with unsaved changes, DAIV asks before it discards them. The drawer can't be closed or edited while it saves.

| Field                     | What to enter                                                                                                                                                                                 |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Name**                  | A label of up to 80 characters, unique within its scope. Required.                                                                                                                            |
| **Description**           | Free text. Optional.                                                                                                                                                                          |
| **Scope**                 | **Personal** for a User environment, or **Shared with everyone** for a Global one. Only administrators see the second choice.                                                                 |
| **Base image**            | The image the sandbox runs, for example `python:3.14`, `node:22` or `ubuntu:24.04`. Required. It needs `tar` and `gzip`, which unpack the run's skills; a run on an image without them fails. |
| **Environment variables** | Name and value pairs for the sandbox, each plain or secret. See [Environment variables](#environment-variables).                                                                              |
| **Repositories**          | The repositories the environment claims, as `owner/repo` or `group/subgroup/repo`. See [Repository bindings](#repository-bindings).                                                           |
| **Network**               | **Off** (the default) or **On**. **On** shows the **Network access** section, with **Package registries** on. See [Network access and egress policy](#network-access-and-egress-policy).      |
| **Browser**               | **Off** (the default) or **On**. **On** lets the agent use a headless browser beside the sandbox, when the site's **Browser** setting is on too. See [Browser](#browser).                     |
| **Docker**                | **Off** (the default) or **On**. **On** gives the sandbox a Docker engine of its own, when the sandbox service supports it. See [Docker](#docker).                                            |
| **Resources**             | Expand it to set **Memory** and **CPUs**. Each is **Use default** or **Custom**.                                                                                                              |
| **Memory**                | A whole number of at least 1, with the unit **MiB** or **GiB**.                                                                                                                               |
| **CPUs**                  | A number of at least 0.25, in steps of 0.25.                                                                                                                                                  |

**Use default** leaves **Memory** or **CPUs** unset, so the value comes from the global default environment. If that sets none either, the [sandbox service's defaults](https://docs.daivagent.com/dev/getting-started/deployment/#sandbox-service) apply: no memory limit and 2 CPUs. On the global default itself, the option reads **Unconstrained** for **Memory** and **Service default** for **CPUs**. **Network**, **Browser** and **Docker** never come from the global default: each environment sets its own.

## Change an environment

Changing an environment replaces the sandbox

A change to the base image, memory, CPUs, environment variables, egress policy or **Docker** replaces the sandbox of every existing session that uses the environment, on that session's next turn. The new sandbox starts from the repository, so anything installed in the old one, and anything a stopped turn left uncommitted, is lost.

To change an environment:

1. In **Sandbox environments**, select the environment, or open its **⋯** menu and select **Edit**.
1. Change the fields, as in [Create an environment](#create-an-environment).
1. Select **Save**.

DAIV replaces a session's sandbox when the environment the turn resolves to differs from the one the sandbox started from. The comparison uses the environment merged over the global default, so switching the session to another environment, or changing the global default, replaces the sandbox too. DAIV updates a new git token on the running sandbox instead of replacing it, and does the same when you turn **Package registries** on or off while **Network** stays **On**.

## Delete an environment

Deleting cannot be undone

Deleting an environment destroys its stored environment variables and credentials. Sessions that recorded it fall back to the global default, which replaces their sandboxes on their next turn, and schedules pinned to it go back to **Auto**.

1. In **Sandbox environments**, open the environment's **⋯** menu and select **Delete**.
1. Select **Delete** to confirm.

## Environment variables

Each variable has a name and a value. A name is a shell identifier: letters, digits and underscores, not starting with a digit. An environment has at most 100 variables, and the encrypted values together may not exceed 32 KiB.

- Select **+ Add variable** to add a row, or **Paste .env** to import lines such as `KEY=value`. DAIV skips comments and blank lines, and you choose whether to merge (names that already exist are kept) or to replace all current variables.
- Set a row's toggle to **Secret** to hide its value. DAIV never shows a stored secret again: the dashboard shows the placeholder `keep existing`, and API and MCP responses show `******`. When you save, a secret keeps its stored value unless you type a new one.

The agent can read secret variables

**Secret** hides a value only in the dashboard and in API and MCP responses. In the sandbox it is an ordinary environment variable, which the agent and its commands can read (`printenv`) and leak into a file, a commit or a reply. To use a token for HTTP requests without exposing it, add it as a credential on an [allowed host](#allowed-hosts): the egress proxy adds it, and it never enters the sandbox.

DAIV encrypts the values with AES-256-GCM before it stores them and decrypts them when a run needs them, using `DAIV_ENCRYPTION_KEY` (see [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#external-url-and-encryption-key)). If the key changes and DAIV can no longer decrypt the stored values, the form refuses to save until you re-enter every secret value. Agent runs continue without the unreadable variables.

## Network access and egress policy

An environment with **Network** set to **Off** has no outbound network access. With **Network** set to **On**, the sandbox reaches only the hosts the **Network access** section allows, through the egress proxy of daiv-sandbox. The proxy can add a credential to a request, so a credential never enters the sandbox.

The egress proxy needs a CA certificate and key on the sandbox service (see [Deployment files](https://docs.daivagent.com/dev/reference/env-variables/#deployment-files)). Without them, a run that uses an environment with **Network** **On** stops instead of running with unrestricted network access.

DAIV runs git, including the push that publishes a run, from inside the sandbox. So DAIV always allows the run's git platform (GitLab or GitHub) and authenticates it with a short-lived token that the git platform mints at DAIV's request for the run, even when **Network** is **Off**. You never list it. Otherwise a **Network** **Off** environment stays isolated, and the git platform is opened only when the run holds a push token, so evaluation runs without one stay fully isolated.

### Package registries

**Package registries** lets commands install packages from public registries without listing each host. It is on when you set **Network** to **On** for an environment that had it **Off**, and off in an environment that already lists its own hosts. To see the hosts in the form, select **Registry hosts**:

| Group            | Hosts                                                                                                  |
| ---------------- | ------------------------------------------------------------------------------------------------------ |
| Python           | `pypi.org`, `files.pythonhosted.org`                                                                   |
| JavaScript       | `registry.npmjs.org`, `registry.yarnpkg.com`, `repo.yarnpkg.com`, `jsr.io`, `npm.jsr.io`, `nodejs.org` |
| Go               | `proxy.golang.org`, `sum.golang.org`, `storage.googleapis.com/proxy-golang-org-prod`                   |
| Rust             | `index.crates.io`, `static.crates.io`, `static.rust-lang.org`                                          |
| Ruby             | `rubygems.org`, `index.rubygems.org`                                                                   |
| PHP              | `packagist.org`, `repo.packagist.org`                                                                  |
| .NET             | `api.nuget.org`                                                                                        |
| GitHub downloads | `github.com`, `api.github.com`, `codeload.github.com`, `release-assets.githubusercontent.com`          |

The hosts accept `GET`, `HEAD` and `OPTIONS` only, so the agent can download packages but not publish them. Two kinds of path accept every method:

- The paths that `npm audit`, `yarn audit` and `composer audit` post to.
- `storage.googleapis.com/proxy-golang-org-prod`, the Google bucket that `proxy.golang.org` redirects large modules and Go toolchains to. The rest of `storage.googleapis.com` stays closed.

DAIV allows these paths only when the sandbox service reports version 1.0 or later, because an older one can open the whole host instead. Without them, audits and large Go downloads fail. The list ships with DAIV, so an upgrade can change it.

- **Your rules replace the list's.** When a rule under [Allowed hosts](#allowed-hosts) matches a registry's host, by name or by glob, only your rules apply to that host. The registry keeps the methods and credential you gave it, so its audit fails if you set it to **Read-only**.
- **Missing public registries.** Add the registry's host under **Allowed hosts**, and [open a feature request](https://github.com/srtab/daiv/issues/new?template=feature_request.yml) to have it added to the list.
- **Private registries.** Add the registry's host under **Allowed hosts**, with a credential if it needs one.
- **Git dependencies on GitHub.** `git clone` sends `POST` requests, so it fails for `github.com` unless GitHub is the run's git platform. To allow it, add `github.com` under **Allowed hosts** with **All methods**.
- **Unlisted hosts set to Allow.** Every host is already reachable, so the switch is hidden and has no effect.
- **System packages.** Commands don't run as root, so `apt install` fails whatever the network allows. Use a base image that has the packages.
- **Corepack and Yarn 4.** They ignore the sandbox's standard proxy variables. Under **Environment variables**, set `NODE_USE_ENV_PROXY` to `1`, and set `YARN_HTTP_PROXY` and `YARN_HTTPS_PROXY` to `http://127.0.0.1:3128`.
- **Java.** The list has no Java registry, because Maven does not work through the sandbox's proxy.

Read-only is not leak-proof

An agent misled by text it reads can still put data in the address of a download. `proxy.golang.org` is the clearest case: it fetches a module from the server its name points to, and that server sees the name. For a repository whose code must not leave, turn **Package registries** off and list only the hosts you trust.

### Allowed hosts

**Allowed hosts** lists one rule per host:

| Control                          | Meaning                                                                                                            |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| Host field                       | A host name or a glob such as `pypi.org` or `*.github.com`. Select **+ Add host** to add a rule.                   |
| **All methods** or **Read-only** | The HTTP methods the rule covers. **Read-only** covers `GET`, `HEAD` and `OPTIONS`.                                |
| **+ credential**                 | An HTTP header name, such as `Authorization`, and a value. The proxy adds the header to every request to the host. |

**Unlisted hosts** sets what happens to a request that matches no rule:

- **Deny** blocks it.
- **Allow** lets it through.

With **Network** **On**, the policy must permit something. DAIV rejects a policy that has no allowed host, turns **Package registries** off and sets **Unlisted hosts** to **Deny**, with `Network is On but the egress policy permits nothing. Turn on Package registries, add at least one allowed host, set Unlisted hosts to Allow, or switch Network to Off.` To block all general outbound traffic, set **Network** to **Off**. DAIV then stores no egress policy.

The proxy always inspects the TLS traffic of every reachable host, which is what lets it add credentials and enforce the method rules. You cannot turn that off.

DAIV encrypts credential values with AES-256-GCM before it stores them, and never sends them back to the browser or in an API or MCP response. A saved credential shows the placeholder `keep existing`, and saving keeps it unless you type a new value. An environment has at most 100 allowed-host rules and 100 credentials, and the encrypted credentials together may not exceed 32 KiB. A credential header name must be a valid HTTP header name, and its value cannot contain a line break.

If DAIV cannot decrypt an environment's egress credentials at run time, or its egress configuration is invalid, the run starts with no network access.

## Browser

With **Browser** set to **On**, runs in the environment get a headless browser beside the sandbox, as long as an administrator turned on the site's **Browser** setting. Changing the field never replaces a session's sandbox. In a session's **Environment** field, an environment's summary ends in `browser` when it is on. For what the browser needs and reaches, what it keeps between a session's runs, and its limits, see [Browser](https://docs.daivagent.com/dev/features/browser/index.md).

## Docker

With **Docker** set to **On**, each sandbox of the environment gets a Docker engine of its own, so the agent can run containers, build images, and use Compose or Testcontainers, for example to start the database your tests need. It is off by default. With it off, DAIV tells the agent not to use Docker.

Docker needs two things besides the field:

- **A sandbox service that supports it.** An operator registers a gVisor runtime for the engines and names it in `DAIV_SANDBOX_ENGINE_RUNTIME` on the sandbox service, as daiv-sandbox's [Docker in a session](https://github.com/srtab/daiv-sandbox#docker-in-a-session) describes. For admins, the page's **Settings** view shows whether the service supports Docker, under [**Docker in sandboxes**](https://docs.daivagent.com/dev/features/sandbox/#sandbox-service-status).
- **A base image with the `docker` CLI**, and with its Compose plugin if you use Compose.

When the service does not support Docker, the environment's runs start without it, and the environment form shows `The sandbox service does not support Docker, so this has no effect yet.` under **On**. A new sandbox also starts without Docker when the service does not answer whether it supports it, or cannot start the engine. The run that starts such a sandbox shows **without Docker** in its [**Setup** line](https://docs.daivagent.com/dev/features/sessions/#chat-workspace), and DAIV logs the cause at ERROR each time. A session's sandbox is replaced on its next turn when the service gains Docker, which gives it an engine, and when the service loses it.

What containers can reach and how long they last:

- **Network.** Pulls, builds and containers follow the environment's [network access](#network-access-and-egress-policy). With **Network** **Off** no image can be pulled. With **Unlisted hosts** on **Deny**, allow the image registry's hosts, which [**Package registries**](#package-registries) does not cover: for Docker Hub, `registry-1.docker.io`, `auth.docker.io`, `production.cloudfront.docker.com` and `production.cloudflare.docker.com`.
- **HTTPS from inside a container.** Containers and build steps trust the certificate authority of the egress proxy, with no change to the image, the Dockerfile or the command. HTTPS still fails certificate checks in clients with built-in roots or pinned certificates, and in the steps of a builder from `docker buildx create`.
- **HTTP between services.** Containers get the proxy's address in `HTTP_PROXY`, so services that call each other by name over HTTP need those names in `NO_PROXY`.
- **Files.** Only paths under `/workspace`, which holds the repository, can be bind-mounted into a container. Containers run as root by default, and the agent cannot edit or delete the files root writes there, so DAIV tells it to run such a container as its own user. DAIV [leaves out of its commits](https://docs.daivagent.com/dev/customization/repository-config/#what-daiv-doesnt-publish) the files it has no permission to read, and the run's reply names them.
- **Ports.** A published TCP port opens on the sandbox's `localhost`, where the agent's [browser](https://docs.daivagent.com/dev/features/browser/index.md) reaches it too. UDP ports and the ports of containers on the host network do not.
- **Lifetime.** The engine starts with the sandbox, and the first Docker command waits about 10 seconds for it. A command that times out leaves the containers it started running. Images, containers and volumes last until the sandbox is removed.
- **Resources.** The engine and its containers share limits of their own, set on the sandbox service and separate from the environment's **Memory** and **CPUs**.

In a session's **Environment** field, an environment's summary ends in `docker` when it is on.

## Repository bindings

The **Repositories** field lists the repositories the environment claims. To add one, type `owner/repo` or `group/subgroup/repo` and select **+ Add**. When a run targets a claimed repository and no environment is selected, DAIV picks this one (see [How an environment is resolved](#how-an-environment-is-resolved)).

A repository can be claimed by one environment per scope. For User environments, that means one of your own. DAIV rejects a binding that overlaps another environment of the same scope and names that environment. The same repository can still appear in one User environment and one Global environment, and the User one wins.

## How an environment is resolved

When a run is requested, DAIV picks its environment for each repository in this order, records the choice on the run, and a session keeps the environment of its first run:

1. **Selected environment.** An environment chosen for the run overrides everything below. See [Choose an environment for a run](#choose-an-environment-for-a-run).
1. **User binding.** Your User environment that claims the repository.
1. **Global binding.** A Global environment that is not the default and that claims the repository.
1. **Global default.** The Global environment marked as default.
1. **None.** The run has no sandbox, and the agent gets no `bash` tool.

```
flowchart TD
    A[Run requested for a repo] --> B{Environment<br/>selected?}
    B -- Yes --> Z[Use it]
    B -- No --> C{User env binds<br/>this repo?}
    C -- Yes --> Z
    C -- No --> D{Global env binds<br/>this repo?}
    D -- Yes --> Z
    D -- No --> E{Global default<br/>exists?}
    E -- Yes --> Z
    E -- No --> F[No sandbox]
```

Runs that a webhook starts, such as [issue addressing](https://docs.daivagent.com/dev/features/issue-addressing/index.md), skip step 2: DAIV does not match User environments for them, even when the author has a DAIV account. They start at step 3.

DAIV then merges the chosen environment over the global default to get the effective runtime. The chosen environment wins for the base image, memory and CPUs when it sets a value, and the global default fills the rest. The environment variables of both are combined, and the chosen environment's variables replace same-named ones of the default. The egress policy, **Browser** and **Docker** are the exceptions: they come from the chosen environment alone, so an environment with **Network** **Off** never inherits the default's policy.

The run starts from the recorded choice, so changing a binding afterwards moves no existing run. A run that a session's inbox starts, such as a [pipeline watch](https://docs.daivagent.com/dev/features/pipeline-watch/index.md) CI fix, uses the environment recorded on the session. For a run on behalf of someone else, such as a reply to another person's mention, DAIV never uses the session owner's User environment. It resolves one for that person instead: their own, a repository binding, or the global default. A session with no recorded environment, because its publishing run had none, it started before any environment existed, or its environment was deleted, runs on the global default.

## Choose an environment for a run

You do not have to bind an environment to a repository, because you can select one for a run. A selected environment always wins. Each surface has its own control, described on its page:

- The run composer and the chat workspace, in [Sessions](https://docs.daivagent.com/dev/features/sessions/index.md): the environment pill in the run composer, and the **Environment** field in the chat workspace. Both stay on **Auto** until you choose.
- A schedule, in [Scheduled jobs](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md): pin every run of the schedule to one environment.
- The `environment` field of `POST /api/jobs`, in the [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md).
- The `environment` argument of the `submit_job` tool, in the [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md), which also has the `list_environments` and `get_environment` tools to look environments up.

**Auto** means DAIV resolves the environment as above.

## Related pages

- **Sandbox**

  ______________________________________________________________________

  What the agent runs inside the sandbox, and the command policy that governs it.

  [Sandbox](https://docs.daivagent.com/dev/features/sandbox/index.md)

- **Scheduled jobs**

  ______________________________________________________________________

  Pin a sandbox environment to a recurring agent run.

  [Scheduled jobs](https://docs.daivagent.com/dev/features/scheduled-jobs/index.md)

- **Jobs API**

  ______________________________________________________________________

  Submit jobs over HTTP with an `environment` parameter.

  [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md)

- **MCP endpoint**

  ______________________________________________________________________

  Pick environments from Claude Code, Cursor, and other MCP clients.

  [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md)
