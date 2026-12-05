from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, cast

from django.core.cache import cache

from automation.agent.middlewares.git_platform.cli import (
    AllowCommands,
    CliInvocation,
    Flag,
    FlagTable,
    PlatformCli,
    check_subcommand,
    parse_flags,
    run_cli,
)
from codebase.base import GitPlatform
from codebase.clients.utils import clean_job_logs

if TYPE_CHECKING:
    from collections.abc import Callable

    from deepagents.backends.protocol import BackendProtocol
    from langchain.tools import ToolRuntime

    from automation.agent.context import RuntimeCtx
    from codebase.clients.github.client import GitHubClient


GITHUB_TOOL_NAME = "gh"

# Acquired with blocking=True, so without an expiry a dead holder blocks token fetches forever.
GITHUB_TOKEN_LOCK_TIMEOUT = 60

# An installation token lives an hour; this leaves room for the call that reads it last.
GITHUB_CLI_TOKEN_TTL = 50 * 60

GITHUB_CLI_TOKEN_PERMISSIONS = {
    "actions": "write",
    "checks": "read",
    "contents": "write",
    "discussions": "write",
    "issues": "write",
    "members": "read",
    "metadata": "read",
    "organization_projects": "write",
    "pull_requests": "write",
    "repository_projects": "write",
    "statuses": "read",
}

_ISSUE_NUMBER = re.compile(r"#?\d+")
_URL = re.compile(r"\s*https?:", re.IGNORECASE)
_OTHER_REPOSITORY_QUALIFIER = re.compile(r"(?:^|[\s(])-?(?:repo|org|user):", re.IGNORECASE)
_JQ_ENVIRONMENT = re.compile(r"\$ENV\b|(?<![\w.$])env\b")
_REJECTED_TOKEN = re.compile(r"\bHTTP 401\b")
_RUN_LOG_FLAGS = frozenset({"--log", "--log=true", "--log-failed", "--log-failed=true"})


def _issue_numbers(value: str) -> str | None:
    if all(_ISSUE_NUMBER.fullmatch(part.strip()) for part in value.split(",")):
        return None
    return f"error: '{value}' is not an issue number. Name issues by number: the repository is set automatically."


def _not_a_url(value: str) -> str | None:
    if _URL.match(value) or "://" in value:
        return f"error: '{value}' is a URL, which can name another repository. Pass the number or name instead."
    return None


def _search_query(value: str) -> str | None:
    if _OTHER_REPOSITORY_QUALIFIER.search(value):
        return (
            f"error: '{value}' names a repository, organization or user to search. "
            "The search is limited to the repository automatically; to search for the text itself, leave out the colon."
        )
    return _not_a_url(value)


def _jq_code(jq: str) -> str:
    """``jq`` with the literal text of its strings blanked out, keeping the code of their ``\\(...)`` interpolations.

    A comment is kept as code, so a quote in it opens no string.
    """
    code: list[str] = []
    interpolations: list[int] = []
    in_string = False
    i = 0
    while i < len(jq):
        char = jq[i]
        i += 1
        if in_string:
            if char == "\\" and jq[i : i + 1] == "(":
                i += 1
                in_string = False
                interpolations.append(0)
                code.append(" (")
            elif char == "\\":
                i += 1
                code.append("  ")
            else:
                in_string = char != '"'
                code.append(" ")
            continue
        if char == "#":
            end = jq.find("\n", i)
            end = len(jq) if end == -1 else end
            code.append(jq[i - 1 : end])
            i = end
            continue
        if char == '"':
            in_string = True
        elif interpolations and char == "(":
            interpolations[-1] += 1
        elif interpolations and char == ")":
            if interpolations[-1] == 0:
                interpolations.pop()
                in_string = True
            else:
                interpolations[-1] -= 1
        code.append(" " if char == '"' else char)
    return "".join(code)


def _jq_filter(value: str) -> str | None:
    if _JQ_ENVIRONMENT.search(_jq_code(value)):
        return "error: A jq filter cannot read the environment ('env', '$ENV')."
    return None


