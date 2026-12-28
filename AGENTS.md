# AGENTS.md

<!-- bmad:context -->
<!-- Verified 2026-12-11 against a7e867a0a. Managed by bmad-project-context; edits inside this block are replaced on refresh. Keep anything you want preserved outside the markers. -->

## DAIV

DAIV runs a coding agent on GitLab and GitHub repositories: Django 6 under ASGI, the agent on
Deep Agents and LangGraph, its commands in daiv-sandbox. This file holds no rules; it points
to where they live, so there is only ever one place to change them. The rules are in
`constitutions/`: `constitutions/constitution.md` is the charter, and its Governance section
ranks the documents against this file and the code.

## Policy

Read the charter and `constitutions/glossary/README.md` (the words to use, not synonyms) at
the start of every session. Each document below owns the rules for its subject and stays
normative within it; read it when its trigger matches what you are doing.

- `constitutions/architecture/layering.md` — the app layers, import contracts, the
  `Workspace`, the extension points. Adding a module or package, importing across apps, or
  adding an agent tool, a skill, a view or an endpoint.
- `constitutions/architecture/agent-runtime.md` — how a run is queued, how a tool changes
  state, the middleware order, repository memory. Queuing or starting a run, adding an agent
  tool or a middleware, or touching `daiv/memory/`.
- `constitutions/patterns/code-organization.md` — whether behaviour is a class's method or a
  function. Adding a module, a function or a helper.
- `constitutions/patterns/security.md` — the sandbox, egress, credentials, inbound
  authentication, accounts, repository access, run artifacts, cryptography. Touching any of
  them, adding an entry point or an admin page, handling a secret, or choosing an algorithm
  or a TLS setting.
- `constitutions/patterns/platforms-and-providers.md` — GitLab and GitHub parity, providers,
  models, shared identifiers. Calling the git platform, or choosing or configuring a model.
- `constitutions/patterns/errors.md` — failure results, logging, disclosure, run binding.
  Adding an error path, a log line, a tool's failure result, or an entry point that runs the
  agent.
- `constitutions/patterns/tests.md` — test layout, what to test, isolation. Planning or
  verifying a change, or writing tests.
- `constitutions/patterns/agent-evals.md` — measuring agent behaviour. Changing a prompt, a
  built-in skill, a tool description, a subagent, or a middleware that changes what the model
  sees.
- `constitutions/patterns/user-docs.md`, and the pages under `docs/` it governs — what a page
  holds, how it is written and checked. Changing a feature, setting or behaviour users see,
  or writing a page under `docs/`.
- `constitutions/patterns/blog-posts.md` — what a daivagent.com post holds, how it is written
  and checked. Writing, editing or reviewing a post under `daiv/blog/posts/`.
- `DESIGN.md` — design tokens, components, UI patterns. Changing a template or styles.

## Where things are

Apps are listed bottom layer first; `constitutions/architecture/layering.md` says which may
import which.

