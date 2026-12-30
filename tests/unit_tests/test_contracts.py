"""Repository-wide guard: promises the parts of DAIV make to each other, checked on the loaded code.

Each one was broken by a change that looked complete where it was made. Nothing is listed by hand but the exceptions,
each with its reason, so new code is held to the promise from its first commit.
"""

from __future__ import annotations

import ast
import enum
import importlib
import inspect
import logging
import re
import subprocess  # noqa: S404
import sys
import tomllib
import typing
from annotationlib import Format, get_annotations
from collections.abc import Mapping
from functools import cache
from unittest.mock import patch

from django.core.validators import MinValueValidator
from django.db import models
from django.forms import ModelForm

from langchain.agents import AgentState
from pydantic import BaseModel, BeforeValidator, TypeAdapter
from sessions.models import SessionOrigin

import daiv
from daiv.api import api
from tests.unit_tests.test_template_comments import DAIV_DIR, REPO_ROOT

#: Settings are read by Django, and a built-in skill's scripts run in the sandbox.
NOT_IMPORTED = ("manage.py", "daiv/settings/", "automation/agent/skills/")

IMPORT_EVERYTHING = """
import importlib, socket, sys, traceback
from django.core.cache.backends.locmem import LocMemCache
from django.db.backends.base.base import BaseDatabaseWrapper

def refuse(*args, **kwargs):
    raise AssertionError("reached the database, the cache or the network while being imported")

BaseDatabaseWrapper.ensure_connection = socket.socket.connect = refuse
for method in ("get", "set", "add", "delete", "touch", "incr"):
    setattr(LocMemCache, method, refuse)

import django
django.setup()
failed = False
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
    except Exception:
        failed = True
        print(name, traceback.format_exc(limit=-3))
sys.exit(failed)
"""

#: Maps of an enum that leave members out on purpose. A map that covers its enum needs no entry.
PARTIAL_MAPS = {
    "accounts.api.ci_identity._CLAIMS": "SWE has no CI",
    "accounts.utils._PLATFORM_USERNAME_KEYS": "SWE has no accounts",
    "automation.agent.hooks.texts.HookTexts._BLOCKED": "a hook that ends the turn blocks no call",
    "automation.agent.references._ISSUE_PROVIDER_BY_PLATFORM": "SWE has no issues",
    "automation.agent.workspace.sandbox_backend._FS_CODE_HINTS": "the other codes need no hint",
    "codebase.clients.gitlab.client._REVIEW_STATUS_STATES": "a neutral check is skipped, not given a state",
    "dashboard.sidebar._JOB_STATES": "a finished run shows no state",
    "notifications.views._CHANNEL_CONNECT": "email needs no connecting",
    "plugins.pages.PartGroup.TITLES": "the parts DAIV doesn't run are listed with the reason",
    "plugins.reasons._FAILURES": "any other code reads as an interrupted fetch",
    "plugins.upgrades.SkippedPartsUpgrade.KINDS": "the other reasons still hold",
    "sessions.delegation._LEG_STATES": "read only once the leg has started",
    "sessions.header._CI_STATUS_BY_KIND": "read only for CI events",
    "sessions.inbox.kinds.PRECEDENCE": "read only for events that wake a session",
    "sessions.inbox.kinds._TRIGGERS": "read only for events that start a run",
    "sessions.inbox.leg_follow_ups.LegFollowUps.not_run": "the failures that can happen before the run",
    "sessions.inbox.merge_request_jobs.MergeRequestJobs.not_run": "the failures that can happen before the run",
    "sessions.inbox.own_runs.MERGE_REQUEST_STOPS": "an open merge request stops nothing",
    "sessions.inbox.drain.OWN_RUNS": "the kinds that bring their own run",
    "sessions.inbox.render._CI_STATUS": "read only for CI events",
    "sessions.inbox.render._WORDS_KEY": "DAIV words the other events itself",
}

