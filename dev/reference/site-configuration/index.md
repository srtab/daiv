# Site configuration

Site Configuration is the admin-only page where you change DAIV's runtime behavior without redeploying. It groups settings by area and stores them in the database. You pick agent models, turn agent tools on or off and register LLM providers, unless an environment variable or Docker secret overrides the field.

## Open the configuration page

You need an account with the **admin** role. Members do not see Site Configuration, and a member who opens its address is denied access.

1. Sign in as an admin.
1. Open `/dashboard/configuration/`. DAIV redirects you to the first group, **General**, at `/dashboard/configuration/general/`.
1. Select a group. Each group is a page at `/dashboard/configuration/<group_key>/`, and an unknown key returns a 404. Three groups open a view of another page instead, and their address here redirects there: **Memory** opens the **Memory** page's **Settings** view, at `/dashboard/memory/settings/`, **Sandbox** opens the **Sandbox environments** page's **Settings** view, at `/dashboard/sandbox-envs/settings/`, and **Authentication** opens the **Users** page's **Sign-in** view, at `/accounts/users/sign-in/`.
1. Change the fields. A bar at the bottom of the page shows **Unsaved changes**.
1. Select **Save changes**. DAIV shows "Configuration saved." To go back to the saved values instead, select **Discard**.

If you open another page while you have unsaved changes, DAIV asks before it drops them.

Saving a group writes only that group's fields. A saved change takes effect immediately for the next read: the save commits in a transaction and clears the read cache when it commits. An agent run reads its settings once, when it starts, so a change applies from the next run. The read cache keeps a value for 5 minutes, which matters only for changes made outside this page, such as a direct database edit: they can take that long to appear.

## Setting groups

The configuration has the following groups, organized by category.

