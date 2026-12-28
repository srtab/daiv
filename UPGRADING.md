# Upgrading

This guide lists what you must do to upgrade across a release with breaking changes. Each
section covers one upgrade; [`CHANGELOG.md`](CHANGELOG.md) lists every change.

## Upgrade from 3.0.0

Four changes need steps: the sandbox service's version, who can trigger DAIV, which hosts DAIV
may reach, and where uploaded skills live. Do each step before you upgrade, unless the step says to do it after. Update the
rest of the deployment together with DAIV, and stop the old containers before you start the new
version, as [Stop the old containers first](#stop-the-old-containers-first) describes.

### Upgrade the sandbox service to 1.0

DAIV now requires daiv-sandbox 1.0 or later. Runs still start on an older sandbox, but DAIV logs
an error each time it finds one.

1. Run `ghcr.io/srtab/daiv-sandbox:1.0`, as the samples in
   [Deployment](https://docs.daivagent.com/latest/getting-started/deployment/) do. To move an
   older sandbox, follow [Upgrading to 1.0](https://github.com/srtab/daiv-sandbox/blob/v1.0.0/docs/upgrading-to-1.0.md).
2. At least 5 minutes after you upgrade DAIV, in **Settings** → **Sandbox environments**, select
   **Settings** at the top of the page and check that it shows no
   `DAIV requires daiv-sandbox 1.0 or later` warning. The view reflects the sandbox service
   within 5 minutes, and until then can show an answer from before the upgrade, without a
   version.

### Check who can trigger DAIV

Labelling an issue for DAIV or mentioning DAIV now needs write access to the repository, unless
the repository's `.daiv.yml` lists `allowed_usernames`: GitLab Developer or above, GitHub write,
maintain or admin.

1. In DAIV's logs, check that the repository access sync logs none of these messages, where
   `<repository>` is a repository's path:
   - `Repository access sync: failed to list repositories`
   - `Repository access sync: failed to sync <repository> (keeping previous rows)`
   - `Repository access sync: failed to refresh <count> unchanged repositories`
   - `Repository access sync: <repository> returned no members but had prior rows; keeping previous rows`

   Each means the sync didn't refresh some repositories' roles. DAIV reads roles from this
   sync, and on a repository whose roles are older than `CODEBASE_REPO_ACCESS_HARD_TTL_HOURS` it
   ignores labels and mentions from everyone `allowed_usernames` doesn't list.
2. On each repository whose `.daiv.yml` has no `allowed_usernames` and where someone without
   write access should keep triggering DAIV, add `allowed_usernames` listing everyone who
   triggers DAIV there:
   - accounts without write access: GitLab Guests and Reporters, GitHub read-only collaborators
     and, on a public repository, accounts outside it;
   - automation with no role in the repository, such as a GitHub App or `github-actions[bot]`
     adding a bot label, or GitLab's Service Desk bot opening an issue;
   - everyone with write access who triggers DAIV there, by a label, a mention or a CI job's
     identity token, because the list replaces the role check and also limits who a CI identity
     token may start a job for.

See [Access control](https://docs.daivagent.com/latest/customization/repository-config/#access-control).

### Open the internal hosts DAIV must reach

DAIV now refuses outbound requests that members or the agent point at DAIV's own network.

1. Move personal MCP servers on internal hosts to global servers, which an admin adds, or list
   those hosts' networks in the **Internal networks** site setting. Otherwise a personal server
   whose host is a name reserved for local use, such as `.local` or `.internal`, or resolves to
   a private, loopback, link-local or other non-public address stops loading in runs and fails
   **Test connection** and **Refresh tools**.
2. List the networks of the intranet hosts `web_fetch` must reach in the **Internal networks**
   site setting, or in `DAIV_ALLOWED_INTERNAL_NETWORKS`. It refuses every other internal host,
   auth headers configured for it included. Every member can then reach those networks through
   `web_fetch` and personal MCP servers, so leave DAIV's own Docker network out.
3. If the worker reaches the internet only through a proxy, let the worker resolve public host
   names. `web_fetch` and personal MCP servers refuse a host the worker cannot resolve, even when
   the proxy could.

### Move the uploaded skills

DAIV now keeps the skills uploaded on the **Skills** page in the database and on the media volume,
instead of in the directory `DAIV_AGENT_CUSTOM_SKILLS_PATH` names (`/home/daiv/data/skills`). The
upgrade imports the ones it finds in that directory, as the `app` container sees it.

1. Back up PostgreSQL and the media volume.
2. If you never mounted that directory into `app`, the uploaded skills exist only inside the
   container and are gone once it is replaced. Before you upgrade, open each skill under
   **Custom skills** and select **Download zip**. After the upgrade, upload each ZIP again.
3. If you mounted it, keep the mount on `app` read-write for the upgrade. The import adds a ZIP
   for each skill that has none, and replacing or deleting an imported skill later removes its
   old files.
4. Check that the image of every sandbox environment has `tar` and `gzip`. The image now unpacks the
   skills itself, instead of the sandbox service, and a run on an image without them fails.
5. After the upgrade, look in the `app` container's logs for errors that name a skill whose files
   were not found, and upload those skills again.
6. If you keep no skills of your own in the directory, remove the mount once no upload is
   missing. Skills you put there yourself keep loading from it.

To go back to 3.0.0, reverse the import before you change the image: with the new image still
running, run `django-admin migrate skills 0004` in the `app` container, then deploy 3.0.0 at once.
Uploads made or replaced since the upgrade have no files in the old directory, so download their
ZIPs first and upload them again after. The command also deletes every skill members uploaded for
their own runs, and an admin can't download those, so have each member download their own ZIPs
before you run it.

### Stop the old containers first

Members can now upload skills that only their own runs load. A 3.0.0 container doesn't know about
them. If one continues a session in which such a skill ran, it keeps that person's skill files in
the sandbox for whoever the run acts for, and can copy the skill's text into the repository's
memory. So don't let old and new containers run side by side. That includes `app`, which runs the
chat turns: the deployment guide's Swarm stack starts its new container before it stops the old one.

1. Stop every container that runs the agent: `app`, `worker`, and `worker-interactive` if you have
   one. DAIV is offline until step 3, and a run under way ends as interrupted.
   - With Compose, run `docker compose stop app worker worker-interactive`.
   - With Swarm, scale the services to 0 with `docker service scale`.
2. Check that none of these containers is running, on any server.
3. Deploy the new version. With Swarm, scale the services back up if your stack file doesn't set
   their replicas.

### Bring the deployment up to date

1. If you copied the deployment guide's Nginx configuration, remove its
   `add_header Strict-Transport-Security` line. DAIV sends that header itself.
2. If you copied the guide's Compose or Swarm example, stop port 8000 from being reachable from
   outside the server. Otherwise clients can skip Nginx and set the `X-Forwarded-Proto` header
   DAIV trusts.
   - With Compose, publish it as `127.0.0.1:8000:8000`.
   - With Swarm, block it in your cloud provider's firewall, because Swarm ignores a host IP.
3. On GitHub, to show a running `/code-review` as a check run, give the GitHub App the **Checks**
   permission with **Read & Write** access, and accept it on each installation.

## Upgrade from 2.0.0

DAIV now runs every agent run in the sandbox, adds a web dashboard with sign-in, and moves
most configuration from environment variables into the database. Do these steps in order.

### Before you upgrade

1. Back up PostgreSQL and Redis. Several migrations cannot be reversed, so going back to
   2.0.0 means restoring the backup.
2. Let the worker finish every queued task, then stop it. Task names changed, so a task that
   2.0.0 queued does not run after the upgrade.
3. Decide on `DAIV_ENCRYPTION_KEY`. The first start encrypts the provider API keys, and later
   the other secrets you enter in the dashboard, with this key, or with a key derived from
   `DJANGO_SECRET_KEY` when it is unset. Changing either key afterwards makes those secrets
   unreadable.
4. Upgrade daiv-sandbox to 0.6.0 or later, and give it an egress CA through
   `DAIV_SANDBOX_EGRESS_CA_CERT_FILE` and `DAIV_SANDBOX_EGRESS_CA_KEY_FILE`, as in steps 2 and
   3 of [Deploy with Docker Swarm](https://docs.daivagent.com/latest/getting-started/deployment/#deploy-with-docker-swarm).
   Every run fails without the CA, because git traffic goes through the egress proxy.
   Setting `DAIV_SANDBOX_REDIS_URL` on the sandbox turns on its session locks and idle
   reaping.
5. Run Redis 8 or later, with the agent's checkpoints on database `0`: leave
   `DJANGO_REDIS_CHECKPOINT_URL` unset, or point it at `/0`.

### Update the deployment

Compare your stack or Compose file with the samples in
[Deployment](https://docs.daivagent.com/latest/getting-started/deployment/), then:

- Remove the `mcp-proxy` service and its secrets, and revoke the DAIV API key it used.
- Run the scheduler, one replica, and the sandbox. Both are required.
- Mount one shared volume at `/home/daiv/data/media` on the `app` container and every
  worker, for run artifacts and tool files.
- Optionally, add a worker that runs `sh /home/daiv/start-worker interactive`, and pass
  `default` to the existing worker, so titles and notifications don't wait behind agent runs.
- Raise the open-files limit (`nofile`) to 65536, as the samples do.
- Serve DAIV over HTTPS: the dashboard's sign-in cookie is `Secure`.
- Set the `EMAIL_*` variables so DAIV can send sign-in codes and notifications.

### Update environment variables

DAIV ignores a removed variable without a warning, so check each one:

| 2.0.0 variable | Action |
|---|---|
| `CODEBASE_GITLAB_WEBHOOK_SECRET` or `CODEBASE_GITHUB_WEBHOOK_SECRET` | Set the one for your platform. Without it, the `app` container fails to start and every webhook gets `401`. |
| `AUTOMATION_WEB_SEARCH_*` | Rename to `DAIV_WEB_SEARCH_*`. |
| `AUTOMATION_WEB_FETCH_*` | Rename to `DAIV_WEB_FETCH_*`. `AUTOMATION_WEB_FETCH_PROXY_URL` keeps its name. |
| `DIFF_TO_METADATA_MODEL_NAME`, `DIFF_TO_METADATA_FALLBACK_MODEL_NAME` | Rename to `DAIV_DIFF_TO_METADATA_MODEL_NAME` and `DAIV_DIFF_TO_METADATA_FALLBACK_MODEL_NAME`. |
| `DAIV_AGENT_EXPLORE_MODEL_NAME` | Replace with `DAIV_AGENT_SUBAGENT_MODELS='{"explore": "<model>"}'`. DAIV still reads it for now, and `django-admin check` warns with `core.W001`. |
| `DAIV_AGENT_THINKING_LEVEL` or `DAIV_AGENT_MAX_THINKING_LEVEL` set to `None` | Set `off` instead. |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`, `OPENROUTER_API_KEY` | Keep them on the `app` container for the first start, which copies them into the database. Change them later under **Configuration → Providers**. |
| `OPENROUTER_API_BASE` | Set the base URL under **Configuration → Providers → OpenRouter**. |
| `DAIV_SANDBOX_BASE_IMAGE`, `DAIV_SANDBOX_CPU`, `DAIV_SANDBOX_MEMORY`, `DAIV_SANDBOX_NETWORK_ENABLED`, `DAIV_SANDBOX_EPHEMERAL` | Remove. Set the image, CPUs, memory and network on the **Default** sandbox environment instead. |
| `DAIV_SANDBOX_COMMAND_POLICY_DISALLOW` | Check `git` entries: the first argument must be the git subcommand, so `git -c …` no longer blocks anything. |
| `DAIV_SANDBOX_COMMAND_POLICY_ALLOW` | Remove. It has no effect. |
| `MCP_PROXY_*`, `MCP_SENTRY_*`, `MCP_CONTEXT7_*` | Remove. Configure the `sentry` and `context7` servers under **MCP servers** after the upgrade. |
| `DAIV_AGENT_DOCS_RESEARCH_MODEL_NAME` | Remove. |
| `CODEBASE_CLIENT=swe` | Use `gitlab` or `github`. |

A setting you leave unset takes the new default, including the default models, which all run
through OpenRouter. Without an OpenRouter key, set every model setting listed in
[Environment variables](https://docs.daivagent.com/latest/reference/env-variables/). A setting you
set in the environment overrides the dashboard and locks its field there.

### Update `.daiv.yml`

- DAIV ignores the `sandbox:` block. Create a sandbox environment for a repository that needs
  its own image, resources or network, and assign the repository to it; see
  [Sandbox environments](https://docs.daivagent.com/latest/features/sandbox-environments/). A
  repository can no longer turn the sandbox off.
- Move `sandbox.command_policy.disallow` entries to `DAIV_SANDBOX_COMMAND_POLICY_DISALLOW`,
  which applies to every repository. Per-repository `allow` entries have no replacement.
- Memory, pipeline watch, orchestration, merge request session links and the `AGENTS.md`
  suggestion are on by default. Turn them off per repository with `memory.enabled`,
  `pipeline_watch.enabled`, `orchestration.enabled`, `session_link` or `suggest_context_file`.

### Update the git platform

On GitLab:

1. After the first start, run `django-admin setup_webhooks --update`, so existing project
   webhooks get the secret and the merge request and pipeline events.
2. DAIV clones and pushes with short-lived project access tokens at the Developer role. Let
   Developers push to the branches DAIV creates. Minting these tokens needs the DAIV user to
   be a Maintainer, and on GitLab.com the Premium or Ultimate tier; without them, DAIV falls
   back to its personal access token.

On GitHub, in the GitHub App's settings:

1. Set the webhook secret to the value of `CODEBASE_GITHUB_WEBHOOK_SECRET`.
2. Add the **Actions: Read-only** permission, and **Workflows: Read and write** if DAIV should
   change files under `.github/workflows/`. Each installation owner must accept the new
   permissions.
3. Subscribe to the **Pull request**, **Pull request review comment** and **Workflow run**
   events.

See [Platform setup](https://docs.daivagent.com/latest/getting-started/platform-setup/).

### After the first start

1. Sign in to the dashboard. Every user from 2.0.0 becomes an admin, so `bootstrap_admin` is
   not needed: sign in with an emailed code, which needs the user's email address, or with
   GitLab or GitHub; see
   [Accounts and roles](https://docs.daivagent.com/latest/getting-started/accounts/).
2. Under **Users**, turn users who should not administer DAIV into members. A member reaches
   only the repositories their linked GitLab or GitHub account can reach.
3. Every user with an email address receives notification emails about their runs that found
   issues, need attention or failed.
4. Under **MCP servers**, add an `Authorization: Sentry-Bearer <token>` header to the `sentry`
   server and enable it; see [MCP tools](https://docs.daivagent.com/latest/customization/mcp-tools/).
   The `context7` server is on, without a key.
5. Recreate any custom sandbox image, resources or network access on the **Default** sandbox
   environment. Its image, `ghcr.io/astral-sh/uv:python3.14-bookworm`, is about 1.1 GB; pull
   it on the sandbox host ahead of the first run.

### Update API clients

- `POST /api/chat/completions` no longer speaks the OpenAI chat-completions format, and it
  counts against `DAIV_JOBS_THROTTLE_RATE`. `GET /api/models` is gone. Drive DAIV from code
  with the [Jobs API](https://docs.daivagent.com/latest/features/jobs-api/) or the
  [MCP endpoint](https://docs.daivagent.com/latest/features/mcp-endpoint/).
- `GET /api/automation/mcp-proxy/config/` is gone.
- Worker logs come from the `django.tasks` logger instead of `django_tasks`, and commands
  blocked by `DAIV_SANDBOX_COMMAND_POLICY_DISALLOW` are reported as `global_disallow`
  instead of `repo_disallow`. Update log queries and alerts that match the old names.