#: The origins each group leaves out. A new origin fails here until someone decides which groups it belongs to.
LEFT_OUT_OF_THE_GROUP = {
    "notifications.needs_you.STARTED_BY_YOU": {
        "CHAT",
        "DELEGATED_JOB",
        "DELEGATION_RESUME",
        "ISSUE_WEBHOOK",
        "MR_WEBHOOK",
        "PIPELINE_WEBHOOK",
        "SCHEDULE",
        "SUBMODULE_MERGE",
    },
    "sessions.inbox.kinds.INBOX_TRIGGERS": {"DELEGATED_JOB", "ISSUE_WEBHOOK", "SCHEDULE", "UI_JOB"},
    "sessions.inbox.kinds._JOB_TRIGGERS": {
        "CHAT",
        "DELEGATED_JOB",
        "DELEGATION_RESUME",
        "ISSUE_WEBHOOK",
        "MR_WEBHOOK",
        "PIPELINE_WEBHOOK",
        "SCHEDULE",
        "SUBMODULE_MERGE",
        "UI_JOB",
    },
    "sessions.inbox.ownership.PERSON_STARTED": {
        "DELEGATED_JOB",
        "DELEGATION_RESUME",
        "PIPELINE_WEBHOOK",
        "SUBMODULE_MERGE",
    },
}

#: Agent state that one hook writes, once per step. Tool calls run in parallel, so what a tool writes needs a reducer.
WRITTEN_BY_ONE_HOOK = {
    "GitState": {
        "merge_request",
        "published",
        "diff_stats",
        "protected_branch_fallback_source",
        "model_patch",
        "pre_run_dirty_files",
        "repo_publishes",
        "main_publish_error",
    },
    "GitPlatformState": {"github_token", "github_token_expires_at"},
    "StablePromptState": {"sent_prompt"},
    "PluginHooksState": {"session_hooks"},
    "SubagentHooksState": {"ended_by_hook"},
    "DAIVSkillsState": {"_skill_tools_disclosed"},
    "SandboxState": {"session_id", "sandbox_fingerprint", "sandbox_person", "sandbox_hook_plugins"},
}


def module_names() -> list[str]:
    paths = (path.relative_to(DAIV_DIR) for path in sorted(DAIV_DIR.rglob("*.py")))
    return [
        ".".join(path.with_suffix("").parts).removesuffix(".__init__")
        for path in paths
        if not path.as_posix().startswith(NOT_IMPORTED)
    ]


@cache
def modules() -> tuple:
    # Importing asgi or wsgi sets Django up again, which disables every logger for the tests that follow.
    with patch("django.setup"):
        return tuple(importlib.import_module(name) for name in module_names())


@cache
def classes() -> tuple[type, ...]:
    found = {
        value for module in modules() for value in vars(module).values() if inspect.isclass(value) and _is_ours(value)
    }
    return tuple(sorted(found, key=_name))


def _is_ours(value) -> bool:
    return (DAIV_DIR / value.__module__.split(".")[0]).exists()


def _name(value) -> str:
    return f"{value.__module__}.{value.__qualname__}"


def test_every_module_imports_without_the_database_the_cache_or_the_network():
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", IMPORT_EVERYTHING, *module_names()], cwd=DAIV_DIR, capture_output=True, text=True
    )

    assert result.returncode == 0, result.stdout or result.stderr


def test_importing_every_module_leaves_logging_as_it_was():
    logger = logging.getLogger("daiv.core")
    modules.cache_clear()

    modules()

    assert not logger.disabled


def test_an_overridden_method_does_not_leave_its_async_twin_behind():
    """Code that awaits ``aenqueue`` would skip what a subclass added to ``enqueue`` alone."""
    behind = [f"{_name(cls)}: {method} without {twin}" for cls in classes() for method, twin in _left_behind(cls)]

    assert not behind, "\n".join(behind)


