# Makefile

.PHONY: help setup test test-ci lint lint-check lint-format lint-fix lint-imports lint-design lint-typing check-translations test-layout evals eval-prompts tailwind-build tailwind-watch up db-reset

help:
	@echo "Available commands:"
	@echo "  make setup          - Set up local development environment"
	@echo "  make up             - Start this checkout's stack (in a worktree: its own slot)"
	@echo "  make db-reset       - Copy the main database into this worktree's slot again, then start it"
	@echo "  make test           - Run tests with coverage report"
	@echo "  make lint           - Run lint, format and import-layering checks"
	@echo "  make lint-check     - Run lint check only (ruff)"
	@echo "  make lint-format    - Check code formatting"
	@echo "  make lint-imports   - Check app import layering (import-linter)"
	@echo "  make lint-design    - Validate DESIGN.md against the design.md spec (needs Node)"
	@echo "  make lint-fix       - Fix linting and formatting issues"
	@echo "  make lint-typing    - Run type checking with ty"
	@echo "  make check-translations - Refresh the catalogs in a temporary copy; fail on any stale, conflicting or broken entry"
	@echo "  make test-layout    - Check that every page and menu fits a phone (needs Chrome)"
	@echo "  make lock           - Update uv lock"
	@echo "  make integration-tests          - Run integration tests"
	@echo "  make eval-prompts SUITES=... OUT=...  - Run eval suites DAIV_EVAL_REPEATS times, appending metrics to OUT"
	@echo "  make eval-prompts CASES=... OUT=...   - The same for single test ids, to confirm a flip compare_runs reports"

setup:
	@if [ ! -f docker/local/app/config.secrets.env ]; then \
		cp docker/local/app/config.secrets.env.example docker/local/app/config.secrets.env && \
		echo "Created docker/local/app/config.secrets.env from template."; \
	else \
		echo "docker/local/app/config.secrets.env already exists, skipping."; \
	fi
	@if [ ! -f docker/local/gitlab-runner/config.toml ]; then \
		cp docker/local/gitlab-runner/config.toml.example docker/local/gitlab-runner/config.toml && \
		echo "Created docker/local/gitlab-runner/config.toml from template."; \
	else \
		echo "docker/local/gitlab-runner/config.toml already exists, skipping."; \
	fi
	@echo ""
	@echo "Next steps:"
	@echo "  1. Edit docker/local/app/config.secrets.env and add your API keys"
	@echo "     (at minimum: one LLM provider key + CODEBASE_GITLAB_AUTH_TOKEN if using GitLab)"
	@echo "  2. Start core services:  docker compose up --build"
	@echo "  3. Optional services:"
	@echo "       docker compose --profile gitlab up    # local GitLab instance"
	@echo "       docker compose --profile sandbox up   # sandbox code executor"
	@echo "       docker compose --profile github up    # smee webhook forwarder for GitHub"
	@echo "       docker compose --profile full up      # gitlab + runner + sandbox (not smee)"

# Each worker can reach about 1 GB; one per core exhausts a laptop when several suites run at once.
TEST_MAX_WORKERS ?= 4

# Without bytecode, which some shells turn off, each worker compiles every module and rewrites every test again.
test:
	PYTHONDONTWRITEBYTECODE= LANGCHAIN_TRACING_V2=false uv run pytest -s tests/unit_tests -n auto --maxprocesses $(TEST_MAX_WORKERS) --dist worksteal

lint: lint-check lint-format lint-imports

lint-check:
	uv run --only-group=dev ruff check . --no-cache

lint-format:
	uv run --only-group=dev ruff format . --check
	uv run --only-group=dev pyproject-fmt pyproject.toml --check
	git ls-files -z -- '*templates/*.html' | xargs -0r uv run --only-group=dev djade --target-version 6.0 --check

lint-imports:
	PYTHONPATH=daiv uv run --only-group=dev lint-imports

DESIGNMD := @google/design.md@0.4.0

# The CLI exits 0 on warnings (contrast, orphaned tokens); the gate fails on those too.
lint-design:
	npx --yes $(DESIGNMD) lint DESIGN.md | tee /dev/stderr | node -e 'const { summary: s } = JSON.parse(require("fs").readFileSync(0, "utf8")); process.exit(s.errors + s.warnings ? 1 : 0)'

