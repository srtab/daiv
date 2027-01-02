# Environment variables

This page lists the environment variables DAIV reads, with the default and an example for each. Use it to find the variable for a setting, or to check a default you rely on.

In the tables, marks a sensitive variable (an API key, password or token) that you should provide as a Docker secret or from a secure credential manager, and marks a variable you must set.

[Site configuration](https://docs.daivagent.com/dev/reference/site-configuration/index.md) can change many of these settings at runtime. A variable that has a Site Configuration field overrides the stored value and locks the field; [How environment variables and the UI interact](https://docs.daivagent.com/dev/reference/site-configuration/#how-environment-variables-and-the-ui-interact) gives the order. Variables marked *env-only* have no field there. The provider API key variables are a different case: DAIV reads them once, as [LLM providers](#llm-providers) explains.

## Core

### Django

| Variable                     | Description                                                              | Default              | Example                 |
| ---------------------------- | ------------------------------------------------------------------------ | -------------------- | ----------------------- |
| `DJANGO_DEBUG`               | Toggle Django debug mode                                                 | `False`              | `True`                  |
| `DJANGO_SECRET_KEY`          | Secret key for Django                                                    | *(none)*             | `super-secret-key`      |
| `DJANGO_ALLOWED_HOSTS`       | Comma-separated list of allowed hosts                                    | `*`                  | `example.com,localhost` |
| `DJANGO_SESSION_COOKIE_NAME` | Name of the session cookie; give each instance on one host its own       | `__Secure-sessionid` | `__Secure-sessionid-1`  |
| `DJANGO_TRUSTED_PROXY_COUNT` | Number of reverse proxies in front of DAIV that add to `X-Forwarded-For` | `1`                  | `0`                     |

`DJANGO_ALLOWED_HOSTS` limits the hosts that can reach DAIV. The default `*` allows any host, so list the host DAIV runs on to restrict it.

`DJANGO_TRUSTED_PROXY_COUNT` tells DAIV which `X-Forwarded-For` entry holds the client's address, for the sign-in and OAuth client registration rate limits. The default `1` matches one proxy, such as the [Nginx setup](https://docs.daivagent.com/dev/getting-started/deployment/#put-daiv-behind-nginx). Set it to `0` when clients reach DAIV directly, or clients can pick the address they are limited by. With too low a count, every client behind the extra proxies shares one limit; with too high a count, sign-in fails.

Warning

Do not turn on `DJANGO_DEBUG` in production. It exposes sensitive information and breaks the security of the application.

Warning

Keep `DJANGO_SECRET_KEY` stable and backed up. Unless you set `DAIV_ENCRYPTION_KEY`, DAIV derives the key that encrypts stored secrets from it, so a lost or changed `DJANGO_SECRET_KEY` makes every stored secret unreadable. See [External URL and encryption key](#external-url-and-encryption-key).

### Uvicorn

| Variable       | Description                     | Default   | Example   |
| -------------- | ------------------------------- | --------- | --------- |
| `UVICORN_HOST` | Host to bind the Uvicorn server | `0.0.0.0` | `0.0.0.0` |
| `UVICORN_PORT` | Port to bind the Uvicorn server | `8000`    | `8000`    |

### Database

| Variable                 | Description                                                                   | Default     | Example      |
| ------------------------ | ----------------------------------------------------------------------------- | ----------- | ------------ |
| `DB_NAME`                | Database name                                                                 | *(none)*    | `daiv`       |
| `DB_USER`                | Database user                                                                 | *(none)*    | `daiv_admin` |
| `DB_PASSWORD`            | Database password                                                             | *(none)*    |              |
| `DB_HOST`                | Database host                                                                 | `localhost` | `db`         |
| `DB_PORT`                | Database port                                                                 | `5432`      | `5432`       |
| `DB_SSLMODE`             | PostgreSQL SSL mode                                                           | `require`   | `prefer`     |
| `DB_POOL_MAX_SIZE`       | Maximum size of a connection pool                                             | `15`        | `30`         |
| `DB_KEEPALIVES_IDLE`     | Seconds a pooled connection may sit idle before a TCP keepalive probe is sent | `60`        | `120`        |
| `DB_KEEPALIVES_INTERVAL` | Seconds between TCP keepalive probes on a pooled connection                   | `10`        | `10`         |
| `DB_KEEPALIVES_COUNT`    | Unanswered keepalive probes before a pooled connection is considered dead     | `5`         | `5`          |

### Redis

| Variable                              | Description                                                                                                                                                                                                                                                                  | Default                     | Example                |
| ------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------- | ---------------------- |
| `DJANGO_REDIS_URL`                    | Redis connection URL for cache (DB 0)                                                                                                                                                                                                                                        | *(none)*                    | `redis://redis:6379/0` |
| `DJANGO_REDIS_SESSION_URL`            | Redis connection URL for sessions (DB 1)                                                                                                                                                                                                                                     | Value of `DJANGO_REDIS_URL` | `redis://redis:6379/1` |
| `DJANGO_REDIS_CHECKPOINT_URL`         | Redis connection URL for LangGraph checkpoints. Needs Redis 8 or later and database `0`, the only one Redis search can index                                                                                                                                                 | Value of `DJANGO_REDIS_URL` | `redis://redis:6379/0` |
| `DJANGO_REDIS_CHECKPOINT_TTL_MINUTES` | TTL in minutes for LangGraph checkpoint data, the agent's working copy; an expired session resumes from its database archive. Each write expires on its own, so the agent no longer sees the oldest messages of a thread active for longer than this; the archive keeps them | `10080` (7 days)            | `1440`                 |

### Sentry

| Variable                      | Description                                                                                                | Default  | Example      |
| ----------------------------- | ---------------------------------------------------------------------------------------------------------- | -------- | ------------ |
| `SENTRY_DSN`                  | Sentry DSN                                                                                                 | *(none)* |              |
| `ENVIRONMENT`                 | Deployment environment name, reported to Sentry as the event environment                                   | *(none)* | `production` |
| `SENTRY_DEBUG`                | Enable Sentry debug mode                                                                                   | `False`  | `True`       |
| `SENTRY_ENABLE_LOGS`          | Send `INFO` and higher log records to Sentry Logs                                                          | `False`  | `True`       |
| `SENTRY_TRACES_SAMPLE_RATE`   | Sentry traces sample rate                                                                                  | `0.0`    | `1.0`        |
| `SENTRY_PROFILES_SAMPLE_RATE` | Share of processes that profile while a sampled trace runs                                                 | `0.0`    | `1.0`        |
| `SENTRY_SEND_DEFAULT_PII`     | Send user details, client IPs, cookies, database query values and LLM and MCP inputs and outputs to Sentry | `False`  | `True`       |
| `NODE_HOSTNAME`               | Node hostname, reported to Sentry as the event server name                                                 | *(none)* |              |
| `SERVICE_NAME`                | Service name, reported to Sentry as the `service_name` tag                                                 | *(none)* |              |

### Logging

| Variable               | Description          | Default   | Example |
| ---------------------- | -------------------- | --------- | ------- |
| `DJANGO_LOGGING_LEVEL` | Django logging level | `WARNING` | `DEBUG` |

### Monitoring (LangSmith)

| Variable             | Description              | Default                           | Example                              |
| -------------------- | ------------------------ | --------------------------------- | ------------------------------------ |
| `LANGSMITH_TRACING`  | Enable LangSmith tracing | `false`                           | `true`                               |
| `LANGSMITH_PROJECT`  | LangSmith project name   | `default`                         | `daiv-production`                    |
| `LANGSMITH_API_KEY`  | LangSmith API key        | *(none)*                          | `lsv2_pt_...`                        |
| `LANGSMITH_ENDPOINT` | LangSmith API endpoint   | `https://api.smith.langchain.com` | `https://eu.api.smith.langchain.com` |

The LangSmith variables also accept the `LANGCHAIN_` prefix, for example `LANGCHAIN_TRACING_V2` and `LANGCHAIN_API_KEY`. `LANGSMITH_API_KEY` also accepts a Docker secret through the `_FILE` suffix. For setup, see [Monitoring](https://docs.daivagent.com/dev/reference/monitoring/index.md).

### Time zone

| Variable         | Description                                                                                                                         | Default         | Example         |
| ---------------- | ----------------------------------------------------------------------------------------------------------------------------------- | --------------- | --------------- |
| `DAIV_TIME_ZONE` | The IANA time zone DAIV reads and shows times in: schedule times, day boundaries such as **Today**, and the date the agent is given | `Europe/Lisbon` | `Europe/Berlin` |

The zone can also be set in **Configuration** → **General**, and `DAIV_TIME_ZONE` locks that field. A value that is not an IANA time zone name, such as `Mars/Olympus`, stops DAIV from starting, and the error names the value.

A time you give without an offset, such as a schedule's run time, the `run_at` of the MCP `schedule_job` tool or the value of `create_api_key --expires-at`, is read in that zone. Add an offset, for example `+00:00`, to give a time in another zone.

When the zone changes, schedules keep their clock times and their next runs move: a daily schedule at 09:00 runs at 09:00 in the new zone. [Time zone](https://docs.daivagent.com/dev/features/scheduled-jobs/#time-zone) says how a change moves each kind of schedule.

### Language

| Variable        | Description                                                                                                                                                                                                                                               | Default | Example |
| --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- | ------- |
| `DAIV_LANGUAGE` | The instance default: the language of DAIV's pages, emails and notifications for everyone who has not chosen one in **Preferences**, of the sign-in pages, and of what DAIV posts on GitLab and GitHub. `en` is English and `pt` is Portuguese (Portugal) | `en`    | `pt`    |

The language can also be set in **Configuration** → **General**, and `DAIV_LANGUAGE` locks that field. A value other than `en` or `pt`, such as `fr`, stops DAIV from starting, and the error names the value.

Each person can choose their own language on **Preferences**; see [Choose your language](https://docs.daivagent.com/dev/getting-started/accounts/#choose-your-language). Neither changes the language the agent writes its own replies in. The public pages, the blog, the Jobs API and the MCP endpoint stay in English.

### Sandbox (client-side)

Admins can also set the timeout, the API key and the three browser variables in the [**Settings** view of the **Sandbox environments** page](https://docs.daivagent.com/dev/features/sandbox/#change-the-sandbox-settings).

| Variable                               | Description                                                                                                                                                | Default               | Example                     |
| -------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------- | --------------------------- |
| `DAIV_SANDBOX_URL`                     | URL of the sandbox service                                                                                                                                 | `http://sandbox:8000` | `http://sandbox:8000`       |
| `DAIV_SANDBOX_TIMEOUT`                 | Timeout for sandbox requests in seconds, and the longest timeout the agent can give a bash command, whose request waits up to 60 seconds longer            | `600`                 | `600`                       |
| `DAIV_SANDBOX_API_KEY`                 | API key for sandbox requests                                                                                                                               | *(none)*              | `random-api-key`            |
| `DAIV_SANDBOX_BROWSER_ENABLED`         | Let the agent use a headless browser in sandbox environments that turn Browser on; see [Browser](https://docs.daivagent.com/dev/features/browser/index.md) | `false`               | `true`                      |
| `DAIV_SANDBOX_BROWSER_MEMORY_BYTES`    | Memory limit of each run's browser, in bytes, separate from the environment's; at least `268435456` (256 MiB)                                              | `1073741824`          | `2147483648`                |
| `DAIV_SANDBOX_BROWSER_CPUS`            | CPU limit of each run's browser, separate from the environment's; at least `0.25`                                                                          | `1.0`                 | `2`                         |
| `DAIV_SANDBOX_COMMAND_POLICY_DISALLOW` | JSON array of extra bash command rules to block globally                                                                                                   | *(none)*              | `'["curl", "npm publish"]'` |
| `DAIV_SANDBOX_COMMAND_POLICY_ALLOW`    | JSON array of bash command rules to permit; has no effect (see [Precedence](https://docs.daivagent.com/dev/features/sandbox/#precedence))                  | *(none)*              | `'["my-safe-tool"]'`        |

Both command policy settings take a JSON array. A plain string such as `curl wget`, or an empty value, fails to parse and DAIV does not start. The outer single quotes in the examples are YAML or shell quoting, not part of the value. For how entries are matched and which rules are built in, see [Sandbox](https://docs.daivagent.com/dev/features/sandbox/#global-rules).

The sandbox service has its own settings; see [Deployment files](#deployment-files) and the [daiv-sandbox](https://github.com/srtab/daiv-sandbox) repository.

### Authentication

DAIV uses [django-allauth](https://docs.allauth.org/) for web authentication. Users sign in with a Git platform account (GitHub or GitLab) or with a passwordless sign-in code sent by email. Email signup is off. For how accounts are created, see [Accounts and roles](https://docs.daivagent.com/dev/getting-started/accounts/#sign-in), and for [who becomes the first admin](https://docs.daivagent.com/dev/getting-started/accounts/#the-first-admin), the section of that page.

The OAuth variables below override the matching fields of the **Users** page's **Sign-in** view, where admins [turn on OAuth login](https://docs.daivagent.com/dev/reference/site-configuration/#turn-on-oauth-login), and lock them. To create the OAuth app that gives you the client ID and secret, see [Create the OAuth app](https://docs.daivagent.com/dev/getting-started/accounts/#create-the-oauth-app).

| Variable                    | Description                                                                                                                               | Default                                       | Example                                          |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------- | ------------------------------------------------ |
| `DAIV_AUTH_LOGIN_ENABLED`   | Show the social provider button on the login page                                                                                         | `false`                                       | `true`                                           |
| `DAIV_AUTH_SIGNUP_OPEN`     | Allow anyone authenticating via the configured Git platform to self-create an account. When off, only admin-pre-created users can sign in | `false`                                       | `true`                                           |
| `ALLAUTH_CLIENT_ID`         | OAuth client ID for the configured Git platform                                                                                           | *(none)*                                      | `Iv1.abc123`                                     |
| `ALLAUTH_CLIENT_SECRET`     | OAuth client secret for the configured Git platform                                                                                       | *(none)*                                      |                                                  |
| `ALLAUTH_GITLAB_URL`        | GitLab instance URL (for OAuth redirects to the user's browser)                                                                           | `https://gitlab.com`                          | `https://gitlab.example.com`                     |
| `ALLAUTH_GITLAB_SERVER_URL` | GitLab server URL (for server-to-server API calls, if different from `ALLAUTH_GITLAB_URL`)                                                | *(none)*                                      | `http://gitlab:8929`                             |
| `EMAIL_BACKEND`             | Django email backend for login-by-code emails                                                                                             | `django.core.mail.backends.smtp.EmailBackend` | `django.core.mail.backends.console.EmailBackend` |
| `EMAIL_HOST`                | SMTP server hostname                                                                                                                      | `localhost`                                   | `smtp.example.com`                               |
| `EMAIL_PORT`                | SMTP server port                                                                                                                          | `25`                                          | `587`                                            |
| `EMAIL_HOST_USER`           | SMTP authentication username                                                                                                              | *(empty)*                                     | `user@example.com`                               |
| `EMAIL_HOST_PASSWORD`       | SMTP authentication password                                                                                                              | *(empty)*                                     |                                                  |
| `EMAIL_USE_TLS`             | Use TLS for SMTP connection                                                                                                               | `False`                                       | `True`                                           |
| `EMAIL_TIMEOUT`             | Seconds DAIV waits for the SMTP server to connect or answer before the email fails                                                        | `10`                                          | `30`                                             |
| `DEFAULT_FROM_EMAIL`        | Sender address for login-by-code emails                                                                                                   | `noreply@daiv.dev`                            | `noreply@example.com`                            |

OAuth login needs all three of the `DAIV_AUTH_LOGIN_ENABLED` toggle, a client ID and a client secret. If you set only one of the client ID and the secret, DAIV logs a warning and does not show the provider button on the login page. The `CODEBASE_CLIENT` setting decides which provider, GitHub or GitLab, DAIV offers.

With `EMAIL_BACKEND` set to `django.core.mail.backends.console.EmailBackend`, DAIV writes login-code emails to the app's output instead of sending them, which is enough to sign in without an SMTP server.

### Rocket.Chat

Enabling the **Rocket Chat** group offers Rocket.Chat as a notification channel that users can opt into.

| Variable                     | Description                                                             | Default  | Example                  |
| ---------------------------- | ----------------------------------------------------------------------- | -------- | ------------------------ |
| `DAIV_ROCKETCHAT_ENABLED`    | Offer Rocket.Chat as a notification channel for users                   | `false`  | `true`                   |
| `DAIV_ROCKETCHAT_URL`        | Base URL of your Rocket.Chat instance                                   | *(none)* | `https://rc.example.com` |
| `DAIV_ROCKETCHAT_USER_ID`    | The Rocket.Chat account's `_id`, sent as the `X-User-Id` header         | *(none)* | `abc123userid`           |
| `DAIV_ROCKETCHAT_AUTH_TOKEN` | The Rocket.Chat account's auth token, sent as the `X-Auth-Token` header | *(none)* |                          |

### Telegram

Enabling Telegram offers it as a notification channel that users can opt into. DAIV derives the bot username and generates the webhook secret itself; see [Telegram derived values](https://docs.daivagent.com/dev/reference/site-configuration/#telegram-derived-values).

| Variable                  | Description                                                  | Default  | Example |
| ------------------------- | ------------------------------------------------------------ | -------- | ------- |
| `DAIV_TELEGRAM_ENABLED`   | Offer Telegram as a notification channel for users           | `false`  | `true`  |
| `DAIV_TELEGRAM_BOT_TOKEN` | Bot token issued by @BotFather, in the form `123456:ABC-DEF` | *(none)* |         |

Two more variables exist, but leave them unset: each pins a value that DAIV otherwise derives.

| Variable                       | Description                                                                                                    | Default       | Example    |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------- | ------------- | ---------- |
| `DAIV_TELEGRAM_BOT_USERNAME`   | Pins the bot username. A value that disagrees with the token breaks the connect link, and nothing corrects it. | *(derived)*   | `daiv_bot` |
| `DAIV_TELEGRAM_WEBHOOK_SECRET` | Pins the webhook secret. It must not be empty: a blank value makes the webhook reject every update.            | *(generated)* |            |

### External URL and encryption key

| Variable                    | Description                                                                                                                                     | Default                  | Example                    |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------ | -------------------------- |
| `DAIV_EXTERNAL_URL`         | External URL of the application.                                                                                                                | `https://127.0.0.1:8000` | `https://daiv.example.com` |
| `DAIV_ENCRYPTION_KEY`       | Key for secrets stored in the database: a raw Fernet key or any passphrase. If not set, the keys are derived from `DJANGO_SECRET_KEY` via HKDF. | *(derived)*              |                            |
| `DAIV_ENCRYPTION_ALGORITHM` | Algorithm for newly stored secrets: `aes256gcm` or `fernet`.                                                                                    | `aes256gcm`              | `fernet`                   |

DAIV uses `DAIV_EXTERNAL_URL` to define webhooks on the Git platform and as the site domain in authentication emails, so the Git platform must be able to reach it. It is also the OAuth issuer that MCP clients sign in against, so it must be the address they use to reach DAIV.

`DAIV_ENCRYPTION_KEY` protects the secrets DAIV stores in its database: provider API keys, the Tavily web search API key, the OAuth client secret, the sandbox API key, the Rocket.Chat token, the Telegram bot token and webhook secret, web fetch header values, MCP server headers, and sandbox environment variables and egress secrets. DAIV encrypts new values with AES-256-GCM, under a key it derives from `DAIV_ENCRYPTION_KEY` with HKDF-SHA384. Values stored before DAIV moved to AES-256-GCM are Fernet tokens and stay readable: DAIV uses a raw Fernet key directly, and derives one with HKDF-SHA256 from any other value. When the variable is unset, DAIV derives both keys from `DJANGO_SECRET_KEY`.

`django-admin reencrypt_secrets` rewrites the stored Fernet values with AES-256-GCM. It skips values already in that format, so you can stop it and run it again, and `--dry-run` only counts them. Set `DAIV_ENCRYPTION_ALGORITHM` to `fernet` before you roll back to a DAIV version that only reads Fernet, and run the command again to rewrite the AES-256-GCM values as Fernet.

Warning

Back up `DAIV_ENCRYPTION_KEY`, or `DJANGO_SECRET_KEY` when you leave it unset. If the key is lost or changed, DAIV cannot decrypt the stored secrets, and you must enter them again. If people were removed from the merge history, DAIV also stops fetching it until you [restore the key or accept the new one](https://docs.daivagent.com/dev/features/impact/#when-the-encryption-key-changes).

### Analytics

| Variable                | Description                                                                                                                                        | Default                            | Example                                |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------- | -------------------------------------- |
| `DAIV_UMAMI_WEBSITE_ID` | [Umami](https://umami.is/) website ID. When set, the public homepage, `/compare/` and `/blog/` pages load Umami's tracker for signed-out visitors. | *(none)*                           | `0b6bd0c4-5d6c-4f2e-9a43-1d2e3f4a5b6c` |
| `DAIV_UMAMI_SCRIPT_URL` | URL of Umami's tracker script; set it to use a self-hosted Umami.                                                                                  | `https://cloud.umami.is/script.js` | `https://stats.example.com/script.js`  |

Analytics is off unless you set `DAIV_UMAMI_WEBSITE_ID`, so DAIV sends no visitor data by default. When it is set, the tracker uses no cookies, honours the browser's Do Not Track setting, and never loads for signed-in users or on dashboard pages.

Besides pageviews, it records these events: `outbound-link` (a click on a link to another site, with its `url`), `demo-video-play`, `demo-video-halfway` and `demo-video-ended` (the homepage demo), and `faq-open` (the `question` of an FAQ answer opened).

______________________________________________________________________

## Codebase

### Git platform

| Variable                              | Description                                                                                                                                                                                                                                                 | Default               | Example              |
| ------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------- | -------------------- |
| `CODEBASE_CLIENT`                     | Client to use for codebase operations                                                                                                                                                                                                                       | `gitlab`              | `gitlab` or `github` |
| `CODEBASE_WEBHOOK_SETUP_CRON`         | Cron expression for periodic webhook setup (GitLab only)                                                                                                                                                                                                    | `*/5 * * * *`         | `*/10 * * * *`       |
| `CODEBASE_REPO_ACCESS_SYNC_CRON`      | Cron expression for the periodic repository access sync                                                                                                                                                                                                     | `*/15 * * * *`        | `*/10 * * * *`       |
| `CODEBASE_REPO_ACCESS_HARD_TTL_HOURS` | Hours a repository's synced access data stays trusted before it is denied (fails closed); tracked per repository                                                                                                                                            | `24`                  | `12`                 |
| `CODEBASE_LFS_MAX_CLONE_BYTES`        | The most Git LFS content, in bytes, one clone downloads, summed over the repository and its submodules, for repositories whose `.daiv.yml` turns on `checkout.lfs`. Files past it keep their pointer text and are reported to the agent. `0` downloads none | `268435456` (256 MiB) | `1073741824`         |

Set `CODEBASE_CLIENT` to `gitlab` or `github`. Only one platform is active at a time.

DAIV builds the seed of a sandbox session in the worker's memory, so `CODEBASE_LFS_MAX_CLONE_BYTES` also bounds the memory LFS content adds to it. See [Submodules and LFS](https://docs.daivagent.com/dev/customization/repository-config/#submodules-and-lfs).

`CODEBASE_REPO_ACCESS_SYNC_CRON` sets how often DAIV copies each user's repository membership from the Git platform into its database, with one member-list call per repository. Admins are exempt from repository authorization and always have full access. DAIV tracks freshness per repository: if a repository's sync stops succeeding, for example because the platform token loses access to it, DAIV keeps using the last known access data until `CODEBASE_REPO_ACCESS_HARD_TTL_HOURS` elapse. After that the repository denies access, while the others keep syncing. See [Accounts and roles](https://docs.daivagent.com/dev/getting-started/accounts/#repository-access) for the access model.

### GitLab

| Variable                          | Description                                                                                                                                                                                                                                                                                    | Default               | Example                      |
| --------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------- | ---------------------------- |
| `CODEBASE_GITLAB_URL`             | URL of the GitLab instance                                                                                                                                                                                                                                                                     | *(none)*              | `https://gitlab.com`         |
| `CODEBASE_GITLAB_AUTH_TOKEN`      | Authentication token for GitLab                                                                                                                                                                                                                                                                | *(none)*              | `glpat-xyz`                  |
| `CODEBASE_GITLAB_WEBHOOK_SECRET`  | Secret token for GitLab webhook validation. Without it, every GitLab webhook request is rejected with 401                                                                                                                                                                                      | *(none)*              | `random-webhook-secret`      |
| `CODEBASE_GITLAB_PAT_FALLBACK`    | Use `CODEBASE_GITLAB_AUTH_TOKEN` for `git clone` and `git push` when a per-project clone token can't be created                                                                                                                                                                                | `true`                | `false`                      |
| `CODEBASE_GITLAB_ID_TOKEN_ISSUER` | Issuer of the GitLab CI ID tokens that pipelines present to the jobs API as [CI identity tokens](https://docs.daivagent.com/dev/features/jobs-api/#ci-identity-tokens): GitLab's external URL. Set it when `CODEBASE_GITLAB_URL` is another address, such as an internal host name. *env-only* | `CODEBASE_GITLAB_URL` | `https://gitlab.example.com` |

`CODEBASE_GITLAB_AUTH_TOKEN` is a personal access token with the `api` scope.

For `git clone` and `git push`, DAIV does not put this token in the repository workspace. It creates a short-lived project access token for each repository instead: named `daiv-clone`, with the `write_repository` scope and the Developer access level, and valid for 48 to 72 hours. DAIV reuses a repository's token for up to 24 hours, so expect a few `daiv-clone` bot members on a project at a time. GitLab removes expired ones.

Creating these tokens needs the token's user to hold at least the Maintainer role on each project and, on GitLab.com, the Premium or Ultimate tier. Self-managed instances accept any tier. When DAIV cannot create a token, it logs a warning and falls back to the personal access token. To keep the personal access token out of the workspace entirely, set `CODEBASE_GITLAB_PAT_FALLBACK` to `false`: the run then fails with an error instead of falling back. DAIV remembers a failed token creation and retries it after up to an hour, or 5 minutes after a transient GitLab error, so runs on that project keep failing for that long after you fix the cause. To retry sooner, run `docker compose exec app django-admin shell -c "from codebase.clients.gitlab.clone_tokens import invalidate_clone_token; invalidate_clone_token(<project-id>)"`.

The project access token pushes at the Developer level. If a branch protection rule matches the branches DAIV pushes to, for example a wildcard pattern that limits pushes to Maintainers, allow Developers to push on that pattern, or pushes fail.

Warning

Revoking a `daiv-clone` token early makes the next run on that project fail authentication, when it checks the branch or clones, until DAIV drops the cached token and creates a new one, which happens after about 15 seconds of retries. The cache entry is `codebase:gitlab:clone-token:<project-id>`.

### GitHub

| Variable                              | Description                                                                                                                                                                                                                                                                                                                  | Default                                                                                                                                                                                                                                                                                                    | Example                                      |
| ------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------- |
| `CODEBASE_GITHUB_URL`                 | URL of the GitHub instance                                                                                                                                                                                                                                                                                                   | *(none)*                                                                                                                                                                                                                                                                                                   | `https://github.com`                         |
| `CODEBASE_GITHUB_APP_ID`              | GitHub App ID                                                                                                                                                                                                                                                                                                                | *(none)*                                                                                                                                                                                                                                                                                                   | `123456`                                     |
| `CODEBASE_GITHUB_INSTALLATION_ID`     | GitHub App Installation ID                                                                                                                                                                                                                                                                                                   | *(none)*                                                                                                                                                                                                                                                                                                   | `789012`                                     |
| `CODEBASE_GITHUB_PRIVATE_KEY`         | GitHub App private key (PEM format)                                                                                                                                                                                                                                                                                          | *(none)*                                                                                                                                                                                                                                                                                                   |                                              |
| `CODEBASE_GITHUB_WEBHOOK_SECRET`      | Secret token for GitHub webhook validation. Without it, every GitHub webhook request is rejected with 401                                                                                                                                                                                                                    | *(none)*                                                                                                                                                                                                                                                                                                   | `random-webhook-secret`                      |
| `CODEBASE_GITHUB_ACTIONS_OIDC_ISSUER` | Issuer of the GitHub Actions OIDC tokens that workflows present to the jobs API as [CI identity tokens](https://docs.daivagent.com/dev/features/jobs-api/#ci-identity-tokens). Set it when the tokens name another issuer, such as when `CODEBASE_GITHUB_URL` is an internal address of GitHub Enterprise Server. *env-only* | `https://token.actions.<subdomain>.ghe.com` when the host of `CODEBASE_GITHUB_URL` is `<subdomain>.ghe.com` or `api.<subdomain>.ghe.com`, else `https://<host>/_services/token` when that host, `<host>`, is neither `github.com` nor `api.github.com`, else `https://token.actions.githubusercontent.com` | `https://github.example.com/_services/token` |

GitHub uses GitHub App authentication, so you create a GitHub App in your account or organization settings. The private key is a multi-line PEM file; store it as a Docker secret. For GitHub Enterprise Server, set `CODEBASE_GITHUB_URL` to its URL, for example `https://github.example.com`; DAIV then accepts CI identity tokens issued by `https://<host>/_services/token`, where `<host>` is that URL's host name. For GitHub Enterprise Cloud with data residency (GHE.com), set it to your enterprise's API URL, `https://api.<subdomain>.ghe.com`; DAIV then accepts CI identity tokens issued by `https://token.actions.<subdomain>.ghe.com`. For GitHub.com, you can omit `CODEBASE_GITHUB_URL`.

______________________________________________________________________

## LLM providers

Configure at least one provider to use the agent. The [LLM providers](https://docs.daivagent.com/dev/getting-started/llm-providers/index.md) page explains how model specs pick a provider.

Provider keys are seed-only

DAIV reads the provider API key variables once, when it first creates the provider records, and never again. They are not part of the environment, database and default order that other settings follow. Changing or adding a `*_API_KEY` variable or secret after the provider record exists has no effect: edit the provider under **Configuration** → **Providers** instead, which holds the key and the base URL from then on. A provider created without a key starts disabled.

DAIV reads each key from a Docker secret named after the variable in lowercase, for example `openrouter_api_key` mounted at `/run/secrets/openrouter_api_key`, or else from the environment variable. The secret wins when both are set. The OpenRouter base URL is a **Base URL** field of the provider and defaults to `https://openrouter.ai/api/v1`. [Providers](https://docs.daivagent.com/dev/reference/site-configuration/#providers) describes the fields.

### OpenRouter (default)

| Variable             | Description                                                            | Default  | Example |
| -------------------- | ---------------------------------------------------------------------- | -------- | ------- |
| `OPENROUTER_API_KEY` | OpenRouter API key (seeds the OpenRouter provider record on first run) | *(none)* |         |

### Anthropic

| Variable            | Description                                                          | Default  | Example |
| ------------------- | -------------------------------------------------------------------- | -------- | ------- |
| `ANTHROPIC_API_KEY` | Anthropic API key (seeds the Anthropic provider record on first run) | *(none)* |         |

### OpenAI

| Variable         | Description                                                    | Default  | Example |
| ---------------- | -------------------------------------------------------------- | -------- | ------- |
| `OPENAI_API_KEY` | OpenAI API key (seeds the OpenAI provider record on first run) | *(none)* |         |

### Google

| Variable         | Description                                                    | Default  | Example |
| ---------------- | -------------------------------------------------------------- | -------- | ------- |
| `GOOGLE_API_KEY` | Google API key (seeds the Google provider record on first run) | *(none)* |         |

## Agent tools

These variables configure the tools the agent calls.

### Internal networks

`web_fetch`, personal MCP servers and [plugins' MCP servers](https://docs.daivagent.com/dev/customization/plugins/#use-a-plugins-mcp-servers) reach public addresses only, so that members and the agent cannot reach DAIV's own network through them. To let them reach intranet hosts, list those hosts' networks in the **Internal networks** group of [Site configuration](https://docs.daivagent.com/dev/reference/site-configuration/#setting-groups), one per line, or in this variable, which then locks that field.

| Variable                         | Description                                                                                                                                                                             | Default  | Example                                 |
| -------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------- | --------------------------------------- |
| `DAIV_ALLOWED_INTERNAL_NETWORKS` | JSON array of internal networks, in CIDR notation, that `web_fetch` and the MCP servers of members and plugins may reach besides public addresses. A single address is a network of one | *(none)* | `'["10.20.0.0/16", "192.168.40.0/24"]'` |

DAIV judges the addresses a host resolves to, not its name. Without a proxy it connects to the address it checked, so a DNS answer that changes later cannot move a connection outside the listed networks. Once a network is listed, names reserved for local use, such as `.internal` or `.local`, are looked up and judged by their addresses too. Loopback, link-local (the cloud metadata address `169.254.169.254` included), unspecified and multicast addresses stay refused even inside a listed network. An IPv4-mapped or NAT64 network, such as `::ffff:10.20.0.0/112`, counts as the IPv4 network it carries, `10.20.0.0/16`. An empty value allows no network. So does a value that is not a JSON array of networks, or that holds a network with host bits set, such as `10.0.0.1/8`, and DAIV logs it as an error; the configuration page refuses such an entry when you save it.

Warning

A listed network is open to everyone who uses DAIV. Anyone who can put text in front of the agent, such as an issue, a comment or a fetched page, can have `web_fetch` request it, and any member can point a personal MCP server at it. List only networks whose services every member may reach, and never the Docker network DAIV's own database, Redis and sandbox run on.

### Context file suggestion

| Variable                            | Description                                                         | Default | Example |
| ----------------------------------- | ------------------------------------------------------------------- | ------- | ------- |
| `DAIV_SUGGEST_CONTEXT_FILE_ENABLED` | Enable/disable suggesting an `AGENTS.md` file on new merge requests | `true`  | `false` |

### Web search

| Variable                                  | Description                                                                     | Default      | Example                             |
| ----------------------------------------- | ------------------------------------------------------------------------------- | ------------ | ----------------------------------- |
| `DAIV_WEB_SEARCH_ENABLED`                 | Enable/disable the `web_search` tool                                            | `true`       | `false`                             |
| `DAIV_WEB_SEARCH_MAX_RESULTS`             | Maximum number of results to return from web search                             | `5`          |                                     |
| `DAIV_WEB_SEARCH_ENGINE`                  | Web search engine to use (`duckduckgo`, `tavily`, `searxng`)                    | `duckduckgo` | `searxng`                           |
| `DAIV_WEB_SEARCH_API_KEY`                 | Web search API key (required if engine is `tavily`)                             | *(none)*     |                                     |
| `DAIV_WEB_SEARCH_SEARXNG_URL`             | Complete SearXNG search endpoint, including `/search` and any deployment prefix | *(none)*     | `https://search.example.com/search` |
| `DAIV_WEB_SEARCH_SEARXNG_TIMEOUT_SECONDS` | SearXNG HTTP timeout in seconds (1–120); does not change other engines          | `15`         | `30`                                |

To use SearXNG, see [Set up SearXNG](https://docs.daivagent.com/dev/reference/site-configuration/#set-up-searxng).

With `duckduckgo`, DAIV asks Wikipedia, Grokipedia and then Brave, DuckDuckGo, Mojeek, Startpage and Yahoo, two at a time in random order, until it has the maximum number of results. These search engines refuse requests from many servers. A search fails when none of the five answers and the two reference works have no entry; it finds nothing when at least one of the five says it has no match. When only a reference work answers, the agent gets its entry marked as a partial result, and DAIV logs an `ERROR` line that names the engines that failed. If your searches often fail, choose `tavily` or `searxng`: DAIV never switches to another service by itself.

Whichever service you choose, DAIV leaves out a result whose link is not a complete `http` or `https` address. With `duckduckgo` it also leaves out ads, and Brave's redirect links, which do not say where they lead.

DAIV logs one line for each search, at level `INFO`, in the `daiv.tools` logger:

```
[web_search] Tool result (outcome=results, results=5, service=duckduckgo)
```

| Outcome         | Meaning                                                                                                              |
| --------------- | -------------------------------------------------------------------------------------------------------------------- |
| `results`       | The agent got results. `results=` counts those with a link, so it is `0` when Tavily gives only its suggested answer |
| `nothing_found` | The service answered and has no match                                                                                |
| `failed`        | The service gave no answer the agent can use. An `ERROR` line before it holds the reason                             |

### Web fetch

The native `web_fetch` tool fetches a URL. What the agent gets depends on what the URL serves:

- **A web page**: a small model answers the agent's prompt about it. DAIV asks the site for Markdown and converts HTML when the site has none. Of an HTML page it reads the main content, without the menus and footer, when the page marks it with `<main>` or a single `<article>`. When it reads only a single `<article>`, it tells the agent how much other text it left out.
- **A text file**, such as source code, JSON or a Markdown file: the agent gets the text unchanged, without a model.
- **A binary file**, such as a PDF, an archive or an image: the agent is told the file's type and that `web_fetch` can't read it.

Each model gets one try, with a 60-second timeout. When the first model fails or gives no answer, the fallback model answers. When both fail, the agent gets at most 10,000 characters of the page's text, marked as not answered. DAIV logs an error for each model that fails.

A page or file over the maximum content size is read in parts. The agent gets the first part, or an answer from it, with both lengths and how to read the rest. A long page also comes with a list of its section anchors, and a `#fragment` on the URL of an HTML page or a Markdown text limits it to that section. DAIV keeps every page and file it fetches, and every answer, for the cache time, so another part or another question makes no new request to the site.

A response over 10 MiB, counted after decompression, or compressed with anything but gzip or deflate is refused.

DAIV logs one line for each fetch, at level `INFO`, in the `daiv.tools` logger. When a fetch gives no text, the line ends with the reason, and the HTTP status if the site answered:

```
[web_fetch] Tool result (outcome=fetch_error, chars=86, url=https://example.com/gone, reason=http_status, status=404)
```

| Outcome                                | Meaning                                                                                                                                     |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `summarised`, `summarised_by_fallback` | The first model, or the fallback model, answered                                                                                            |
| `cached`                               | The agent got an answer DAIV had kept                                                                                                       |
| `raw`                                  | The agent got the text itself, because it is a file or the prompt was empty                                                                 |
| `unanswered`                           | No model answered, so the agent got at most 10,000 characters of the page's text                                                            |
| `unreadable`                           | A binary file. `reason=` holds its type                                                                                                     |
| `fetch_error`                          | The site gave no page. `reason=` says why, such as `http_status`, `timeout`, `connection_failed`, `blocked_address` or `response_too_large` |
| `redirect`                             | The URL leads to another host, which the agent has to fetch itself                                                                          |
| `past_end`, `invalid_url`              | The agent asked for a part after the end of the text, or gave no complete `http` or `https` URL                                             |

`web_fetch` runs on the worker, outside the sandbox, so it refuses any host that does not resolve or that is or resolves to a private, loopback, link-local or otherwise non-public address, and names reserved for local use, such as `localhost`, `.local` or `.internal`. Only the [internal networks](#internal-networks) an admin allows let it reach an internal host. Without a proxy it resolves the host itself and connects to the address it checked, on every redirect hop. Through a proxy, `AUTOMATION_WEB_FETCH_PROXY_URL` or the `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` environment variables, the proxy resolves the host: DAIV resolves it first and refuses it on the same terms, even when only the proxy could resolve it, but only the proxy's own rules can stop a DNS answer that changes between that check and the request. When only the environment variables set a proxy, a host listed in `NO_PROXY` is fetched directly, as without one.

| Variable                             | Description                                                                                                                                                                                                                                                                                                                                                                                        | Default                                 | Example                                    |
| ------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------- | ------------------------------------------ |
| `DAIV_WEB_FETCH_ENABLED`             | Enable/disable the native `web_fetch` tool                                                                                                                                                                                                                                                                                                                                                         | `true`                                  | `false`                                    |
| `DAIV_WEB_FETCH_MODEL_NAME`          | Model used by `web_fetch` to process page content with the prompt                                                                                                                                                                                                                                                                                                                                  | `openrouter:anthropic/claude-haiku-5.5` | `openrouter:openai/gpt-4.1-mini`           |
| `DAIV_WEB_FETCH_FALLBACK_MODEL_NAME` | Fallback model when the web fetch model fails or gives no answer. Pick one from another provider, so that one account's spending limit can't stop both. It receives the page's content, as the first model does. To turn the fallback off, which keeps pages with the first model's provider, set the variable to `off` or to an empty value, or pick **Off** in **Configuration** → **Web Fetch** | `openrouter:openai/gpt-6-luna`          | `openai:gpt-6-luna`                        |
| `DAIV_WEB_FETCH_CACHE_TTL_SECONDS`   | How long (seconds) DAIV keeps the pages and files it fetches, and the answers about them. `0` keeps none                                                                                                                                                                                                                                                                                           | `900`                                   | `1800`                                     |
| `DAIV_WEB_FETCH_TIMEOUT_SECONDS`     | HTTP timeout for fetching (seconds)                                                                                                                                                                                                                                                                                                                                                                | `15`                                    | `30`                                       |
| `AUTOMATION_WEB_FETCH_PROXY_URL`     | Optional proxy URL for web fetch HTTP requests (env-only)                                                                                                                                                                                                                                                                                                                                          | *(none)*                                | `http://proxy:8080`                        |
| `DAIV_WEB_FETCH_MAX_CONTENT_CHARS`   | Most characters of a page or file read at once. The agent reads a longer one in parts. When the agent gets the text itself instead of an answer, a part has at most 70,000 characters, even if you set more                                                                                                                                                                                        | `50000`                                 | `80000`                                    |
| `DAIV_WEB_FETCH_AUTH_HEADERS`        | Domain-to-headers mapping for authenticated fetches (JSON). When set, it replaces the **Per-domain auth headers** rows of the **Web Fetch** group, which then show a lock badge                                                                                                                                                                                                                    | `{}`                                    | `{"example.com": {"X-API-Key": "sk-abc"}}` |

### Artifacts

The `publish_artifact` tool stores files the agent generates (reports, datasets, charts) as run [artifacts](https://docs.daivagent.com/dev/features/sessions/#artifacts), served from the dashboard. Files are written to Django's default file storage (`MEDIA_ROOT`, `~/data/media` in the containers), which the web and worker containers must share.

| Variable                      | Description                                                                               | Default             | Example    |
| ----------------------------- | ----------------------------------------------------------------------------------------- | ------------------- | ---------- |
| `DAIV_ARTIFACT_MAX_BYTES`     | Maximum size of one published file, in bytes (at most 64 MiB, the sandbox download limit) | `10485760` (10 MiB) | `52428800` |
| `DAIV_ARTIFACTS_PER_RUN_MAX`  | Maximum number of files one run may publish                                               | `20`                | `50`       |
| `DAIV_TOOL_MEDIA_MAX_BYTES`   | Maximum size of one image or file kept from a tool result for the transcript, in bytes    | `10485760` (10 MiB) | `20971520` |
| `DAIV_TOOL_MEDIA_PER_RUN_MAX` | Maximum number of images and files kept from one run's tool results                       | `100`               | `200`      |

### Session transcript

| Variable                  | Description                                                                                                                           | Default                    | Example |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- | -------------------------- | ------- |
| `DAIV_SHOW_RAW_TOOL_DATA` | Show each tool call's raw arguments and result in a closed **Raw** section of the call's details in the session transcript (env-only) | *(follows `DJANGO_DEBUG`)* | `true`  |

### MCP tools

MCP (Model Context Protocol) tools give the agent access to external services. DAIV stores MCP servers as database rows, which you manage at `/dashboard/mcp-servers/`, and connects to them directly, with no sidecar containers. For user-defined servers, see [MCP tools](https://docs.daivagent.com/dev/customization/mcp-tools/index.md).

| Variable                | Description                                                                                                                                  | Default | Example |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- | ------- | ------- |
| `MCP_TOOL_LOAD_TIMEOUT` | Max seconds to wait for a single MCP server to return its tools before skipping it (keeps a broken/slow server from freezing chats and runs) | `30`    | `10`    |

### Plugins

These variables limit the Claude Code plugins that people install, and set how often DAIV updates them. See [Plugins](https://docs.daivagent.com/dev/customization/plugins/index.md).

| Variable                                     | Description                                                                                                                                                               | Default               | Example     |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------- | ----------- |
| `PLUGINS_MAX_BYTES`                          | Maximum size, in bytes, of one plugin's unpacked files (at most 40 MiB, to fit the sandbox upload limit)                                                                  | `20971520` (20 MiB)   | `41943040`  |
| `PLUGINS_MAX_FILES`                          | Maximum number of files one plugin may hold, and of parts it may declare                                                                                                  | `2000`                | `5000`      |
| `PLUGINS_FETCH_TIMEOUT_SECONDS`              | Maximum time, in seconds, that fetching one plugin or marketplace may take                                                                                                | `120`                 | `300`       |
| `PLUGINS_MAX_PER_PERSON`                     | Maximum number of personal plugins one person may hold, and of global plugins on the site                                                                                 | `50`                  | `10`        |
| `PLUGINS_REVIEW_TTL`                         | Time, in seconds, that an install review stays valid after its fetch                                                                                                      | `3600` (1 hour)       | `7200`      |
| `PLUGINS_REFRESH_CRON`                       | Cron expression for the periodic refresh of installed plugins and of marketplaces                                                                                         | `*/30 * * * *`        | `0 * * * *` |
| `PLUGINS_MARKETPLACE_MAX_BYTES`              | Maximum size, in bytes, of what fetching one marketplace receives                                                                                                         | `104857600` (100 MiB) | `209715200` |
| `PLUGINS_MARKETPLACE_MAX_FILES`              | Maximum number of files one marketplace's repository may hold                                                                                                             | `10000`               | `20000`     |
| `PLUGINS_MAX_MARKETPLACES`                   | Maximum number of marketplaces on the site                                                                                                                                | `10`                  | `20`        |
| `PLUGINS_HOOKS_ENABLED`                      | Whether runs start the [hooks of plugins](https://docs.daivagent.com/dev/customization/plugins/#use-a-plugins-hooks) and give the agent the text of hooks that ran before | `true`                | `false`     |
| `PLUGINS_MAX_HOOKS`                          | Maximum number of hooks one plugin may run                                                                                                                                | `50`                  | `10`        |
| `PLUGINS_SESSION_START_HOOK_TIMEOUT_SECONDS` | Time, in seconds, that a `SessionStart` hook without a `timeout` of its own may take                                                                                      | `60`                  | `30`        |
| `PLUGINS_SESSION_START_HOOK_MAX_SECONDS`     | Longest time, in seconds, that any `SessionStart` hook may take, at most 180                                                                                              | `180`                 | `90`        |
| `PLUGINS_PROMPT_HOOK_MAX_SECONDS`            | Longest time, in seconds, that any `UserPromptSubmit` hook may take, at most 30                                                                                           | `30`                  | `10`        |
| `PLUGINS_TOOL_HOOK_MAX_SECONDS`              | Longest time, in seconds, that any hook around a tool call may take, at most 25                                                                                           | `25`                  | `10`        |
| `PLUGINS_HOOK_TEXT_MAX_CHARACTERS`           | Maximum number of characters one hook may give the agent                                                                                                                  | `10000`               | `5000`      |
| `PLUGINS_HOOK_EVENT_TEXT_MAX_CHARACTERS`     | Maximum number of characters that all hooks together may give the agent for one event                                                                                     | `30000`               | `15000`     |
| `PLUGINS_HOOK_RESPONSE_MAX_CHARACTERS`       | Maximum number of characters of each text in a tool call's result that a `PostToolUse` hook gets                                                                          | `100000`              | `50000`     |

### Deferred tools

With deferred tools on, DAIV loads tools outside the always-loaded set on demand through a `tool_search` tool, instead of binding them to the model up front. Most deployments do not need to change these variables.

| Variable                                  | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | Default                                                                                 | Example         |
| ----------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- | --------------- |
| `DEFERRED_TOOLS_ENABLED`                  | Defer non-essential tools behind `tool_search` instead of binding them eagerly                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | `true`                                                                                  | `false`         |
| `DEFERRED_TOOLS_TOP_K_DEFAULT`            | Default number of results returned by a `tool_search` call                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | `3`                                                                                     | `5`             |
| `DEFERRED_TOOLS_TOP_K_MAX`                | Maximum number of results `tool_search` will return per call                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             | `10`                                                                                    | `20`            |
| `DEFERRED_TOOLS_FROZEN_TOOLS_MODELS`      | Prefix-matched model names whose bound tools array is kept frozen (loaded schemas reach them via `tool_search` results only), preserving the provider prompt cache. Empty list disables freezing.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        | `claude-,anthropic/claude-,qwen/qwen3.8-max,minimax/minimax-m3,google/gemini-3.7-flash` | `claude-`       |
| `DEFERRED_TOOLS_INLINE_TOOLS_MODELS`      | Prefix-matched model names that get each loaded tool declared mid-conversation, right after the `tool_search` result that loaded it, through the provider's native mechanism (Anthropic `tool_addition`, OpenAI Responses `additional_tools`). The tools array stays frozen, so loading a tool keeps the prompt cache, and the model calls a declared tool. Applies only to models reached through the Anthropic API, or through an OpenAI-typed provider over the Responses API (the provider's Responses API setting is on, or the model is GPT 6, which langchain-openai sends there whenever tools are bound); on the Anthropic API, only to models langchain-anthropic keeps mid-conversation system messages in place for (not Claude Sonnet 5 or Haiku 5.5, for example). Empty list disables it. | `claude-,gpt-6-sol,gpt-6-luna,gpt-5.6-luna`                                             | `claude-opus-5` |
| `DEFERRED_TOOLS_DISPATCH_TOOLS_MODELS`    | Prefix-matched model names that keep a frozen tools array with a `call_tool(name, arguments)` tool bound next to `tool_search`, and run each loaded tool through it. For models that won't call a tool missing from their tools array, such as GLM. `DEFERRED_TOOLS_FROZEN_TOOLS_MODELS` and `DEFERRED_TOOLS_INLINE_TOOLS_MODELS` take precedence. Empty list disables it.                                                                                                                                                                                                                                                                                                                                                                                                                               | *(empty)*                                                                               | `z-ai/glm-`     |
| `DEFERRED_TOOLS_EMBED_SCHEMAS_IN_RESULTS` | Embed each loaded tool's full schema in the `tool_search` result. Emergency valve: when `false`, results carry summaries only **and freezing, inline definitions and dispatch are forced off**, so every model falls back to the array-append + summary pre-change behaviour.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | `true`                                                                                  | `false`         |

______________________________________________________________________

## Agents

These variables set the models and behavior of DAIV's agents. A repository can override the models in `.daiv.yml`; see [Model overrides](https://docs.daivagent.com/dev/customization/repository-config/#model-overrides).

### DAIV agent

The main agent handles issue addressing, pull request assistance and all interactive tasks. Its variables use the `DAIV_AGENT_` prefix.

| Variable                             | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Default                                  |
| ------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------- |
| `DAIV_AGENT_RECURSION_LIMIT`         | Maximum recursion depth for agent execution                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | `500`                                    |
| `DAIV_AGENT_MODEL_NAME`              | Primary model for agent tasks                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | `openrouter:anthropic/claude-sonnet-5.5` |
| `DAIV_AGENT_FALLBACK_MODEL_NAME`     | Fallback model if the primary model fails                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             | `openrouter:openai/gpt-6.1-sol`          |
| `DAIV_AGENT_THINKING_LEVEL`          | Extended thinking level (`minimal`, `low`, `medium`, `high`, `xhigh`, in any case; empty or `off` to disable)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | `medium`                                 |
| `DAIV_AGENT_FALLBACK_THINKING_LEVEL` | Thinking level applied when the primary model fails over to the fallback model (same values as `DAIV_AGENT_THINKING_LEVEL`, set independently of it)                                                                                                                                                                                                                                                                                                                                                                                                                                                  | `medium`                                 |
| `DAIV_AGENT_MAX_MODEL_NAME`          | Model used when the `daiv-max` label is present                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | `openrouter:anthropic/claude-opus-5.5`   |
| `DAIV_AGENT_MAX_THINKING_LEVEL`      | Thinking level for `daiv-max` tasks (same values as `DAIV_AGENT_THINKING_LEVEL`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | `high`                                   |
| `DAIV_AGENT_SKILL_MODELS`            | Model and thinking level per skill name, as a JSON object whose values are a model string or `{"model", "thinking_level"}` (`{"code-review": {"thinking_level": "medium"}}`), `thinking_level` being one of `minimal`, `low`, `medium`, `high`, `xhigh` or `off`; see [Agent skills](https://docs.daivagent.com/dev/customization/agent-skills/#run-a-skill-on-another-model). An empty entry, or one with neither field set, is unset; an unknown level is dropped and logged, and a malformed value is logged and ignored.                                                                          | `{}`                                     |
| `DAIV_AGENT_SUBAGENT_MODELS`         | Model and thinking level per subagent name, as a JSON object whose values are a model string or `{"model", "thinking_level"}` (`{"explore": "openrouter:anthropic/claude-haiku-5.5"}`), with the same `thinking_level` values. See [Subagents](https://docs.daivagent.com/dev/features/subagents/#subagent-model-precedence). An empty entry, or one with neither field set, is unset; an unknown level is dropped and logged, and a malformed value is logged and ignored. The deprecated `DAIV_AGENT_EXPLORE_MODEL_NAME` is read as the `explore` entry when there is none, and DAIV logs an error. | `{}`                                     |
| `DAIV_AGENT_CUSTOM_SKILLS_PATH`      | Path to the directory of skills an operator [mounts for every repository](https://docs.daivagent.com/dev/customization/agent-skills/#mount-a-directory-of-global-skills). Uploaded skills don't use it. Set to `None` to disable.                                                                                                                                                                                                                                                                                                                                                                     | `~/data/skills`                          |
| `DAIV_SESSION_LINK_ENABLED`          | Link back to the DAIV sessions that produced the changes, from the descriptions of merge requests DAIV opens and from a DAIV-Session trailer on every commit. Disable to keep the DAIV URL off the git platform                                                                                                                                                                                                                                                                                                                                                                                       | `true`                                   |

### Model requests

These bound every LLM API call, whatever the provider: the main agent, subagents, and the model-backed tasks (titling, memory, commit/PR writer). Without them a stalled provider can block a run indefinitely. [Web fetch](#web-fetch) uses neither: it has its own timeout and never retries.

| Variable                             | Description                                                                                                                                                                                                                                                                                                                                                                  | Default |
| ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| `DAIV_MODEL_REQUEST_TIMEOUT_SECONDS` | Per-request timeout for LLM API calls, in seconds. Minimum `1`. On OpenAI- and OpenRouter-typed providers, opening a streamed reply, retries included, has to fit in this time, or in 120 seconds if that is longer. An OpenAI-typed provider can override it with its own [response timeout](https://docs.daivagent.com/dev/reference/site-configuration/#provider-fields). | `120`   |
| `DAIV_MODEL_MAX_RETRIES`             | Retries for a failed LLM API call before the error propagates (`0` disables retries)                                                                                                                                                                                                                                                                                         | `2`     |

### Jobs API

The [Jobs API](https://docs.daivagent.com/dev/features/jobs-api/index.md) runs the agent from your own code.

| Variable                             | Description                                                                                                                                                                                                                                                  | Default             |
| ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------- |
| `DAIV_JOBS_THROTTLE_RATE`            | Rate limit for job submissions per authenticated user. Format: `N/sec`, `N/min`, `N/hour`, or `N/day`, or the short forms `N/s`, `N/m`, `N/h` and `N/d`                                                                                                      | `20/hour`           |
| `DAIV_JOBS_MAX_SESSION_REPOSITORIES` | How many repositories one shared session can hold, the main one included. `2` to `20`                                                                                                                                                                        | `5`                 |
| `DAIV_JOBS_MAX_HANDOFF_REPOSITORIES` | How many repositories one hand-off, job submission, schedule or schedule template can take, one session each. Lowering it never stops a saved [schedule](https://docs.daivagent.com/dev/features/scheduled-jobs/#schedule-fields) from running. `1` to `100` | `20`                |
| `DAIV_JOBS_CI_IDENTITY_AUDIENCE`     | The audience (`aud`) a [CI identity token](https://docs.daivagent.com/dev/features/jobs-api/#ci-identity-tokens) must carry. *env-only*                                                                                                                      | `DAIV_EXTERNAL_URL` |

### Diff to metadata

Generates pull request titles, descriptions and commit messages from diffs.

| Variable                                    | Description                                   | Default                                   |
| ------------------------------------------- | --------------------------------------------- | ----------------------------------------- |
| `DAIV_DIFF_TO_METADATA_MODEL_NAME`          | Primary model for diff-to-metadata generation | `openrouter:google/gemini-3.8-flash`      |
| `DAIV_DIFF_TO_METADATA_FALLBACK_MODEL_NAME` | Fallback model if the primary model fails     | `openrouter:deepseek/deepseek-v4.1-flash` |

### Titling

Generates short titles for sessions and runs from the user's initial prompt.

| Variable                           | Description                               | Default                                 |
| ---------------------------------- | ----------------------------------------- | --------------------------------------- |
| `DAIV_TITLING_MODEL_NAME`          | Primary model for title generation        | `openrouter:openai/gpt-6-luna`          |
| `DAIV_TITLING_FALLBACK_MODEL_NAME` | Fallback model if the primary model fails | `openrouter:anthropic/claude-haiku-5.5` |

### Memory

Learns from finished runs, consolidates what they teach into a per-repository document, and injects it into future runs. Admins can also set these on the **Memory** page: `DAIV_MEMORY_ENABLED` with the [switch at its top](https://docs.daivagent.com/dev/features/memory/#turn-memory-on-or-off), the others in its [**Settings** view](https://docs.daivagent.com/dev/features/memory/#change-the-memory-settings).

| Variable                                         | Description                                                                                                                                                            | Default                                 |
| ------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------- |
| `DAIV_MEMORY_ENABLED`                            | Capture learnings from finished runs, consolidate them, and inject them into future runs. A per-repository `.daiv.yml` flag can still opt an individual repository out | `true`                                  |
| `DAIV_MEMORY_EXTRACTION_MODEL_NAME`              | Cheap model that extracts candidate observations from each finished run's transcript                                                                                   | `openrouter:openai/gpt-6-luna`          |
| `DAIV_MEMORY_EXTRACTION_FALLBACK_MODEL_NAME`     | Fallback model when the extraction model fails                                                                                                                         | `openrouter:anthropic/claude-haiku-5.5` |
| `DAIV_MEMORY_CONSOLIDATION_MODEL_NAME`           | Model that rewrites the memory document. Leave empty to reuse the repository's agent model                                                                             | *(none)*                                |
| `DAIV_MEMORY_CONSOLIDATION_MIN_PENDING`          | Consolidate once at least this many pending observations have accumulated (subject to the consolidation interval below)                                                | `10`                                    |
| `DAIV_MEMORY_CONSOLIDATION_MAX_PENDING_AGE_DAYS` | Consolidate a repository that is still below the threshold above once its oldest pending observation reaches this age, so low-volume repositories still form memory    | `7`                                     |
| `DAIV_MEMORY_CONSOLIDATION_MIN_INTERVAL_HOURS`   | Minimum hours between consolidations for the same repository                                                                                                           | `24`                                    |
| `DAIV_MEMORY_MAX_LINES`                          | Cap on the memory document length in lines; entries beyond it are evicted                                                                                              | `200`                                   |
| `DAIV_MEMORY_MAX_BYTES`                          | Cap on the memory document size in bytes; entries beyond it are evicted                                                                                                | `10240`                                 |

### Run classifier

Classifies the report of each finished scheduled run into an envelope.

| Variable                                  | Description                                                                 | Default                                 |
| ----------------------------------------- | --------------------------------------------------------------------------- | --------------------------------------- |
| `DAIV_RUN_CLASSIFIER_MODEL_NAME`          | Model that classifies each finished scheduled run's report into an envelope | `openrouter:openai/gpt-6-luna`          |
| `DAIV_RUN_CLASSIFIER_FALLBACK_MODEL_NAME` | Fallback model when the classifier model fails                              | `openrouter:anthropic/claude-haiku-5.5` |

### Pipeline watch

Watches the CI of merge requests DAIV publishes and spends a bounded number of agent runs fixing failures; see [Pipeline watch](https://docs.daivagent.com/dev/features/pipeline-watch/index.md).

| Variable                           | Description                                                                          | Default |
| ---------------------------------- | ------------------------------------------------------------------------------------ | ------- |
| `DAIV_PIPELINE_WATCH_ENABLED`      | Watch CI on merge requests DAIV publishes and try to fix failures                    | `true`  |
| `DAIV_PIPELINE_WATCH_MAX_ATTEMPTS` | How many fix attempts to spend on one merge request before handing back (at least 1) | `3`     |

______________________________________________________________________

## Deployment files

The sample deployment files set the variables below. The `DAIV_SANDBOX_*` variables configure the [daiv-sandbox](https://github.com/srtab/daiv-sandbox) container, not the DAIV app, and Docker reads `DAIV_IMAGE_TAG` when it starts the stack. daiv-sandbox's [settings reference](https://github.com/srtab/daiv-sandbox/blob/v1.0.0/deploy/env.example) lists every setting of the sandbox service, with its default.

| Variable                           | Read by         | Description                                                                                                                                               | Default  | Example                                    |
| ---------------------------------- | --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- | -------- | ------------------------------------------ |
| `DAIV_SANDBOX_EGRESS_CA_CERT_FILE` | Sandbox service | Path to the egress CA certificate that the sandbox's egress proxy signs with. Set it together with the key file: the sandbox does not start with only one | *(none)* | `/run/secrets/daiv_sandbox_egress_ca_cert` |
| `DAIV_SANDBOX_EGRESS_CA_KEY_FILE`  | Sandbox service | Path to the egress CA private key. Without both files, the sandbox answers `400` to a session that needs the egress proxy, and the run fails              | *(none)* | `/run/secrets/daiv_sandbox_egress_ca_key`  |
| `DAIV_IMAGE_TAG`                   | Docker          | Tag of the DAIV image that the sample services pull; pin it to roll back to a build                                                                       | `3.0.0`  | `sha-5e4f0d0`                              |

To create the egress CA and store it as secrets, see [Deployment](https://docs.daivagent.com/dev/getting-started/deployment/index.md).