def _left_behind(cls: type) -> typing.Iterator[tuple[str, str]]:
    ours = [base for base in cls.__mro__ if _is_ours(base)]
    for base in cls.__mro__:
        if _is_ours(base):
            continue
        for method in vars(base):
            twin = f"a{method}"
            overridden = any(method in vars(own) for own in ours) and not any(twin in vars(own) for own in ours)
            if not overridden or not inspect.iscoroutinefunction(vars(base).get(twin)):
                continue
            if not re.search(rf"\bself\.{method}\b", inspect.getsource(vars(base)[twin])):
                yield method, twin


def test_a_map_of_an_enum_covers_it():
    """A new member would raise ``KeyError``, or be passed over, wherever the map is read."""
    partial = {name: missing for name, missing in _partial_maps() if name not in PARTIAL_MAPS}

    assert not partial, f"Cover these members, or say in PARTIAL_MAPS why the map leaves them out: {partial}"


def test_no_reviewed_map_is_gone_or_complete():
    assert not PARTIAL_MAPS.keys() - {name for name, _ in _partial_maps()}


def _partial_maps() -> typing.Iterator[tuple[str, list[str]]]:
    seen = set()
    for holder in (*modules(), *classes()):
        prefix = holder.__name__ if inspect.ismodule(holder) else _name(holder)
        for name, value in vars(holder).items():
            if not isinstance(value, Mapping) or not value or name.startswith("__") or id(value) in seen:
                continue
            kinds = {type(key) for key in value}
            if len(kinds) == 1 and issubclass(kind := kinds.pop(), enum.Enum):
                if inspect.ismodule(holder) and not _assigned_in(holder, name):
                    continue
                seen.add(id(value))
                if missing := sorted(member.name for member in set(kind) - set(value)):
                    yield f"{prefix}.{name}", missing


def test_every_group_of_session_origins_was_decided_for_each_origin():
    groups = {
        f"{module.__name__}.{name}": {origin.name for origin in SessionOrigin if origin not in value}
        for module in modules()
        for name, value in vars(module).items()
        if isinstance(value, (set, frozenset, tuple, list))
        and value
        and all(isinstance(member, SessionOrigin) for member in value)
        and _assigned_in(module, name)
    }

    assert groups == LEFT_OUT_OF_THE_GROUP


def _assigned_in(module, name: str) -> bool:
    return re.search(rf"^{name}\b.*=", inspect.getsource(module), re.MULTILINE) is not None


def test_agent_state_says_how_parallel_writes_merge():
    unmerged = {
        f"{cls.__name__}.{key}"
        for cls in classes()
        if issubclass(cls, dict) and _is_agent_state(cls)
        for key in _unmerged(cls) - WRITTEN_BY_ONE_HOOK.get(cls.__name__, set())
    }

    assert not unmerged, f"Two tool calls writing one of these in the same step fail the run: {sorted(unmerged)}"


def _is_agent_state(cls: type) -> bool:
    return set(AgentState.__annotations__) <= set(get_annotations(cls, format=Format.FORWARDREF))


def _unmerged(cls: type) -> set[str]:
    declared = {key for base in cls.__orig_bases__ for key in getattr(base, "__annotations__", {})}
    hints = typing.get_type_hints(cls, include_extras=True)
    return {key for key in hints.keys() - declared if not _has_reducer(hints[key])}


def _has_reducer(hint) -> bool:
    return any(inspect.isfunction(part) for part in getattr(hint, "__metadata__", ())) or any(
        _has_reducer(part) for part in typing.get_args(hint) if typing.get_origin(hint) is not None
    )


def test_a_number_a_person_sets_says_how_low_it_goes():
    """A field with no floor of its own takes 0, and a timeout of 0 fails every request."""
    unbounded = {
        f"{form._meta.model.__name__}.{name}"
        for form in classes()
        if issubclass(form, ModelForm) and form._meta.model is not None
        for name in form.base_fields
        if name not in form.declared_fields
        for field in [form._meta.model._meta.get_field(name)]
        if isinstance(field, models.IntegerField) and not field.choices and field.default != 0
        if not any(isinstance(validator, MinValueValidator) for validator in field._validators)
    }

    assert not unbounded, f"Give each a MinValueValidator: {sorted(unbounded)}"