_VALUE_CHECKS: dict[str, Callable[[str], str | None]] = {
    "issue": _issue_numbers,
    "query": _search_query,
    "jq": _jq_filter,
}


@dataclass(frozen=True)
class _GhCommand:
    flags: FlagTable
    positional_check: Callable[[str], str | None] | None
    max_positionals: int | None


def _gh(spec: str = "", *, args: str | None = None, max_args: int | None = None) -> _GhCommand:
    """One ``gh`` command's allowlist. ``spec`` lists its flags: ``--body/-b`` is a switch with a short spelling,
    ``--body/-b=`` takes a value, and ``--parent=issue`` takes a value that ``_VALUE_CHECKS["issue"]`` checks.
    ``args`` names the check on its positionals: ``issue``, ``query``, or ``any`` for no check but :func:`_not_a_url`;
    without it the command takes none.
    """
    table: dict[str, Flag] = {}
    for token in [*spec.split(), "--help/-h"]:
        spellings, takes_value, check = token.partition("=")
        flag = Flag(name=spellings.split("/")[0], takes_value=bool(takes_value), check=_VALUE_CHECKS.get(check))
        table.update(dict.fromkeys(spellings.split("/"), flag))
    positional_check = None if args is None else _VALUE_CHECKS.get(args, _not_a_url)
    return _GhCommand(flags=table, positional_check=positional_check, max_positionals=max_args)


_JSON = "--json= --jq/-q=jq --template/-t="
_COMMENT = "--body/-b= --edit-last --delete-last --yes --create-if-none"
_SEARCH = (
    "--limit/-L= --order= --sort= --app= --archived --assignee= --author= --closed= --commenter= --comments= "
    "--created= --match= --interactions= --involves= --visibility= --label= --language= --locked --mentions= "
    "--milestone= --no-assignee --no-label --no-milestone --no-project --project= --reactions= --state= "
    f"--team-mentions= --updated= {_JSON}"
)

