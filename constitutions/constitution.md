# DAIV Constitution

Companion rules are indexed in the Policy section of [AGENTS.md](../AGENTS.md). Every rule
names the failure it prevents; implementation mechanics and current gaps are linked references.

## Core Principles

### I. Secure and Isolated by Default

DAIV runs an agent against other people's repositories with their credentials, so every path
fails closed. The agent's commands run only in a sandbox, whose network is closed unless an
allow-list opens it. Credentials are the narrowest and shortest-lived the platform allows. A
user reaches only the repositories their git platform lets them reach.

**Prevents:** untrusted code running on the DAIV host, exfiltration through open egress,
credentials that outlive or outreach their purpose, and unauthenticated or unauthorised runs.

**Rules:** `patterns/security.md`.

### II. Enforced Architecture Boundaries

Apps depend on the apps below them and nothing else; the import contracts are binding, and
an exception is a reviewed design decision. Within an app, behaviour SHOULD be a method of
the class that owns its concern. Agent code asks its `Workspace` rather than branching on run
mode, and every concern uses the extension point that already exists for it.

**Prevents:** trigger apps coupled to each other or to the runtime, features that work in
one run mode only, parallel mechanisms for one job, and modules of loose helpers whose owner
nobody can tell.

**Rules:** `architecture/layering.md`, `architecture/agent-runtime.md`,
`patterns/code-organization.md`.

### III. Platform and Provider Neutrality

A feature works on GitLab and GitHub unless its plan scopes it to one and says why.
Behaviour never depends on a hardcoded LLM provider or model, and every default can be
overridden by the operator.

**Prevents:** users on one platform or provider silently losing features, and deployments
locked to a provider they have no key for.

**Rules:** `patterns/platforms-and-providers.md`.

### IV. Tests Prove Project Behavior (NON-NEGOTIABLE)

Every behaviour change ships with tests that fail without it. Tests cover DAIV's own logic,
not the framework's, make no real LLM or network calls, and leave no state behind. Evidence
is what was actually run.

**Prevents:** green builds that prove nothing, suites that break on upgrades without finding
a bug, and failures that depend on test order.

**Rules:** `patterns/tests.md`.

### V. Measured Agent Behavior

A change meant to alter agent behaviour is a claim about the model. It SHOULD be measured
before and after; an unmeasured change says so, and no improvement or regression is claimed
without the comparison behind it.

**Prevents:** prompt changes shipped on intuition, and run-to-run noise reported as a result.

**Rules:** `patterns/agent-evals.md`.

### VI. Honest Failure Handling

Failures reach whoever can act on them: the agent through a tool's result, the operator
through an ERROR log. A usable partial result is returned flagged as degraded rather than
discarded. Nothing reports a success that did not happen, and no failure discloses a secret.

**Prevents:** silent failures behind a clean Sentry, wasted agent work, users trusting work
that did not land, and disclosure through error paths.

**Rules:** `patterns/errors.md`.

### VII. Documentation Users Can Act On

The user documentation is part of the change: a feature, setting or behaviour users see
ships with the pages that describe it. A page describes what the published version does, in
the reader's terms; every fact on it is read from the code, and every procedure has been
run. Each fact has one home.

**Prevents:** pages that describe a product that no longer exists, steps that fail on a clean
machine, and two pages that disagree.

**Rules:** `patterns/user-docs.md`.

## Technology Constraints

These are the selected project technologies. Changes follow Governance.

- **Runtime:** Python 3.14, so `except E1, E2:` (PEP 758) is valid and is the form Ruff
  writes; dependencies managed by `uv`, pinned with `==`, changed only through `uv add` and
  `uv remove`
- **Framework:** Django 6, under ASGI
- **API:** django-ninja with Pydantic schemas
- **Persistence:** PostgreSQL; Redis for cache, sessions and live run streams
- **Queue:** Django's tasks framework on `django-tasks-db`, with `django-crontask` for
  schedules
- **Agent:** Deep Agents on LangGraph; LLM providers configured as `Provider` rows
- **Code execution:** daiv-sandbox; `daiv/core/sandbox/schemas.dump.json` is the canonical
  wire schema, copied from daiv-sandbox's `internal/api/schemas.dump.json` after any wire
  change there (`test_schema_consistency.py` fails on drift), and a change to it ships with
  the matching daiv-sandbox release