def test_a_repository_id_from_a_caller_is_cleaned_the_same_way():
    """``/group/project/`` names the repository on one endpoint and matches nothing on the next."""
    raw = [
        f"{_name(model)}.{name}"
        for model in {model for root in _answered_models() for model in _nested(root)}
        for name, field in model.model_fields.items()
        if name == "repo_id" and not re.search(r"\b_?(?:require|normalize)_repo_id\b", repr(field))
    ]

    assert not raw, f"Type each as codebase.base.RepoId: {sorted(raw)}"


def _answered_models() -> typing.Iterator[type[BaseModel]]:
    """The models a caller fills in: API payloads, what a ``TypeAdapter`` parses and the agent's tool arguments."""
    for _prefix, router in api._routers:
        for path_view in router.path_operations.values():
            for operation in path_view.operations:
                yield from operation.models
    yield from (
        value._type for module in modules() for value in vars(module).values() if isinstance(value, TypeAdapter)
    )
    yield from (cls for cls in classes() if issubclass(cls, BaseModel) and cls.__name__.endswith(("Input", "Target")))


def _nested(model: type[BaseModel]) -> set[type[BaseModel]]:
    found, pending = set(), [model]
    while pending:
        current = pending.pop()
        if inspect.isclass(current) and issubclass(current, BaseModel) and current not in found:
            found.add(current)
            pending += [field.annotation for field in current.model_fields.values()]
        else:
            pending += typing.get_args(current)
    return found


def test_a_model_answer_is_never_refused_for_its_form():
    """A value that breaks a ``pattern`` or a length costs the whole answer, unless a validator repairs it."""
    refusing = [
        f"{_name(model)}.{name}"
        for schema in _answer_schemas()
        for model in _nested(schema)
        for name, field in model.model_fields.items()
        if any(getattr(limit, attribute, None) for limit in field.metadata for attribute in ("pattern", "max_length"))
        if not any(isinstance(step, BeforeValidator) for step in field.metadata)
    ]

    assert not refusing, f"Repair these in a BeforeValidator: {sorted(refusing)}"


def _answer_schemas() -> set[type[BaseModel]]:
    """Every class passed as the schema of a structured model call."""
    found = set()
    for module in modules():
        for call in ast.walk(ast.parse(inspect.getsource(module))):
            if not isinstance(call, ast.Call):
                continue
            passed = [item.value for item in call.keywords if item.arg == "response_format"]
            if re.search(r"structured_(?:llm|model|output)\Z", ast.unparse(call.func)):
                passed += call.args[:1]
            found |= {getattr(module, name.id, None) for name in passed if isinstance(name, ast.Name)}
    return {schema for schema in found if inspect.isclass(schema)}


def test_the_answer_schemas_are_found():
    assert {"MemoryOperations", "RunClassification", "PullRequestMetadata"} <= {
        cls.__name__ for cls in _answer_schemas()
    }


def test_no_image_can_hold_a_secrets_file():
    """Each ``*.example`` stands for a file that a checkout fills with secrets and git ignores."""
    listing = ["git", "ls-files", "*.example"]
    tracked = subprocess.run(listing, cwd=REPO_ROOT, capture_output=True, text=True, check=True)  # noqa: S603
    secrets = [path.removesuffix(".example") for path in tracked.stdout.splitlines()]
    kept = [
        f"{ignore.relative_to(REPO_ROOT)}: {secret}"
        for ignore in (REPO_ROOT / "docker").rglob("*.dockerignore")
        for secret in secrets
        if not any(secret == line or secret.startswith(f"{line}/") for line in ignore.read_text().split())
    ]

    assert secrets
    assert not kept, f"Leave these out of the build context: {kept}"


def test_the_release_is_the_same_everywhere():
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]

    assert daiv.__version__ == project
    assert f"## [{project}]" in (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
