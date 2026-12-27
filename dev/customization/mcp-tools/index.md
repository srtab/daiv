# MCP tools

[Model Context Protocol (MCP)](https://modelcontextprotocol.io/) tools extend DAIV's agent with access to external services. You manage MCP servers from one **MCP servers** page, in the sidebar's **Settings** menu. It lists the global servers that load in every run and your personal servers together. You can search them by name or URL, narrow them to **Global** or **Personal**, and select a server to open its page. Members see a global server's page read-only: they see which tools it loads, but not its URL, headers or health reason. Admins edit global servers there.

The DAIV app opens the connections itself at runtime, so no sidecar containers are required. DAIV skips a server that does not return its tools within the load timeout (see [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#mcp-tools)).

## Server settings

Each server is a row with these settings:

| Setting                    | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| -------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Name**                   | Unique slug of lowercase letters, digits and dashes, up to 80 characters. You cannot change it after you create the server. `new` and `test` are reserved.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| **Description**            | Optional text.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **When it loads** (status) | **Active** loads the server in every run (for a personal server, every run that acts as its owner). **On-demand** loads it only in runs that opt in: a chat, a hand-off or a schedule that switches it on in its [**Tools** menu](https://docs.daivagent.com/dev/customization/plugins/#switch-plugins-for-a-chat-a-hand-off-or-a-schedule), or a job with `mcp_overrides` in the [jobs API](https://docs.daivagent.com/dev/features/jobs-api/#request-fields). **Disabled** never loads it. On a member's personal server that you manage as an admin, it is the only setting you can change, and it applies when you select **Save changes**. |
| **Transport**              | **HTTP** (streamable HTTP) or **SSE**.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| **Server URL**             | The MCP endpoint, an `http` or `https` URL of up to 2,048 characters.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **Headers**                | HTTP headers sent to the server. Each header is a literal value, encrypted at rest, or an `env_ref`, the name of an environment variable that DAIV resolves at runtime.                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| **Tools**                  | Which of the server's tools the agent sees (see [Tool filtering](#tool-filtering)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |

Only admins choose the scope, with **Who it's for** on the new-server page: the first option makes a personal server and **Everyone** makes a global one. For a member, a new server is always personal.

The **Tools** card is empty until DAIV knows the server's tools. On a new server, or an existing one DAIV has not synced yet, they appear after a successful **Test connection**, and saving syncs them. Otherwise they appear once DAIV has synced them, and **Refresh tools** syncs them again. The card shows when the last sync ran and how many tools it found, and you can search it and show only the tools that are on or off.

### Tool filtering

Each tool has its own switch: the agent sees the tools that are on. **Turn on tools the server adds later** decides what happens to a tool the server adds after you saved:

- On: the agent sees it. DAIV stores the tools you switched off as a block list.
- Off: the agent does not see it. DAIV stores the tools you switched on as an allow list, which fails closed: a tool that disappears upstream stops being exposed.

You cannot switch every tool off: DAIV refuses with "Switch on at least one tool, or set the server to Disabled."

## Security

MCP connections bypass the sandbox egress proxy

MCP connections originate from the DAIV app and worker containers, so the sandbox egress proxy does not apply to them. Restrict outbound access at your network layer if you need to.

- DAIV encrypts header values at rest and never renders them back into the form. An `env_ref` header keeps the value out of the database entirely.
- Prefer allow-lists that exclude tools that change data, as the seeded Sentry filter does.

## Built-in servers

DAIV seeds two built-in servers that point at the official remote MCP endpoints. You can edit a built-in server's URL, headers and tools, but you cannot rename or delete it, only disable it.

| Server     | URL                                                                      | When it loads                                                | Tools                                             |
| ---------- | ------------------------------------------------------------------------ | ------------------------------------------------------------ | ------------------------------------------------- |
| `sentry`   | `https://mcp.sentry.dev/mcp?disable-skills=seer,docs,project-management` | **Disabled**, because the endpoint requires authentication   | Only the read-only tools are on                   |
| `context7` | `https://mcp.context7.com/mcp`                                           | **Active**, and works without credentials at low rate limits | Only `resolve-library-id` and `query-docs` are on |

### Enable the Sentry server

You need an admin account and a [Sentry User Auth Token](https://docs.sentry.io/account/auth-tokens/) with the read scopes `org:read`, `project:read`, `team:read` and `event:read`.

1. In the sidebar, select **Settings** → **MCP servers**.
1. Select the `sentry` server.
1. Under **Headers**, select **Add header**.
1. Enter `Authorization` as the header name.
1. Enter `Sentry-Bearer <your token>` as the value, and leave the mode as `literal`.
1. Select **Test connection**. DAIV reports how many tools it discovered.
1. Optional: under **Tools**, switch off the tools the agent should not see.
1. Under **When it loads**, select **Active**.
1. Select **Save changes**.

Replace `<your token>` with your Sentry token. `Sentry-Bearer`, not `Bearer`, is Sentry's scheme for passing an API token directly to its hosted MCP. To keep the token out of the database, set the header's mode to `env_ref` and enter the name of an environment variable that holds the whole `Sentry-Bearer <your token>` string.

### Raise the `context7` rate limits

You need an admin account and an API key from [context7.com/dashboard](https://context7.com/dashboard).

1. In the sidebar, select **Settings** → **MCP servers**.
1. Select the `context7` server.
1. Under **Headers**, select **Add header**.
1. Enter `CONTEXT7_API_KEY` as the header name.
1. Enter your API key as the value.
1. Select **Save changes**.

## Add a server

You can add any server that DAIV reaches over HTTP or SSE. A server that only speaks stdio needs a [bridge](#stdio-only-servers) first. Any member can add a personal server. Only admins can add a global one.

1. In the sidebar, select **Settings** → **MCP servers**.
1. Select **Add server**.
1. Enter a **Name**. As an admin, also choose **Who it's for**, personal or **Everyone**.
1. Choose a **Transport**.
1. Enter the **Server URL**.
1. Optional: select **Add header** and enter each header's name, mode and value.
1. Select **Test connection**. DAIV reports how many tools it discovered.
1. Optional: under **Tools**, switch off the tools the agent should not see.
1. Under **When it loads**, choose **Active**, **On-demand** or **Disabled**.
1. Select **Create server**.

**Test connection** fails after 5 seconds. A personal server's headers are always literal (see [Personal servers](#personal-servers)).

## Plugin servers

A [plugin](https://docs.daivagent.com/dev/customization/plugins/#use-a-plugins-mcp-servers) can bring MCP servers of its own. The **MCP servers** page lists each one as `plugin:<plugin>:<server>`, tagged **Plugin**, to whoever can see the plugin. Its page is read-only and links to the plugin: nobody can edit, delete or set the status of a plugin's server there, admins included. The plugin's owner sets the status on [the plugin's page](https://docs.daivagent.com/dev/customization/plugins/#use-a-plugins-mcp-servers).

A plugin's server can have the same name as another server, such as `context7`. Both load, and the agent tells their tools apart by name.

## Stdio-only servers

DAIV connects over HTTP and SSE only. To use a stdio-based MCP server, wrap it with a stdio-to-HTTP bridge in its own container, then [add the bridge's URL](#add-a-server) as a server. Run one bridge container per MCP server, so a failure in one does not affect another.

## Connect an on-premise Sentry

Sentry's hosted MCP serves only sentry.io. The official [`@sentry/mcp-server`](https://www.npmjs.com/package/@sentry/mcp-server) package is stdio-only, so for a self-hosted Sentry you expose it over HTTP yourself and point the `sentry` server's URL at it. You have two options.

### Bridge the stdio package

Any stdio-to-HTTP bridge works. This example uses [supergateway](https://github.com/supercorp-ai/supergateway).

Run the bridge in stateful mode

Pass `--stateful`. In stateless mode every tool call starts a fresh child process chain, which can exhaust the system's thread limit under concurrent load. Pass `--sessionTimeout` in milliseconds (`300000` works well) to clean up idle sessions.

1. Add the bridge to your Compose file:

   ```
   mcp-sentry:
     image: supercorp/supergateway:latest
     restart: unless-stopped
     command:
       - --stdio
       - "npx @sentry/mcp-server@latest --host=sentry.example.com"
       - --outputTransport
       - streamableHttp
       - --healthEndpoint
       - "/healthz"
       - --stateful
       - --sessionTimeout
       - "300000"
     environment:
       SENTRY_ACCESS_TOKEN: ${SENTRY_ACCESS_TOKEN}
     healthcheck:
       test: ["CMD", "wget", "--spider", "-q", "http://localhost:8000/healthz"]
       interval: 30s
       timeout: 5s
       retries: 3
       start_period: 30s
   ```

1. Set `SENTRY_ACCESS_TOKEN` in the environment that the Compose file reads.

1. Start the container.

1. In the sidebar, select **Settings** → **MCP servers**.

1. Select the `sentry` server.

1. Set **Server URL** to `http://mcp-sentry:8000/mcp`.

1. Under **Headers**, remove the `Authorization` header, because the bridge authenticates with its own `SENTRY_ACCESS_TOKEN`.

1. Select **Test connection**.

1. Under **When it loads**, select **Active**.

1. Select **Save changes**.

Replace `sentry.example.com` with your Sentry host. For a Sentry that serves plain HTTP, add `--insecure-http` to the `npx` command.

### Deploy Sentry's worker

The [sentry-mcp](https://github.com/getsentry/sentry-mcp) repository ships the open-source Cloudflare worker behind mcp.sentry.dev. Deploying your own instance gives you an HTTP endpoint without a bridge. Set the `sentry` server's URL to your worker, and keep the `Authorization: Sentry-Bearer <token>` header on it.

## Personal servers

Every member, admins included, can add personal MCP servers from the **MCP servers** page. **Add server** there creates a server that you own, unless you are an admin and choose **Everyone** under **Who it's for**. Personal servers use the same transports, tool filters and **Test connection** as global custom servers, with these differences.

**Where they load.** A personal server loads only in runs where DAIV knows whom the run acts as. Those are chat sessions, dashboard-started runs, jobs submitted through the API or MCP interface, and runs that a GitLab or GitHub event starts for a person who signed in to DAIV with that platform account (an issue label or mention, or a mention on a merge request a DAIV session owns). A session's CI fixes act as its owner, and a resumed delegation as the user who delegated. A mention on a merge request no session owns, or by someone who never signed in with that account, has no acting user, and DAIV loads **global servers only**.

**Header values are always literal.** A personal server's headers cannot be an `env_ref`, so a member cannot probe the DAIV host's environment through their own configuration.

**Public addresses only.** A personal server's host must resolve, and only to public addresses: never a private, loopback, link-local or Docker service address, and never a name reserved for local use, such as `localhost`, `.local` or `.internal`. DAIV checks the host when you save a new or changed URL, refusing one that does not resolve within 5 seconds, and again on every connection it opens, for **Test connection**, **Refresh tools** and runs, because the host's DNS can change after you save. When the `HTTP_PROXY`, `HTTPS_PROXY` or `ALL_PROXY` environment variable sends a request through a proxy, the proxy resolves the host, so DAIV checks it before each request instead; a host listed in `NO_PROXY` is connected to directly and checked on every connection. An admin can open internal networks to personal servers in the **Internal networks** group of [Site configuration](https://docs.daivagent.com/dev/reference/site-configuration/#setting-groups), or with [`DAIV_ALLOWED_INTERNAL_NETWORKS`](https://docs.daivagent.com/dev/reference/env-variables/#internal-networks): a host whose every address is public or in a listed network is accepted, whatever its name; loopback and link-local addresses never are. Otherwise, run an internal MCP server as a global server, which an admin adds. When DAIV refuses the address of a personal server that an admin saves, the error links to the **Internal networks** group.

**Name collisions.** A personal server cannot take a global server's name when you create it. If an admin later adds a global server with the same name, the global server wins while it is **Active** or **On-demand**: DAIV skips the personal server in every run, and the **MCP servers** page flags it with a **Shadowed by global** badge that names the global server.

**Admin oversight.** On the **MCP servers** page, admins have an owner filter, set to **Any owner** by default, that narrows the list to one member's or one service account's personal servers. Admins can open a person's personal server to disable, delete or refresh it. They cannot edit it or see its header values.

**Service accounts' servers.** A [service account](https://docs.daivagent.com/dev/getting-started/accounts/#service-accounts) has personal servers too, which load only in the runs its API keys submit. An admin adds one with **Add server** on the service account's page, where **Who it's for** shows the service account, locked: the **MCP servers** page offers no service account under **Who it's for**. DAIV records the service account as the server's owner and the admin as its creator. Every admin can edit a service account's servers, their connection and tools included, and disable, refresh or delete them; an edit never changes the owner. Their headers are stored values only, as on any personal server.

### Resolve a name collision

You cannot rename a server, so you delete the shadowed personal server and create it again under another name.

Deleting a server deletes its headers

DAIV removes the server and its stored headers permanently, and the form never shows header values. Keep the values somewhere else before you delete. A new server starts with no headers.

1. In the sidebar, select **Settings** → **MCP servers**.
1. Select the server that the list marks **Shadowed by global**, and note its settings. Have its header values from your own records, because the form never shows them.
1. Open the **More actions** menu and select **Delete**.
1. In the dialog, select **Delete**.
1. Select **Add server**.
1. Enter a **Name** that no global server uses, then re-enter the other settings and headers (see [Add a server](#add-a-server)).
1. Select **Create server**.

## Related pages

- [MCP endpoint](https://docs.daivagent.com/dev/features/mcp-endpoint/index.md): the reverse direction, which exposes DAIV itself as an MCP server so Claude Code, Cursor or Codex CLI can delegate to it.
- [Request Tracker triage](https://docs.daivagent.com/dev/integrations/rt/index.md): a worked example of DAIV driven from an external system.
- [Agent tools](https://docs.daivagent.com/dev/reference/agent-architecture/index.md): when MCP tools join the agent's tool set.
- [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/#mcp-tools): the MCP-related settings.