- **Front end:** Django templates, Tailwind and Alpine.js, following `DESIGN.md`
- **Tests:** pytest with pytest-django, pytest-xdist and pytest-cov
- **Static checks:** Ruff, pyproject-fmt, Djade, import-linter; ty with `django-stubs`
- **Diagnostics:** Sentry and LangSmith
- **Docs:** MkDocs Material, built with `--strict`
- **CI:** GitHub Actions

## Development Workflow and Quality Gates

Feature work starts from a plan, and implementation starts only after a maintainer approves
it. The agent implements within the approved scope and reports a check it did not run as
unverified.

A change MUST NOT merge until its gates pass:

- **`make lint`:** Ruff and its formatter, pyproject-fmt, Djade on tracked templates, and
  import-linter. Every change
- **`make lint-typing`:** ty over `daiv/` in the full environment; warnings fail too. Every
  change
- **`make test`:** the unit suite with a coverage report, including the checks that hold the whole
  repository to a rule ([tests](patterns/tests.md), rule 6). Every change
- **`make test-layout`:** every page opened under Sentry's patches, then shown by Chrome at phone
  width with each menu it opens. Every change
- **`make check-translations`:** the catalogs of every shipped language, refreshed in a temporary
  copy of `daiv/`: no untranslated, fuzzy or conflicting entry, no broken placeholder and no
  extraction warning. Every change
- **Image boot:** `docker/production/boot-test` starts the production image on an empty database,
  opens a page, runs its worker and stops it. Changes to the image, the settings, a migration or
  the dependencies
- **Docs build:** `mkdocs build --strict`, run by CI on pull requests that touch the docs. A
  new page is in both the `mkdocs.yml` `nav` and the `llmstxt` sections, with a
  `description` in its front matter. Pages follow [user documentation](patterns/user-docs.md)
- **Evals:** per [agent evals](patterns/agent-evals.md). Agent-behaviour changes
- **Blog posts:** `tests/unit_tests/blog`, and the author's own review. Posts follow
  [blog posts](patterns/blog-posts.md). Changes that add or edit a post
- **Constitution check:** the plan and the review name the affected principles and the
  evidence of compliance. Every change