lint-fix:
	uv run --only-group=dev ruff check . --fix
	uv run --only-group=dev ruff format .
	uv run --only-group=dev pyproject-fmt pyproject.toml
	git ls-files -z -- '*templates/*.html' | xargs -0r uv run --only-group=dev djade --target-version 6.0
	$(MAKE) --no-print-directory lint-imports

lint-typing:
	uv run ty check daiv

I18N_ENV := export PYTHONPATH="$${PYTHONPATH:-.}" DJANGO_SETTINGS_MODULE="$${DJANGO_SETTINGS_MODULE:-daiv.settings.test}" \
	DJANGO_SECRET_KEY="$${DJANGO_SECRET_KEY:-x}" CODEBASE_GITLAB_WEBHOOK_SECRET="$${CODEBASE_GITLAB_WEBHOOK_SECRET:-x}" \
	CODEBASE_GITHUB_INSTALLATION_ID="$${CODEBASE_GITHUB_INSTALLATION_ID:-1}" NINJA_SKIP_REGISTRY=true

# From daiv/, so no string in tests/ or evals/ reaches a catalog. scripts/check_translations.py repeats these flags.
makemessages:
	cd daiv && $(I18N_ENV) && \
	uv run django-admin makemessages --ignore=*/node_modules/* --no-location --no-wrap --all && \
	uv run django-admin makemessages -d djangojs --ignore=*/node_modules/* --ignore=*/vendor/* --ignore=*.min.js \
	--no-location --no-wrap --all

compilemessages:
	uv run django-admin compilemessages --ignore='.*'

check-translations:
	cd daiv && $(I18N_ENV) && uv run python ../scripts/check_translations.py

# --envfile (pytest-env), never a shell `.`: it loads before django.setup() builds codebase.conf, and a
# shell would execute the unquoted multiline PEM. LANGSMITH_TEST_TRACKING=false: log_inputs raises otherwise.
# CODEBASE_GITLAB_URL is read from the secrets file rather than config.env: this runs on the host,
# where config.env's compose-internal `gitlab` hostname does not resolve. Exporting it here at all
# would mask the secrets file, since env_files_skip_if_set treats an exported key as already set.
integration-tests:
	GITLAB_URL="$${CODEBASE_GITLAB_URL:-$$(sed -n 's/^CODEBASE_GITLAB_URL=//p' docker/local/app/config.secrets.env 2>/dev/null | tail -1)}"; \
	CODEBASE_GITLAB_URL="$${GITLAB_URL:-http://127.0.0.1:8929}" \
	LANGSMITH_TEST_TRACKING="$${LANGSMITH_TEST_TRACKING:-false}" \
	uv run pytest --envfile +docker/local/app/config.secrets.env --reuse-db tests/integration_tests --no-cov --log-level=INFO -m "diff_to_metadata or memory"

EVAL_MODEL ?= openrouter:z-ai/glm-5.2
EVAL_SUITE_MODEL_VARS := ASK_USER SKILLS TODOS WEB_SEARCH SUBAGENTS CODE_REVIEW INBOX DELEGATION BROWSER VERIFICATION SESSION_URL FOLLOW_UP
empty :=
space := $(empty) $(empty)

# pytest exit 1 (some tests failed) is a result, so the loop goes on; anything above 1 is a broken run.
eval-prompts:
	@test -n "$(SUITES)$(CASES)" || { echo 'SUITES or CASES is required, e.g. make eval-prompts SUITES="skills todos" OUT=eval-runs/before.jsonl'; exit 2; }
	@test -n "$(OUT)" || { echo 'OUT is required: the JSONL file every pass appends to'; exit 2; }
	@mkdir -p "$(dir $(abspath $(OUT)))"
	@GITLAB_URL="$${CODEBASE_GITLAB_URL:-$$(sed -n 's/^CODEBASE_GITLAB_URL=//p' docker/local/app/config.secrets.env 2>/dev/null | tail -1)}"; \
	SANDBOX_URL="$${DAIV_SANDBOX_URL:-$$(sed -n 's/^DAIV_SANDBOX_URL=//p' docker/local/app/config.secrets.env 2>/dev/null | tail -1)}"; \
	for run in $$(seq 1 $${DAIV_EVAL_REPEATS:-3}); do \
		echo "eval-prompts: pass $$run of $${DAIV_EVAL_REPEATS:-3}"; \
		CODEBASE_GITLAB_URL="$${GITLAB_URL:-http://127.0.0.1:8929}" \
		DAIV_SANDBOX_URL="$${SANDBOX_URL:-http://127.0.0.1:8888}" \
		LANGSMITH_TEST_TRACKING="$${LANGSMITH_TEST_TRACKING:-false}" \
		DAIV_EVAL_METRICS_OUT="$(abspath $(OUT))" DAIV_EVAL_RUN=$$run \
		$(foreach var,$(EVAL_SUITE_MODEL_VARS),DAIV_EVAL_$(var)_MODELS="$(EVAL_MODEL)") \
		uv run pytest --envfile +docker/local/app/config.secrets.env --reuse-db --no-cov --log-level=INFO \
			$(if $(CASES),$(foreach case,$(CASES),'$(case)'),tests/integration_tests -m "$(subst $(space), or ,$(strip $(SUITES)))"); \
		status=$$?; [ $$status -le 1 ] || exit $$status; \
	done

swebench:
	uv run python -m evals.swebench --dataset-path "princeton-nlp/SWE-bench_Verified" --dataset-split "test" --output-path swebench-predictions.json --num-samples 10

swebench-evaluate: swebench-clean
	mkdir -p /tmp/swebench
	git clone https://github.com/SWE-bench/SWE-bench /tmp/swebench
	cd /tmp/swebench; uv venv --python 3.11; uv pip install -e .; uv run -m swebench.harness.run_evaluation \
		--dataset_name princeton-nlp/SWE-bench_Verified \
		--split dev \
		--max_workers 4 \
		--predictions_path /tmp/predictions.json \
		--run_id 1

swebench-clean:
	rm -rf /tmp/swebench

swerebench:
	uv run python -m evals.swebench --dataset-path "nebius/SWE-rebench-leaderboard" --dataset-split "2026_03" --output-path swerebench-predictions.json --num-samples 10

swerebench-evaluate: swerebench-clean
	mkdir -p /tmp/swerebench
	git clone https://github.com/SWE-rebench/SWE-bench-fork /tmp/swerebench
	cd /tmp/swerebench; uv venv --python 3.11; uv pip install -e .; uv run -m swebench.harness.run_evaluation \
		--dataset_name nebius/SWE-rebench-leaderboard \
		--split 2026_03 \
		--max_workers 4 \
		--predictions_path /tmp/predictions.json \
		--namespace "swerebench" \
		--run_id 1

swerebench-clean:
	rm -rf /tmp/swerebench

docs-serve:
	uv run --only-group=docs mkdocs serve -o -a localhost:4000 -w docs/

up:
	docker/local/stack up

db-reset:
	docker/local/stack db-reset

tailwind-build:
	docker compose exec app tailwindcss -i daiv/static_src/css/input.css -o daiv/static/css/styles.css --minify

tailwind-watch:
	docker compose exec app tailwindcss -i daiv/static_src/css/input.css -o daiv/static/css/styles.css --watch

TAILWIND := .venv/bin/tailwindcss

$(TAILWIND): docker/install-tailwind
	sh docker/install-tailwind $@

test-layout: $(TAILWIND)
	$(TAILWIND) -i daiv/static_src/css/input.css -o daiv/static/css/styles.css --minify
	DAIV_LAYOUT_TESTS=1 SENTRY_DSN=https://tests@sentry.invalid/1 \
		uv run pytest --no-cov tests/unit_tests/test_pages.py tests/unit_tests/test_page_layout.py

langsmith-fetch:
	uv run langsmith-fetch traces --project-uuid 00d1a04e-0087-4813-9a18-5995cd5bee5c --limit 7 --include-metadata ./daiv-traces