| Path | What |
| --- | --- |
| `constitutions/` | The rules, the patterns, the glossary |
| `daiv/daiv/` | Settings components, URLs, ASGI, and `api.py`, which mounts every app's router |
| `daiv/core/` | The sandbox client, Redis, shared constants, the site configuration's data (`SiteConfiguration`, `Provider`, `site_settings`), `base.html` and the app-agnostic partials |
| `daiv/codebase/` | Git-platform access only: the GitLab and GitHub clients (`clients/`), `.daiv.yml`, repository authorization, the repository catalog |
| `daiv/sandbox_envs/` | Sandbox environments: image, resources, egress policy, secrets |
| `daiv/accounts/` | Identity: users, sign-in (allauth adapters, OAuth), API keys, user admin, the avatar and owner partials, the owner filter (`owners.py`). `api/` also holds the admin endpoints for a service account's repository list and its subscribers |
| `daiv/skills/` | Skills: the uploaded ones and their archives, the catalog of a run's skills (`catalog.py`), their usage |
| `daiv/plugins/` | Claude Code plugins a person installs from git: the locked-down fetcher (`sources.py`), the manifest reader, the version store, the install review, the refresh and the updates it holds (`updates.py`, `holds.py`), the set a run loads (`runs.py`) |
| `daiv/slash_commands/` | The composer's `/` commands: parser, registry, actions |
| `daiv/automation/` | The agent. `agent/` is runtime only: middlewares, built-in skills (`agent/skills/`), deferred tools, a run's context (`agent/context.py`); the model picker is `picker/` |
| `daiv/mcp_connectors/` | The external MCP servers the agent connects to (`MCPServer`); its app label is still `mcp_servers` |
| `daiv/sessions/` | Sessions and runs: the executor, the run queue (`queue.py`), the inbox, delegation, live streams, pipeline watch, artifacts, spend |
| `daiv/memory/` | Repository memory: extraction, consolidation, rendering |
| `daiv/schedules/` | Scheduled jobs |
| `daiv/notifications/` | Notifications and their channels, Needs you, run classification |
| `daiv/chat/` | The chat composer, and the chat API that runs a turn detached from its request |
| `daiv/jobs/` | The jobs REST API |
| `daiv/mcp_api/` | DAIV's own MCP endpoint (`server.py`, mounted at `/mcp`), its OAuth discovery and client registration |
| `daiv/webhooks/` | The GitLab and GitHub webhook callbacks, the `address_*` tasks and the addressors; mounted at `/codebase` so the URLs stay `/api/codebase/callbacks/{gitlab,github}` |
| `daiv/configuration/` | The site-configuration UI |
| `daiv/dashboard/` | The app shell: the dashboard and home pages, the sidebar and its badges, and `base_app.html`, which every signed-in page extends |
| `daiv/blog/` | The daivagent.com blog |
| `tests/` | `unit_tests/`, mirroring `daiv/`; `integration_tests/`, which call real models |
| `evals/` | Agent evals, not run by `make test`; ReviewBench, for `/code-review`, in `evals/results/reviewbench/` |
| `docs/` | The user documentation |
| `docker/` | The local stack and the production image |

Read the module docstring of the area you change; detailed behaviour lives there, not here
(`automation/agent/chat_models.py`, `core/ui_events.py`, `sessions/live/relay.py`,
`sessions/pipeline_watch/`, `sessions/inbox/`).

## Running and verifying

```bash
make up                  # this checkout's stack; a git worktree gets its own (CONTRIBUTING.md "Worktree stacks")
make lint-fix            # lint and format, fixing what it can; prefer it to make lint when every untracked file is yours
#   it also rewrites untracked .py files (unsafe fixes on); otherwise fix only your own:
#   uv run --only-group=dev ruff check --fix <files>; uv run --only-group=dev ruff format <files>
make lint                # check only: ruff, pyproject-fmt, Djade, the import contracts; CI gate
make lint-typing         # ty over daiv/ in the full environment; CI gate
make lint-imports        # the import contracts in .importlinter; part of make lint
make lint-design         # the design.md linter on DESIGN.md (npx, needs Node); not part of make lint, but a CI gate
make test                # the unit suite with coverage, which also checks that templates and scripts mark their text; CI gate
make test-layout         # every page and menu fits a phone, in Chrome; CI gate
make check-translations  # every shipped language's catalogs, refreshed in a temporary copy: none stale, fuzzy, conflicting or broken; CI gate
uv run --only-group=dev djade --target-version 6.0 <file>   # a new template: make lint sees tracked files only, CI sees it
uv run --only-group=dev prek run <hook> --all-files         # the git hooks; pre-commit cannot parse .pre-commit-config.yaml
make makemessages        # rewrites every app's .po catalog; git restore the ones your change did not touch
make integration-tests   # real LLM calls; needs docker/local/app/config.secrets.env; not a gate

make eval-prompts SUITES="skills todos" OUT=eval-runs/before.jsonl   # DAIV_EVAL_REPEATS passes (3) on EVAL_MODEL
#   DAIV_EVAL_PLUGINS=<dir>,<dir> puts those Claude Code plugins in every run of the side that sets it
#   suites: ask_user skills todos web_search subagents code_review inbox delegation browser verification session_url follow_up
uv run evals/compare_runs.py BEFORE.jsonl AFTER.jsonl   # the pull request's table and verdict
#   "unconfirmed" prints a make eval-prompts CASES=... re-run per side; pass both with --confirm
```

<!-- /bmad:context -->
