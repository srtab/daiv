# Reading order

Read `constitution.md` and the glossary first, then each document whose trigger matches the
task. The charter's **Governance** section says how these documents rank against each other,
`AGENTS.md` and the code.

Architecture and pattern documents own the rules for their subjects, and remain normative
within them. Each entry names what the document owns, then when to read it. Paths are
relative to `constitutions/`.

1. `constitution.md` — the principles the rules serve, the gates, and how they change. Always.
2. `glossary/README.md` — the ubiquitous language: use these words, not synonyms. Always.
3. `../AGENTS.md` — the commands and where things are. Always.
4. `architecture/layering.md` — the app layers, import contracts, the `Workspace`, and the
   extension points. Adding a module or package, importing across apps, or adding an agent
   tool, a skill, a view or an endpoint.
5. `architecture/agent-runtime.md` — how a run is queued, how a tool changes state, the
   middleware order and repository memory. Queuing or starting a run, adding an agent tool or
   a middleware, or touching `daiv/memory/`.
6. `patterns/code-organization.md` — whether behaviour is a class's method or a function.
   Adding a module, a function or a helper.
7. `patterns/security.md` — the sandbox, egress, credentials, inbound authentication,
   accounts, repository access, run artifacts and cryptography. Touching any of them, adding
   an entry point or an admin page, handling a secret, or choosing an algorithm or a TLS
   setting.
8. `patterns/platforms-and-providers.md` — GitLab and GitHub parity, providers, models and
   shared identifiers. Calling the git platform, or choosing or configuring a model.
9. `patterns/errors.md` — failure results, logging, disclosure and run binding. Adding an
   error path, a log line, a tool's failure result, or an entry point that runs the agent.
10. `patterns/tests.md` — test layout, what to test, and isolation. Planning or verifying a
    change, or writing tests.
11. `patterns/agent-evals.md` — measuring agent behaviour. Changing a prompt, a built-in
    skill, a tool description, a subagent, or a middleware that changes what the model sees.
12. `patterns/user-docs.md` — what a documentation page holds, how it is written and how it
    is checked. Changing a feature, setting or behaviour users see, or writing a page under
    `docs/`.
13. `patterns/blog-posts.md` — what a daivagent.com blog post holds, how it is written and
    how it is checked. Writing, editing or reviewing a post under `daiv/blog/posts/`.
14. `../DESIGN.md` — design tokens, components and UI patterns. Changing a template or styles.
15. `../docs/` — the user documentation. Changing a feature, setting or behaviour users see.

There is no decision log. The reason for a rule sits beside the rule, in its _Prevents_ line,
and the commit that introduced it holds the rest.
