---
html_title: "Self-hosted SWE agents for GitLab and GitHub"
description: "DAIV turns issues into merge requests, answers review comments and fixes failing CI, running every agent in a sandbox you control with the LLM you choose."
---

<p align="center">
  <img src="assets/logo-light.svg#only-light" alt="DAIV" width="400">
  <img src="assets/logo.svg#only-dark" alt="DAIV" width="400">
</p>

<h1 align="center">Open-source, self-hosted SWE agents for GitLab &amp; GitHub</h1>
<p align="center">
  Turn issues into merge requests, answer review comments, and fix failing CI —
  with every agent running in a sandbox you control, the network egress you define,
  and the LLM provider you choose.
</p>

<p align="center">
  <img src="https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fsrtab%2Fdaiv%2Fmain%2Fpyproject.toml" alt="Python Version">
  <a href="https://github.com/srtab/daiv/blob/main/LICENSE"><img src="https://img.shields.io/github/license/srtab/daiv" alt="License"></a>
  <a href="https://github.com/srtab/daiv/actions"><img src="https://github.com/srtab/daiv/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
</p>

---

DAIV (pronounced "dive", from *dev* + *AI*) is an open-source, self-hosted AI coding agent for GitLab and GitHub that turns issues into merge requests, answers review comments and fixes failing CI. It works through webhooks — no new tools to adopt, no context-switching. Beyond your Git workflow, DAIV plugs into your editor over **MCP** and ships with an optional **self-hosted dashboard** to chat with the agent, start and watch runs, schedule jobs, and review what changed. You host it, you pick the model, and every task executes in an isolated sandbox whose network access you define.

## Three ways to put DAIV to work

### In your git platform

- **[Issue addressing](features/issue-addressing.md)** — DAIV reads a labelled issue, proposes a plan, and — once you approve — opens a merge/pull request with the implementation.
- **[Pull request assistant](features/pull-request-assistant.md)** — answers reviewer comments, applies requested changes, and repairs failing CI/CD pipelines, all inside the merge/pull request thread.
- **[Slash commands and skills](features/slash-commands.md)** — invoke `/plan`, `/code-review`, `/help`, and your own custom skills straight from issues and merge requests.

### From your editor and pipelines

- **[MCP endpoint](features/mcp-endpoint.md)** — connect Claude Code, Cursor, or Codex CLI over the [Model Context Protocol](https://modelcontextprotocol.io/) and delegate tasks without leaving your editor.
- **[Jobs API](features/jobs-api.md)** — trigger agents programmatically from CI, scripts, or other tools, then poll for the result.

### From the dashboard

- **[Sessions](features/sessions.md)** — a unified workspace and history: chat with the agent live, start background runs, and see every execution — webhook, API, MCP, scheduled, or manual — in one list, with retries.
- **[Scheduled jobs](features/scheduled-jobs.md)** — run agents on any cron schedule: dependency audits, code-quality scans, stale-branch cleanup, and more.
- **[Orchestration](features/orchestration.md)** — let the agent fan work out as tailored jobs, across your other repositories or as new sessions on the same one, then report the combined result.
- **[Sandbox environments](features/sandbox-environments.md)** — define a reusable runtime once: base image, CPU/memory, **network egress policy**, and encrypted secrets, scoped to the repositories you choose.
- **Per-run model & effort** — pick the LLM and thinking effort for each run.
- **[Notifications](features/notifications.md)** — know the moment work finishes, in the app, by email, in Rocket.Chat or on Telegram.
- **[Merge metrics](features/merge-metrics.md)** — track code velocity with commit-level DAIV-vs-human attribution.

## Quick example

1. **You create an issue:** "Add rate limiting to the API endpoints"
2. **DAIV posts a plan:** Analyzes the codebase and proposes implementation steps
3. **You approve:** Comment `@daiv proceed`
4. **DAIV implements:** Creates a merge request with the code changes
5. **Reviewer asks for changes:** "@daiv use Redis instead of in-memory storage"
6. **DAIV updates the code:** Modifies the implementation and pushes

## Under the hood

DAIV is powered by [Deep Agents](https://github.com/langchain-ai/deepagents), a general-purpose deep-agent framework built on [LangGraph](https://langchain-ai.github.io/langgraph/) with sub-agent spawning, a middleware stack, and a virtual filesystem. On top of it, DAIV adds:

- **[Subagents](features/subagents.md)** — specialized agents for fast codebase exploration and complex multi-step tasks.
- **[Sandbox](features/sandbox.md)** — secure command execution for tests, builds, linters, and package management inside an isolated Docker container.
- **[MCP tools](customization/mcp-tools.md)** — external integrations over the [Model Context Protocol](https://modelcontextprotocol.io/), such as Sentry for error tracking.
- **[Monitoring](reference/monitoring.md)** — trace every agent execution with [LangSmith](https://www.langchain.com/langsmith) to analyze performance and spot issues.
- **Scalable Workers** — background workers scale horizontally by adding replicas, with a dedicated scheduler for recurring jobs.
- **[LLM providers](getting-started/llm-providers.md)** — run on OpenRouter, Anthropic, OpenAI, or Google, or on your own OpenAI-compatible server (vLLM, llama.cpp, LiteLLM) — your keys, your choice.

For the tools the agent works with and when each is on, see [Agent tools](reference/agent-architecture.md).

## Supported platforms

<div class="grid cards" markdown>

-   :simple-gitlab: **GitLab**

    ---

    GitLab.com and self-hosted instances. Full feature support.

-   :simple-github: **GitHub**

    ---

    GitHub.com and GitHub Enterprise. Full feature support.

</div>

## Get started

<div class="grid cards" markdown>

-   **Try it in 15 minutes**

    ---

    Run DAIV on one machine and turn a GitLab issue into a merge request.

    [:octicons-arrow-right-24: Quickstart](getting-started/quickstart.md)

-   **Deploy DAIV**

    ---

    Install and run DAIV with Docker Compose or Docker Swarm.

    [:octicons-arrow-right-24: Deployment](getting-started/deployment.md)

-   **Connect your repository**

    ---

    Link DAIV to your GitLab or GitHub repository.

    [:octicons-arrow-right-24: Platform setup](getting-started/platform-setup.md)

-   **Choose your LLM**

    ---

    Configure OpenRouter, Anthropic, OpenAI, or Google as your provider.

    [:octicons-arrow-right-24: LLM providers](getting-started/llm-providers.md)

-   **Customize behavior**

    ---

    Tailor DAIV to your team with `.daiv.yml`, skills, and MCP tools.

    [:octicons-arrow-right-24: Repository configuration](customization/repository-config.md)

-   **Use from your editor**

    ---

    Connect Claude Code, Cursor, or Codex CLI to DAIV via MCP.

    [:octicons-arrow-right-24: MCP endpoint](features/mcp-endpoint.md)

-   **Automate recurring tasks**

    ---

    Run agents on a schedule — dependency audits, cleanup, reports, and more.

    [:octicons-arrow-right-24: Scheduled jobs](features/scheduled-jobs.md)

</div>

## Comparisons with other coding agents

The DAIV website compares where each tool runs, which git platforms and models it supports, how work starts, and what it costs:

- [DAIV and GitHub Copilot](https://daivagent.com/compare/github-copilot/)
- [DAIV and GitLab Duo](https://daivagent.com/compare/gitlab-duo/)
- [DAIV and Claude Code](https://daivagent.com/compare/claude-code/)
- [DAIV and OpenHands](https://daivagent.com/compare/openhands/)

## Contributing

DAIV is open-source under Apache 2.0. See [Community](community.md) for how to contribute, report issues, and get support.