# No flag here reads or writes a file on the worker, opens a browser or editor, or names another repository.
GITHUB_CLI_COMMANDS: dict[str, dict[str, _GhCommand]] = {
    "issue": {
        "status": _gh(_JSON),
        "list": _gh(
            "--assignee/-a= --label/-l= --state/-s= --limit/-L= --author/-A= --app= --mention= --milestone/-m= "
            f"--search/-S=query --type= {_JSON}"
        ),
        "view": _gh(f"--comments/-c {_JSON}", args="issue"),
        "create": _gh(
            "--title/-t= --body/-b= --assignee/-a= --label/-l= --project/-p= --milestone/-m= --type= "
            "--parent=issue --blocked-by=issue --blocking=issue"
        ),
        "edit": _gh(
            "--title/-t= --body/-b= --add-assignee= --remove-assignee= --add-label= --remove-label= --add-project= "
            "--remove-project= --milestone/-m= --remove-milestone --type= --remove-type --parent=issue "
            "--remove-parent --add-sub-issue=issue --remove-sub-issue=issue --add-blocked-by=issue "
            "--remove-blocked-by=issue --add-blocking=issue --remove-blocking=issue",
            args="issue",
        ),
        "comment": _gh(_COMMENT, args="issue"),
        "close": _gh("--comment/-c= --reason/-r= --duplicate-of=issue", args="issue"),
        "reopen": _gh("--comment/-c=", args="issue"),
        "lock": _gh("--reason/-r=", args="issue"),
        "unlock": _gh(args="issue"),
        "develop": _gh("--base/-b= --list/-l --name/-n=", args="issue"),
    },
    "pr": {
        "status": _gh(f"--conflict-status/-c {_JSON}"),
        "list": _gh(
            "--limit/-L= --state/-s= --base/-B= --head/-H= --label/-l= --author/-A= --app= --assignee/-a= "
            f"--search/-S=query --draft/-d {_JSON}"
        ),
        "view": _gh(f"--comments/-c {_JSON}", args="any"),
        "create": _gh(
            "--draft/-d --title/-t= --body/-b= --base/-B= --head/-H= --reviewer/-r= --assignee/-a= --label/-l= "
            "--project/-p= --milestone/-m= --no-maintainer-edit"
        ),
        "edit": _gh(
            "--title/-t= --body/-b= --base/-B= --add-reviewer= --remove-reviewer= --add-assignee= "
            "--remove-assignee= --add-label= --remove-label= --add-project= --remove-project= --milestone/-m= "
            "--remove-milestone",
            args="any",
        ),
        "comment": _gh(_COMMENT, args="any"),
        "review": _gh("--approve/-a --request-changes/-r --comment/-c --body/-b=", args="any"),
        "checks": _gh(f"--watch --fail-fast --interval/-i= --required {_JSON}", args="any"),
        "diff": _gh("--color= --patch --name-only --exclude/-e=", args="any"),
        "close": _gh("--comment/-c=", args="any"),
        "reopen": _gh("--comment/-c=", args="any"),
        "lock": _gh("--reason/-r=", args="issue"),
        "unlock": _gh(args="issue"),
    },
    # CI investigation workflow
    "workflow": {
        "list": _gh(f"--limit/-L= --all/-a {_JSON}"),
        "view": _gh("--yaml/-y --ref/-r=", args="any"),
        "run": _gh("--ref/-r= --raw-field/-f=", args="any"),
    },
    "run": {
        "list": _gh(
            "--limit/-L= --workflow/-w= --branch/-b= --user/-u= --event/-e= --created= --commit/-c= --all/-a "
            f"--status/-s= {_JSON}"
        ),
        "view": _gh(f"--verbose/-v --exit-status --job/-j= --log --log-failed {_JSON}", args="any"),
        "watch": _gh("--exit-status --compact --interval/-i=", args="any"),
        "rerun": _gh("--failed --job/-j= --debug/-d", args="any"),
    },
    # Supporting project data
    "release": {
        "list": _gh(f"--limit/-L= --exclude-drafts --exclude-pre-releases --order/-O= {_JSON}"),
        "view": _gh(_JSON, args="any"),
        # More than the tag would be files to upload.
        "create": _gh(
            "--draft/-d --prerelease/-p --target= --title/-t= --notes/-n= --discussion-category= --generate-notes "
            "--notes-start-tag= --latest --verify-tag --notes-from-tag --fail-on-no-commits",
            args="any",
            max_args=1,
        ),
        "edit": _gh(
            "--draft --prerelease --latest --notes/-n= --title/-t= --discussion-category= --target= --tag= "
            "--verify-tag",
            args="any",
        ),
    },
    "ruleset": {
        "list": _gh("--limit/-L= --parents/-p"),
        "view": _gh("--parents/-p", args="any"),
        "check": _gh("--default", args="any"),
    },
    "label": {
        "list": _gh(f"--limit/-L= --search/-S= --order= --sort= {_JSON}"),
        "create": _gh("--description/-d= --color/-c= --force/-f", args="any"),
        "edit": _gh("--description/-d= --color/-c= --name/-n=", args="any"),
    },
    "cache": {
        "list": _gh(f"--limit/-L= --order/-O= --sort/-S= --key/-k= --ref/-r= {_JSON}"),
        "delete": _gh("--all/-a --ref/-r= --succeed-on-no-caches", args="any"),
    },
    "search": {
        "code": _gh(f"--limit/-L= --extension= --filename= --match= --language= --size= {_JSON}", args="query"),
        "commits": _gh(
            "--limit/-L= --order= --sort= --author= --author-date= --author-email= --author-name= --committer= "
            "--committer-date= --committer-email= --committer-name= --hash= --merge --parent= --tree= "
            f"--visibility= {_JSON}",
            args="query",
        ),
        "issues": _gh(f"--search-type= --include-prs {_SEARCH}", args="query"),
        "prs": _gh(
            "--base/-B= --draft --head/-H= --merged-at= --merged --review= --review-requested= --reviewed-by= "
            f"--checks= {_SEARCH}",
            args="query",
        ),
    },
}