| Group                  | Category     | What it configures                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ---------------------- | ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **General**            | General      | The time zone DAIV reads and shows times in, an IANA name such as `Europe/Berlin` (default `Europe/Lisbon`, variable `DAIV_TIME_ZONE`). A saved zone applies from the next page, task and run. Schedules keep their clock times in the new zone and their next runs move; see [Time zone](https://docs.daivagent.com/dev/features/scheduled-jobs/#time-zone). The language of every reader who has not chosen one in **Preferences**, of the sign-in pages, and of what DAIV posts on GitLab and GitHub (default English, variable `DAIV_LANGUAGE`); see [Language](https://docs.daivagent.com/dev/reference/env-variables/#language).                                                                                                                                                                                                                                                                                                                                                                  |
| **Agent**              | AI tasks     | Primary, fallback and `daiv-max` models; their thinking levels; the agent recursion limit; the per-request LLM timeout and retry count (applied to every provider and model-backed task; an OpenAI-typed provider can set its own [response timeout](#provider-fields)); whether to suggest a context file (e.g. `AGENTS.md`) on new merge requests; whether to link sessions from merge requests; and **Subagent models**, the model and thinking level the general-purpose and explore subagents run on in every repository (see [Subagents](https://docs.daivagent.com/dev/features/subagents/#subagent-model-precedence)). An entry already stored for a skill or subagent that only repositories define is listed there too, so it can be changed or cleared. A skill's model and thinking level, and those of the code-review detectors, are set on the skill's page in **Skills** (see [Agent skills](https://docs.daivagent.com/dev/customization/agent-skills/#run-a-skill-on-another-model)). |
| **Commit & PR Writer** | AI tasks     | Primary and fallback models that generate commit messages and pull/merge request descriptions from diffs.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **Titling**            | AI tasks     | Primary and fallback models that generate session and run titles from prompts.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| **Memory**             | AI tasks     | Set on the **Memory** page: see [Turn memory on or off](https://docs.daivagent.com/dev/features/memory/#turn-memory-on-or-off) and [Change the memory settings](https://docs.daivagent.com/dev/features/memory/#change-the-memory-settings). Capture learnings from finished runs, consolidate them into a per-repository memory document, and inject them into future runs. The models that extract observations from each finished run's transcript and rewrite the memory document, the consolidation thresholds (minimum pending observations, maximum pending age, minimum interval), and the caps on the memory document's lines and bytes.                                                                                                                                                                                                                                                                                                                                                       |
| **Run classifier**     | AI tasks     | Primary and fallback models that classify each finished scheduled run's report into an envelope.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| **Providers**          | Models       | LLM provider records (slug, wire protocol, base URL, API key, extra headers and more) that every model field draws from. See [Providers](#providers).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| **Web Search**         | Agent tools  | Turn the web search tool on or off, pick DuckDuckGo, Tavily or SearXNG, set the maximum results, store the Tavily API key, and set the SearXNG search URL and timeout. See [Set up SearXNG](#set-up-searxng).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **Web Fetch**          | Agent tools  | Turn the web fetch tool on or off, choose the primary and fallback models that answer the agent's questions about fetched pages, or pick **Off** to go without a fallback, set the cache TTL, timeout and maximum content size, and define per-domain auth headers.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| **Internal networks**  | Agent tools  | Internal networks, one per line in CIDR notation, that web fetch and the MCP servers of members and plugins may reach besides public addresses. Every member can then reach them through those tools. See [Internal networks](https://docs.daivagent.com/dev/reference/env-variables/#internal-networks).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **Sandbox**            | Runtime      | Set on the **Sandbox environments** page: see [Change the sandbox settings](https://docs.daivagent.com/dev/features/sandbox/#change-the-sandbox-settings). Sandbox request timeout, the sandbox API key, and the [browser](https://docs.daivagent.com/dev/features/browser/index.md) switch with its memory limit, in MiB or GiB, and its CPU limit. The view also shows what the sandbox service reports: a warning while it is older than daiv-sandbox 1.0, whether it supports [Docker](https://docs.daivagent.com/dev/features/sandbox-environments/#docker), the **Sandbox runtime** and any clock warning (see [Sandbox service status](https://docs.daivagent.com/dev/features/sandbox/#sandbox-service-status)).                                                                                                                                                                                                                                                                                |
| **Jobs**               | Runtime      | Per-user rate limit for [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) submissions (e.g. `20/hour`), how many repositories one shared session can hold (default `5`), and the [hand-off limit](https://docs.daivagent.com/dev/reference/env-variables/#jobs-api): how many repositories one hand-off, job submission, schedule or schedule template can take (default `20`, from 1 to 100).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| **Pipeline Watch**     | Runtime      | Watch CI on merge requests DAIV publishes and try to fix failures, and how many fix attempts (at least 1) to spend on one merge request before handing back.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| **Rocket Chat**        | Integrations | Offer Rocket.Chat as a notification channel, with the instance URL, the Rocket.Chat account's ID and auth token.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| **Telegram**           | Integrations | Offer Telegram as a notification channel, with the bot token from @BotFather. See [Set up Telegram](#set-up-telegram).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **Authentication**     | Integrations | Set in the **Users** page's **Sign-in** view: see [Turn on OAuth login](#turn-on-oauth-login). OAuth login with your Git platform: the login toggle, open signup, the OAuth client ID and secret and, for GitLab, the instance URLs.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

## How environment variables and the UI interact

Each configurable field resolves through three tiers, highest first:

1. **Environment variable or Docker secret.** When set, the matching field is **locked**: the page shows a "Locked by environment variable" tooltip and you cannot edit the field.
1. **Database value.** The value you save here, when it is not empty.
1. **Built-in default.** The value DAIV ships with.

A value you save here takes effect only if no environment variable overrides it. If you leave a field blank, DAIV falls back to the environment variable, if any, and then to the built-in default. To keep a field editable, leave its variable unset rather than set to an empty value: an empty variable still locks the field.

The environment variable for a field is `DAIV_<FIELD_NAME>`; for example, `agent_recursion_limit` maps to `DAIV_AGENT_RECURSION_LIMIT`. The **Authentication** fields are the exception and map to the `ALLAUTH_*` variables:

| Field              | Environment variable        |
| ------------------ | --------------------------- |
| OAuth client ID    | `ALLAUTH_CLIENT_ID`         |
| Auth Client Secret | `ALLAUTH_CLIENT_SECRET`     |
| GitLab URL         | `ALLAUTH_GITLAB_URL`        |
| GitLab server URL  | `ALLAUTH_GITLAB_SERVER_URL` |

[Environment variables](https://docs.daivagent.com/dev/reference/env-variables/index.md) lists every variable with its default, and marks the ones that are env-only.

## Secrets

DAIV stores the secret fields of these groups encrypted in the database: the **Web Search API key**, **Sandbox API key**, **Auth Client Secret**, **Rocketchat Auth Token**, **Telegram Bot Token**, each provider's **API key** and the per-domain web fetch header values. [External URL and encryption key](https://docs.daivagent.com/dev/reference/env-variables/#external-url-and-encryption-key) lists everything DAIV encrypts. DAIV never shows a stored secret again: it shows a masked hint. Type a new value over a stored secret to replace it, leave the field blank to keep it, or select **Clear** to remove it. The key comes from `DAIV_ENCRYPTION_KEY`.

## Providers

The **Providers** group holds the LLM providers DAIV can call. Every model field in the other groups draws its models from the providers you enable here, and a model is written as `<slug>:<model-name>`; [LLM providers](https://docs.daivagent.com/dev/getting-started/llm-providers/index.md) explains how a model spec picks its provider.

DAIV creates four built-in providers the first time it runs: `anthropic`, `openai`, `google_genai` and `openrouter`, listed under **Built-in**. Their slug and provider type are locked, and you cannot delete them, but you can set their API keys and base URLs and turn them on or off. A built-in provider whose key was not seeded starts disabled; see [the LLM provider variables](https://docs.daivagent.com/dev/reference/env-variables/#llm-providers) for how the keys are seeded. You add any other provider under **Custom**, for example a vLLM, llama.cpp or LiteLLM server or an internal gateway.

### Provider fields

| Field                          | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Slug**                       | The prefix of `<slug>:<model-name>`. It starts with a lowercase letter, holds lowercase letters, digits, `-` and `_`, and has at most 32 characters. `google` is reserved. It cannot change after creation: delete the provider and add it again to change it.                                                                                                                                                                                                                                                                                                                                                                                 |
| **Display name**               | The name shown in the list. It has at most 64 characters.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| **Provider type**              | The wire protocol: OpenAI, Anthropic, Google Gemini or OpenRouter.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| **Base URL**                   | The endpoint to call instead of the provider's default, with an `http` or `https` scheme. For an OpenAI-typed server, include the version segment, for example `/v1`: DAIV warns when it is missing, because requests would reach the wrong route.                                                                                                                                                                                                                                                                                                                                                                                             |
| **API key**                    | The credential for the endpoint, stored encrypted.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| **Extra headers (JSON)**       | A JSON object of additional request headers, for example `{"X-Foo": "bar"}`. Header values must be strings. Headers the agent manages itself take precedence.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **Enabled**                    | Whether models can use the provider. Enabling a provider needs an API key.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| **Use Responses API**          | Applies to OpenAI-typed providers only. Turn it on for servers that expose `/v1/responses`, and leave it off for servers that offer only `/v1/chat/completions`, such as most vLLM, llama.cpp and LiteLLM setups.                                                                                                                                                                                                                                                                                                                                                                                                                              |
| **Send reasoning effort**      | Off by default. Applies to OpenAI-typed providers only. Sends the thinking level as `reasoning_effort` to models whose name DAIV does not know as an OpenAI thinking model. The ones it knows get the level with this off too. The level goes out as `low`, `medium`, `high` or `xhigh`, with `minimal` sent as `low`. Leave it off for a server that rejects the parameter.                                                                                                                                                                                                                                                                   |
| **Maximum output tokens**      | Empty by default, which leaves the limit to the server. Applies to OpenAI-typed providers only. Caps each reply of every model on the provider, reasoning included. It goes out as `max_completion_tokens`, or as `max_output_tokens` with **Use Responses API** on. The cap must fit the smallest model on the provider, because some servers reject one above a model's output limit or context window. For a model whose output limit DAIV knows, such as `gpt-4.1`, it sends that limit when the cap is higher.                                                                                                                            |
| **Response timeout (seconds)** | Empty by default, which uses the site-wide request timeout. Applies to OpenAI-typed providers only. Sets how long DAIV waits for the server to start a reply, and then for each next part of it. Opening a streamed reply, retries included, has to fit in this time, or in 120 seconds if that is longer. A higher value also means a longer wait before a fallback model takes over when the server is down. Web fetch keeps its own 60-second limit.                                                                                                                                                                                        |
| **Maximum concurrent calls**   | Empty by default, which sets no limit. Applies to OpenAI-typed providers only. Sets how many model calls DAIV makes to the provider at once, over all its worker and app processes. Further calls wait, and the one that has waited longest goes next. The wait has no limit of its own and does not count toward the response timeout. The exceptions are session titles, run classification and `web_fetch` answers: after 10 seconds they go ahead over the limit, so notifications and page reads are not held up for long. A change applies to runs that start after it. While DAIV cannot reach Redis, it makes calls without the limit. |
| **Verify TLS certificates**    | On by default. Applies to OpenAI- and OpenRouter-typed providers only: for the others, DAIV warns that turning it off has no effect.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |

A model field anywhere in the configuration is rejected on save when its provider is disabled or has no API key, with a message that points you to the **Providers** group.

### Provider health banner

While a provider is out of credits, has hit the spending limit on its key or is rejecting its API key, DAIV shows a red banner at the top of every page for admins. It names the provider and the model that failed, says since when, and links to the **Providers** group. Runs that use the failing model fail with a message that names the provider and the cause, or fall back to the fallback model if one is set. Rate limits and provider outages do not raise the banner.

The banner clears when any of these happens:

- A request to the failing model succeeds. When the provider rejected its key, a successful request to any of its models clears it.
- You save the provider settings.
- 24 hours pass without a new failure.

### Add a custom provider

Add a provider to use models from a server other than the four built-in providers. You need the admin role, the endpoint's URL and its API key.

1. In **Configuration** → **Providers**, select **Add custom provider**.
1. In **Slug**, enter the model prefix.
1. In **Display name**, enter the name to show in the list.
1. In **Provider type**, choose the wire protocol the server speaks.
1. In **Base URL**, enter the endpoint's URL.
1. In **API key**, enter the key.
1. Select **Save changes**.
1. Use `<slug>:<model-name>` wherever a model is specified, with `<slug>` replaced by the slug and `<model-name>` by a model the endpoint serves.

Warning

Turn off **Verify TLS certificates** only for self-hosted endpoints behind an internal or self-signed CA. Without verification, the connection is open to man-in-the-middle attacks. Mount the CA certificate into the DAIV containers instead when you can.

## Set up SearXNG

Warning

SearXNG forwards queries to its upstream search engines. Self-hosting does not keep the query text local, and a query can contain repository code or other private information.

By default, web search uses DuckDuckGo. To send the agent's searches to a SearXNG instance instead, you need:

- A SearXNG instance that the DAIV app and workers can reach without authentication, and that allows JSON responses: `json` is in `search.formats` of its settings, for example `[html, json]`.
- The complete search endpoint, for example `https://search.example.com/search`, or `https://search.example.com/searxng/search` when SearXNG runs under a prefix. It must use `http` or `https` and hold no credentials, query string or fragment.
- In **Configuration** → **Web Search**, set **Web search engine** to **SearXNG**.
- Enter the endpoint in **SearXNG search URL**.
- Optionally, set **SearXNG request timeout**, from 1 to 120 seconds. The default is 15 seconds.
- Select **Save changes**.

Leave the Tavily API key as it is: SearXNG does not use it. The existing maximum results and web search switch apply to SearXNG too. To configure it from the environment instead, set `DAIV_WEB_SEARCH_ENGINE`, `DAIV_WEB_SEARCH_SEARXNG_URL` and `DAIV_WEB_SEARCH_SEARXNG_TIMEOUT_SECONDS`; see [Web search](https://docs.daivagent.com/dev/reference/env-variables/#web-search).

DAIV sends a `GET` request with `q` and `format=json` and does not follow redirects, so enter the final endpoint. Chat, GitLab and GitHub runs and other agent entry points share the web search tool, and the model decides when to call it. DAIV itself makes the request, so it does not need an opening in a sandbox environment's egress policy. DAIV keeps HTTPS certificate verification on. A failed search reaches the agent as a tool failure, not as an empty result.

### Allow DAIV through the SearXNG limiter

DAIV sends `Accept-Language: en`, which SearXNG's header checks expect. If the SearXNG limiter (`server.limiter`) is on, it can still answer automated requests with HTTP 429. To exempt DAIV, add its source address to `/etc/searxng/limiter.toml`:

```
[botdetection.ip_lists]
pass_ip = ["192.0.2.10"]
```

Replace `192.0.2.10` with the address SearXNG sees for the DAIV app and workers, or with a narrow trusted subnet. The list exempts those clients from bot detection, so keep it narrow rather than turning the limiter off. For pass lists and reverse-proxy client addresses, see the [SearXNG limiter documentation](https://docs.searxng.org/admin/searx.limiter). For the JSON format setting and the endpoint contract, see the [SearXNG Search API](https://docs.searxng.org/dev/search_api.html).

## Turn on OAuth login

OAuth login lets users sign in with their Git platform account. You need an OAuth app on that platform: see [Create the OAuth app](https://docs.daivagent.com/dev/getting-started/accounts/#create-the-oauth-app).

1. In the sidebar, select **Settings** → **Users**.
1. At the top of the page, select **Sign-in**.
1. Turn on the toggle next to **Authentication**. It is the **Enable OAuth login** setting, and DAIV hides the other fields while it is off.
1. Enter the **OAuth client ID** and the **Auth Client Secret**. Enter both: DAIV rejects a save that sets only one.
1. On GitLab, set **GitLab URL** to the address your users' browsers open. If DAIV reaches GitLab at a different address, such as one inside a Docker network, set **GitLab server URL** to it. GitHub installs do not show these two fields.
1. Optionally, turn on **Open social signup** to let anyone who authenticates through the Git platform create an account. When it is off, only users an admin created can sign in.
1. Select **Save changes**. DAIV shows "Settings saved."

The `CODEBASE_CLIENT` setting decides which fields the view shows and which provider DAIV offers. DAIV creates no accounts through standard email signup, which is off.

## Set up Telegram

You need a bot token from [@BotFather](https://t.me/botfather), and a `DAIV_EXTERNAL_URL` that Telegram can reach.

Warning

Give each DAIV instance its own bot. Telegram allows one webhook per bot, so if a second instance uses the same token, the webhook moves to it and the first instance stops receiving Telegram's updates, including the connect handshake. DAIV's reconcile job logs the URL it finds but cannot prevent this.

1. In **Configuration** → **Telegram**, turn on the toggle next to the group title. It is the **Enable Telegram** setting, and DAIV hides the group's other fields while it is off.
1. Enter the token in **Telegram Bot Token**.
1. Select **Save changes**.

DAIV checks a typed token with Telegram when you save. It rejects a token Telegram refuses, and saves a token it could not check because Telegram was unreachable, with a warning, so an outage does not block an unrelated edit. The group then shows the bot username. Users connect their account from the notification channels page; see [Notifications](https://docs.daivagent.com/dev/features/notifications/index.md).

## Telegram derived values

You type only the bot token. DAIV derives the rest:

- **Bot username.** DAIV reads it from Telegram with `getMe` when you save the group, and again in a reconcile job that runs every 15 minutes. The page shows it read-only, because a hand-typed username that disagrees with the token breaks the connect link without any visible error. An empty value means the derivation has not run yet.
- **Webhook secret.** DAIV generates it, stores it encrypted and sends it to Telegram when it registers the webhook. You never see it or type it. The webhook rejects every update until the secret exists, so a blank value means the sync has not finished.

Saving is not the only trigger: the reconcile job compares the webhook Telegram has registered with the desired URL and registers it again when they differ. That brings an instance configured only through `DAIV_TELEGRAM_BOT_TOKEN` and `DAIV_TELEGRAM_ENABLED`, which may never open this page, into line, and it recovers a webhook that Telegram disabled after repeated failures.

Turning Telegram off keeps the stored webhook secret. If you turn it off with no bot token available, because you cleared it or never set it while a webhook was registered, DAIV cannot remove the webhook and shows a warning: remove it in BotFather, or restore the token and turn the channel off again. A group that never had a webhook registered saves without a warning.

## Related pages

- **Environment variables**

  ______________________________________________________________________

  Every supported variable, its default, and which settings the UI manages.

  [Environment variables](https://docs.daivagent.com/dev/reference/env-variables/index.md)

- **LLM providers**

  ______________________________________________________________________

  How model prefixes resolve and how to mix providers.

  [LLM providers](https://docs.daivagent.com/dev/getting-started/llm-providers/index.md)

- **Deployment**

  ______________________________________________________________________

  Run DAIV with Docker, including the required secrets.

  [Deployment](https://docs.daivagent.com/dev/getting-started/deployment/index.md)
