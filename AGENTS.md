# AGENTS.md

This file holds **no rules**. It points to where the rules live, so there is only ever one
place to change them.

## Read first

`constitutions/index.md` — the reading order. Start there, every session.

`constitutions/constitution.md` is the charter — the principles, the technology, the
workflow and the governance, which ranks the documents against this file and the code.
The rules themselves are in the documents beside it.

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
| `daiv/accounts/` | Identity only: users, sign-in (allauth adapters, OAuth), API keys, user admin, the avatar partial |
| `daiv/skills/` | Global custom skills and their usage |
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

## Commands

```bash
make up                  # this checkout's stack; a git worktree gets its own (CONTRIBUTING.md "Worktree stacks")
make lint-fix            # lint and format, fixing what it can; prefer it to make lint
make lint                # check only: ruff, pyproject-fmt, Djade, the import contracts; CI gate
make lint-typing         # ty over daiv/ in the full environment; CI gate
make lint-imports        # the import contracts in .importlinter; part of make lint
make lint-design         # the design.md linter on DESIGN.md (npx, needs Node); not part of make lint
make test                # the unit suite with coverage; CI gate
uv run --only-group=dev djade --target-version 6.0 <file>   # a new template: make lint sees tracked files only, CI sees it
make integration-tests   # real LLM calls; needs docker/local/app/config.secrets.env; not a gate

make eval-prompts SUITES="skills todos" OUT=eval-runs/before.jsonl   # DAIV_EVAL_REPEATS passes (3) on EVAL_MODEL
#   suites: ask_user skills todos web_search subagents code_review inbox delegation browser
uv run evals/compare_runs.py BEFORE.jsonl AFTER.jsonl   # the pull request's table and verdict
#   "unconfirmed" prints a make eval-prompts CASES=... re-run per side; pass both with --confirm
```

## Before you change code

Read the module docstring of the area you change; detailed behaviour lives there, not here
(`automation/agent/chat_models.py`, `core/ui_events.py`, `sessions/live/relay.py`,
`sessions/pipeline_watch/`, `sessions/inbox/`).
