"""Repository-wide guard: what the production image runs exists, and its settings pass Django's deployment checks."""

from __future__ import annotations

import os
import re
import shutil
import subprocess  # noqa: S404
import sys
from pathlib import Path

from django.core.management import get_commands

import pytest

from tests.unit_tests.test_template_comments import DAIV_DIR, REPO_ROOT

PRODUCTION = {
    "DJANGO_SETTINGS_MODULE": "daiv.settings.production",
    "DJANGO_SECRET_KEY": "a long value that is used by nothing but this check, 0123456789",
    "DB_NAME": "daiv",
    "DB_USER": "daiv",
    "DB_PASSWORD": "unused",
    "DB_HOST": "database.invalid",
    "DJANGO_REDIS_URL": "redis://redis.invalid:6379/0",
    "CODEBASE_GITLAB_URL": "https://gitlab.invalid",
    "CODEBASE_GITLAB_AUTH_TOKEN": "unused",
    "CODEBASE_GITLAB_WEBHOOK_SECRET": "unused",
    "DAIV_ENCRYPTION_KEY": "unused",
    "NINJA_SKIP_REGISTRY": "1",
}

ACCEPTED_WARNINGS = {
    "security.W005": "DAIV does not know what else its domain serves",
    "security.W008": "the reverse proxy in front redirects to https",
    "security.W021": "preloading is for the owner of the domain to ask for",
    "oauth2_provider.W007": "revoking the family logs out a client whose two requests refresh at once",
    "oauth2_provider.W008": "MCP clients on a person's computer are called back on http://127.0.0.1",
}

BASH_ONLY = re.compile(r"pipefail|\[\[|^\s*function\s|^\s*source\s|<<<|<\(|&>|\$\{\w+(?:\^|,|//)", re.MULTILINE)


def shell_scripts() -> list[Path]:
    listing = ["git", "grep", "-lE", "^#!.*(sh|bash)$", "--", ".github", "docker", "scripts"]
    found = subprocess.run(listing, cwd=REPO_ROOT, capture_output=True, text=True, check=True)  # noqa: S603
    return [REPO_ROOT / name for name in found.stdout.splitlines()]


def test_production_settings_pass_the_deployment_checks():
    command = [sys.executable, "manage.py", "check", "--deploy", "--fail-level", "WARNING"]
    environment = PRODUCTION | {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}
    result = subprocess.run(command, cwd=DAIV_DIR, env=environment, capture_output=True, text=True)  # noqa: S603
    raised = set(re.findall(r"\((\w+\.[A-Z]\d+)\)", result.stderr))

    assert "System check identified" in result.stderr + result.stdout, result.stderr
    assert not raised - ACCEPTED_WARNINGS.keys(), result.stderr
    assert not ACCEPTED_WARNINGS.keys() - raised, "Django no longer warns about some of ACCEPTED_WARNINGS"


@pytest.mark.parametrize("script", sorted((REPO_ROOT / "docker" / "production" / "app").glob("start-*")), ids=str)
def test_a_start_script_runs_only_what_is_installed(script):
    lines = re.findall(r"^(?:exec )?([\w-]+)(?: ([\w-]+))?", script.read_text(encoding="utf-8"), re.MULTILINE)
    programs = [(program, argument) for program, argument in lines if program != "set"]
    missing = [
        f"{program} {argument}"
        for program, argument in programs
        if not (Path(sys.executable).parent / program).exists()
        or (program == "django-admin" and argument not in get_commands())
    ]

    assert programs
    assert not missing, f"Declare these in pyproject.toml, or fix their names: {missing}"


def test_a_plain_sh_script_uses_no_bash():
    """``sh`` is dash in the images, which stops at ``set -o pipefail``."""
    scripts = [script for script in shell_scripts() if not _runs_bash(script)]
    offending = {
        str(script.relative_to(REPO_ROOT)): found
        for script in scripts
        if (found := BASH_ONLY.findall(script.read_text(encoding="utf-8")))
    }

    assert scripts
    assert not offending, f"Use what POSIX sh has, or a bash shebang: {offending}"


def _runs_bash(script: Path) -> bool:
    return "bash" in script.read_text(encoding="utf-8").splitlines()[0]


@pytest.mark.skipif(shutil.which("dash") is None, reason="needs dash")
def test_every_plain_sh_script_parses():
    broken = [
        str(script)
        for script in shell_scripts()
        if not _runs_bash(script) and subprocess.run(["dash", "-n", script], capture_output=True).returncode  # noqa: S603, S607
    ]

    assert not broken