GITHUB_CLI_ALLOW_COMMANDS: AllowCommands = {resource: set(actions) for resource, actions in GITHUB_CLI_COMMANDS.items()}


def _check_github_arguments(resource: str, action: str, args: list[str]) -> list[str] | str:
    gh = GITHUB_CLI_COMMANDS[resource][action]
    command = f"{resource} {action}"
    parsed = parse_flags(args, gh.flags, command)
    if isinstance(parsed, str):
        return parsed
    positionals = parsed.positionals
    if positionals and gh.positional_check is None:
        return f"error: '{command}' takes no positional arguments, got '{positionals[0]}'."
    if gh.max_positionals is not None and len(positionals) > gh.max_positionals:
        return f"error: '{command}' takes at most {gh.max_positionals} positional argument, got {positionals}."
    for value in positionals:
        if gh.positional_check and (error := gh.positional_check(value)):
            return error
    separator = ["--"] if any(value.startswith("-") for value in positionals) else []
    return [*parsed.canonical_flags(), *separator, *positionals]


GITHUB_CLI = PlatformCli(
    display_name="GitHub",
    tool_name=GITHUB_TOOL_NAME,
    executable="gh",
    usage="<object> <action> [arguments...]",
    example="issue view 123",
    allow_commands=GITHUB_CLI_ALLOW_COMMANDS,
    check_arguments=_check_github_arguments,
)


def _github_cli_token_key(runtime: ToolRuntime[RuntimeCtx]) -> str:
    return f"github_cli_token:{runtime.context.repository.pk}"


def _github_cli_token(runtime: ToolRuntime[RuntimeCtx]) -> str:
    """An installation token for the run's repository alone, shared by every run on it through the cache, and kept
    out of graph state so no checkpoint or trace holds it."""
    repository = runtime.context.repository
    cache_key = _github_cli_token_key(runtime)
    if token := cache.get(cache_key):
        return token
    with cache.lock(f"{cache_key}:lock", timeout=GITHUB_TOKEN_LOCK_TIMEOUT, blocking=True):
        if token := cache.get(cache_key):
            return token
        client = cast("GitHubClient", runtime.context.repo.client)
        token = client.mint_repository_token(repository, GITHUB_CLI_TOKEN_PERMISSIONS)
        cache.set(cache_key, token, timeout=GITHUB_CLI_TOKEN_TTL)
        return token


async def run_github_subcommand(
    subcommand: str, runtime: ToolRuntime[RuntimeCtx], to_file: bool, *, backend: BackendProtocol
) -> str:
    """Run a `gh` CLI subcommand on behalf of the ``gh`` tool, scoped to the run's repository."""
    args = check_subcommand(GITHUB_CLI, subcommand)
    if isinstance(args, str):
        return args

    token = await asyncio.to_thread(_github_cli_token, runtime)
    resource, action, rest = args[0], args[1], args[2:]
    is_run_log = resource == "run" and action == "view" and not _RUN_LOG_FLAGS.isdisjoint(rest)
    invocation = CliInvocation(
        args=[resource, action, "--repo", runtime.context.repository.slug, *rest],
        env={"GIT_TERMINAL_PROMPT": "0", "NO_COLOR": "1", "GH_TOKEN": token, "GH_PAGER": "cat"},
        postprocess=partial(clean_job_logs, git_platform=GitPlatform.GITHUB) if is_run_log else None,
    )
    result = await run_cli(GITHUB_CLI, invocation, runtime, to_file=to_file, backend=backend)
    if result.startswith("error: GitHub command failed") and _REJECTED_TOKEN.search(result):
        await cache.adelete(_github_cli_token_key(runtime))
        result += "\n(GitHub rejected the tool's token, which is now renewed: run the command again.)"
    return result