User-facing changes update the pages under `docs/` that describe them, and are recorded in
`CHANGELOG.md` in [Common Changelog](https://common-changelog.org/) form:

- **What:** notable changes for operators, users and integrators only: behaviour,
  configuration, the APIs and webhooks, the dashboard, defaults, deployment and security.
  Refactors, tests, CI, evals, internal docs and dependency bumps with no visible effect stay
  out. A line names what its reader notices and can act on; how the change behaves at its
  edges, and the status codes and messages it returns, belong on its page under `docs/` unless
  they are the change itself.
- **How:** one line under `Unreleased`, in Changed, Added, Removed or Fixed, in that order. It
  states one change in one sentence: it starts with a present-tense verb, states the change
  against the last release, adds only what a reader needs to use or keep it, such as a
  default, a setting or a command, and links its pull request; an outside contributor's change
  names them after the link. A change to something added since the last release amends that
  entry, and a fix to it adds none.
- **Breaking changes:** start with **Breaking:** and come first in their group. What
  operators must do to upgrade goes in `UPGRADING.md` under the release, which the release's
  notice links; the changelog line carries no upgrade steps.
- **Unreleased:** unlike the spec, the changelog keeps an `Unreleased` section, which the
  release renames to its version.

_Prevents_: release notes that list internal work, entries that describe states no release
had, a change lost among details its reader can't act on, and upgrade steps buried in prose an
operator skims.

## Governance

**Precedence:** this charter governs where its companions are silent or disagree, and with
them outranks `AGENTS.md` and the code. Each companion owns its subject but cannot contradict
a charter principle. Resolve a disagreement by correction, an approved exception or an
amendment; do not work around it.

**Approval:** any pull request may propose an amendment to the charter or a companion; a
maintainer approves it in review. A draft is not approval.

**Amendments:** one is required when a governing rule changes, not because an implementation
touches a governed area. A governing-rule change and its implementation ship together. The
pull request carries the impact report: changed or revoked clauses, reasons, compatibility
implications, enforcement changes and remaining gaps. Do not keep an amendment ledger here.

Versions cover the charter and its companions:

- **MAJOR:** a principle is removed or redefined, including a material change in what it
  requires.
- **MINOR:** a principle, section or companion is added, or guidance materially expands
  without redefining a requirement.
- **PATCH:** wording or clarification that preserves meaning.

If the classification is arguable, the pull request records the reasoning for the approver.
Finalize the version and amendment date when approval is recorded; keep the original
ratification date.

**Reasons:** there is no decision log. The reason for a rule sits beside the rule, in its
_Prevents_ line, and the commit that introduced it holds the rest.

**Exceptions:** a deviation from a MUST needs an approved record in the pull request naming
the clause, reason, owner, expiry and residual gap. A TODO is not an exception. A permanent
deviation needs an amendment; departing from a SHOULD needs a reason in review.

**Gates:** do not disable, narrow or skip a gate to get a change through. If a gate
misimplements a rule, fix the gate; amend the rule only when its requirement changes.

**Compliance:** record unresolved requirements and enforcement gaps below rather than
claiming protection that does not exist.

### Open Questions and Pending Enforcement

Code MUST NOT silently decide an open question; resolve it first, and amend the affected
documents when the answer changes their rules.

- **TODO(EVAL_GATE):** no pipeline runs the evals, which need LLM credentials and a GitLab
  instance. Principle V rests on the author and the reviewer.
- **TODO(LOG_LEVELS):** nothing fails an operator-actionable failure logged below ERROR.
  Until something does, review checks it.
- **TODO(CODE_ORGANIZATION):** nothing checks code-organization rule 1, and much of `daiv/`,
  predates it. Until something does, review checks new code, and an existing module moves to
  classes when a change reworks it.
- **TODO(PLATFORM_PARITY):** `RepoClient` makes both clients implement each abstract method,
  but nothing checks that a feature behaves the same on both platforms. Until something
  does, review checks it.
- **TODO(DOCS_ACCURACY):** `test_env_variables_doc.py` and `test_docs_reference.py` check
  that every site setting's environment variable, every Site Configuration group and every
  `.daiv.yml` key is on its reference page. Nothing checks a page's other claims against the
  code, the defaults and values it states, or runs its procedures. Principle VII rests on the
  author and the reviewer.
- **TODO(CHANGELOG):** nothing checks that a user-facing change adds its `CHANGELOG.md` line,
  or a line's form, or that a breaking change has its `UPGRADING.md` steps. The pull request
  template asks; review checks it.
- **TODO(DOCS_STYLE):** `test_docs_style.py` checks user-docs rules 4, 6, 7, 9, 10, 11 and 12
  in every page: time-relative wording, second-person voice, heading case and shape, fence
  languages, shell prompts, placeholders, link text, menu paths, admonition kinds, alt text and
  symbol meaning. Review alone checks rules 1, 2, 3, 5 and 8, where a warning sits relative to
  its step (rule 11) and the text that stands in for a diagram (rule 12).

- **TODO(POST_QUANTUM):** nothing checks that the production image's OpenSSL is 3.5 or later,
  or that no configuration pins a classical-only group list; security rule 7 rests on review.
  Three pieces stay classical until others move: git's HTTPS in the image, because Debian
  builds git against a GnuTLS without ML-KEM; every connection to GitHub, whose servers don't
  offer it; and the RS256 CI identity tokens GitLab and GitHub issue
  (`accounts/api/ci_identity.py`), until they offer ML-DSA.

- **TODO(BLOG_ACCURACY):** `test_shipped_posts.py` checks that every post loads and that its
  images and feed URLs resolve. Nothing checks a post's claims against their sources or its
  pinned links. Blog-posts rules 1 to 10 rest on the writer's claim check and the author.

- **TODO(TRANSLATION_MARKING):** the marking check in `make test` reads templates and scripts by
  heuristics, and skips the public pages and the blog. Nothing checks that a Python module marks
  the text a reader sees; review does.

**Version:** 1.0.0, proposed | **Ratified:** pending | **Last Amended:** pending
