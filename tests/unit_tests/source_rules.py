"""Rules over DAIV's Python source for mistakes that have reached ``main`` and that no linter or type checker sees.

Each rule carries the code it flags and the code it allows, so ``test_source_rules.py`` proves the rule before it
judges the repository. Add one when a bug's shape is general; a bug only its own feature can have gets a test there.
Prefer a type, then a ruff rule (``lint.flake8-tidy-imports.banned-api`` in ``pyproject.toml``), then a rule here.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

type Function = ast.FunctionDef | ast.AsyncFunctionDef

INVALIDATING_METHODS = {"save", "asave", "delete", "adelete"}
SECRET_NAME = re.compile(r"token|password|passwd|secret|api_?key|credential", re.IGNORECASE)
HANDLERS = {"dispatch", "get", "post", "put", "patch", "delete", "head", "options"}
PERSON_ROLES = {"human", "user"}
SYNTHETIC_CHECKS = {"is_person_message", "is_synthetic", "synthetic_kind"}
ESCAPED_VARIABLE = re.compile(r"(?<!\{)\{\{\s*[A-Za-z_][\w.]*\s*\}\}(?!\})")
PROMPT_NAME = re.compile(r"PROMPT|DESCRIPTION|GUIDANCE")
HTMX_HEADERS = {"HX-Request", "HTTP_HX_REQUEST"}
INSIDE_AN_ELEMENT = re.compile(r">\{\{\s*[A-Za-z_][\w.]*\s*\}\}</")
TRANSLATORS = {"_"} | {f"{prefix}gettext{suffix}" for prefix in ("", "n", "p", "np") for suffix in ("", "_lazy")}


@dataclass(frozen=True, eq=False)
class SourceRule:
    """``find`` yields the offending nodes of one module; ``remedy`` tells the author what to write instead."""

    name: str
    remedy: str
    find: Callable[[ast.Module], Iterator[ast.AST]]
    flags: tuple[str, ...]
    allows: tuple[str, ...]
    #: ``path::function`` of each use a reviewer accepted, with the reason beside it.
    reviewed: dict[str, str] = field(default_factory=dict)


def called_name(node: ast.AST) -> str:
    """The last part of what a call calls: ``lock`` for ``cache.lock(...)``."""
    match node:
        case ast.Call(func=ast.Attribute(attr=name)) | ast.Call(func=ast.Name(id=name)):
            return name
    return ""


def keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((item.value for item in call.keywords if item.arg == name), None)


def functions(tree: ast.AST) -> Iterator[Function]:
    yield from (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef))


def own_nodes(function: Function) -> Iterator[ast.AST]:
    """The nodes of ``function`` that run when it does: nested functions and lambdas run later, or elsewhere."""
    pending: list[ast.AST] = list(function.body)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            pending.extend(ast.iter_child_nodes(node))


def locks_without_expiry(tree: ast.Module) -> Iterator[ast.AST]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "lock":
            timeout = keyword(node, "timeout")
            if timeout is None or (isinstance(timeout, ast.Constant) and timeout.value is None):
                yield node


def line_anchored_patterns(tree: ast.Module) -> Iterator[ast.AST]:
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and called_name(node) == "compile" and node.args):
            continue
        pattern = node.args[0]
        if not (isinstance(pattern, ast.Constant) and isinstance(pattern.value, str)):
            continue
        multiline = any(isinstance(part, ast.Attribute) and part.attr in {"M", "MULTILINE"} for part in ast.walk(node))
        validates = pattern.value.startswith("^") and re.search(r"(?<!\\)(?:\\\\)*\$\Z", pattern.value)
        if validates and not multiline:
            yield node


def unanchored_field_patterns(tree: ast.Module) -> Iterator[ast.AST]:
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and called_name(node) in {"Field", "StringConstraints"}):
            continue
        pattern = keyword(node, "pattern")
        text = pattern.value if isinstance(pattern, ast.Constant) else None
        if isinstance(text, str) and text != r"\S" and not (text.startswith("^") and text.endswith("$")):
            yield node


def assigned_agent_state(tree: ast.Module) -> Iterator[ast.AST]:
    def is_state(node: ast.AST) -> bool:
        return isinstance(node, ast.Attribute) and node.attr == "state"

    for node in ast.walk(tree):
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(isinstance(target, ast.Subscript) and is_state(target.value) for target in targets) or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"update", "setdefault", "pop"}
            and is_state(node.func.value)
        ):
            yield node


def unmarked_person_checks(tree: ast.Module) -> Iterator[ast.AST]:
    def names_a_person(node: ast.AST) -> bool:
        if isinstance(node, ast.Call) and called_name(node) == "isinstance" and len(node.args) == 2:
            return any(isinstance(part, ast.Name) and part.id == "HumanMessage" for part in ast.walk(node.args[1]))
        if not isinstance(node, ast.Compare):
            return False
        return any(
            isinstance(part, ast.Constant) and part.value in PERSON_ROLES
            for side in node.comparators
            for part in ast.walk(side)
        ) and any(
            (isinstance(part, ast.Attribute) and part.attr in {"type", "role"})
            or (called_name(part) == "getattr" and "'type'" in ast.unparse(part))
            or (isinstance(part, ast.Name) and part.id in {"mtype", "msg_type", "message_type"})
            for part in ast.walk(node.left)
        )

    for function in functions(tree):
        mentioned = {part.id for part in ast.walk(function) if isinstance(part, ast.Name)}
        if not mentioned & SYNTHETIC_CHECKS:
            yield from (node for node in own_nodes(function) if names_a_person(node))


def message_content_as_text(tree: ast.Module) -> Iterator[ast.AST]:
    def is_content(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute) and node.attr == "content":
            return True
        return (
            isinstance(node, ast.Call)
            and called_name(node) == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "content"
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and called_name(node) == "str" and node.args and is_content(node.args[0]):
            yield node


def escaped_prompt_variables(tree: ast.Module) -> Iterator[ast.AST]:
    strings = [node for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    if not any(node.value == "mustache" for node in strings):
        return
    interpolated = {id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in node.values}
    for node in strings:
        if id(node) not in interpolated and ESCAPED_VARIABLE.search(INSIDE_AN_ELEMENT.sub("", node.value)):
            yield node


def secrets_in_urls(tree: ast.Module) -> Iterator[ast.AST]:
    for node in ast.walk(tree):
        if not isinstance(node, ast.JoinedStr):
            continue
        seen_scheme = False
        for part, following in zip(node.values, [*node.values[1:], None], strict=True):
            if isinstance(part, ast.Constant):
                seen_scheme = seen_scheme or "://" in str(part.value)
            elif (
                seen_scheme
                and SECRET_NAME.search(ast.unparse(part))
                and isinstance(following, ast.Constant)
                and str(following.value).startswith("@")
            ):
                yield node


def short_circuited_validation(tree: ast.Module) -> Iterator[ast.AST]:
    for node in ast.walk(tree):
        if isinstance(node, ast.BoolOp) and sum(called_name(value) == "is_valid" for value in node.values) > 1:
            yield node


def uncommitted_invalidation(tree: ast.Module) -> Iterator[ast.AST]:
    def is_invalidation(node: ast.AST) -> bool:
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            return False
        on_cache = isinstance(node.func.value, ast.Name) and node.func.value.id == "cache"
        return "invalidate" in node.func.attr or (on_cache and node.func.attr in {"delete", "delete_many"})

    models = (node for node in ast.walk(tree) if isinstance(node, ast.ClassDef))
    handlers = [
        function
        for function in functions(tree)
        if any(called_name(decorator) == "receiver" for decorator in function.decorator_list)
    ]
    for model in models:
        if any("Model" in ast.unparse(base) for base in model.bases):
            handlers += [
                item
                for item in model.body
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and item.name in INVALIDATING_METHODS
            ]
    for handler in handlers:
        yield from (node for node in own_nodes(handler) if is_invalidation(node))


def blocking_agent_calls(tree: ast.Module) -> Iterator[ast.AST]:
    for function in functions(tree):
        if not isinstance(function, ast.AsyncFunctionDef):
            continue
        entered = {
            id(item.context_expr)
            for node in own_nodes(function)
            if isinstance(node, ast.AsyncWith)
            for item in node.items
        }
        for node in own_nodes(function):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"invoke", "stream", "batch"}
                and id(node) not in entered
            ):
                yield node


def sync_auth_on_async_views(tree: ast.Module) -> Iterator[ast.AST]:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ClassDef)
            and any(isinstance(item, ast.AsyncFunctionDef) and item.name in HANDLERS for item in node.body)
            and any(re.search(r"(Required|PassesTest)Mixin\Z", ast.unparse(base)) for base in node.bases)
        ):
            yield node


def unvaried_htmx_answers(tree: ast.Module) -> Iterator[ast.AST]:
    def asks_for_htmx(node: ast.AST) -> bool:
        return called_name(node) == "is_htmx" or (isinstance(node, ast.Constant) and node.value in HTMX_HEADERS)

    def varies(node: ast.ClassDef | Function) -> bool:
        return any("vary_on_headers" in ast.unparse(decorator) for decorator in node.decorator_list)

    def reads(function: Function) -> bool:
        return function.name not in {"post", "put", "patch", "delete"} and any(map(asks_for_htmx, ast.walk(function)))

    for node in tree.body:
        if isinstance(node, ast.ClassDef) and not varies(node):
            yield from (item for item in functions(node) if reads(item) and not varies(item))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name != "is_htmx":
            is_view = bool(node.args.args) and node.args.args[0].arg == "request"
            if is_view and reads(node) and not varies(node):
                yield node


def dated_prompts(tree: ast.Module) -> Iterator[ast.AST]:
    def dated(value: object) -> bool:
        return isinstance(value, str) and re.search(r"\b20[2-9]\d\b", value) is not None

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(PROMPT_NAME.search(ast.unparse(target)) for target in node.targets):
            yield from (part for part in ast.walk(node.value) if isinstance(part, ast.Constant) and dated(part.value))


def translations_in_f_strings(tree: ast.Module) -> Iterator[ast.AST]:
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            yield from (part for part in ast.walk(node) if called_name(part) in TRANSLATORS)


RULES = (
    SourceRule(
        name="locks-expire",
        remedy="Pass `timeout=`: a holder killed mid-run otherwise strands the key, and every later caller waits.",
        find=locks_without_expiry,
        flags=("cache.lock(key, blocking=True)", "client.lock(key, timeout=None)"),
        allows=("cache.lock(key, timeout=60)", "threading.Lock()"),
    ),
    SourceRule(
        name="patterns-end-the-string",
        remedy=r"End the pattern with `\Z`: `$` also matches before a trailing newline, so `name\n` passes.",
        find=line_anchored_patterns,
        flags=(r"re.compile(r'^[a-z]+$')", r"re.compile(r'^a\\$')"),
        allows=(r"re.compile(r'^[a-z]+\Z')", "re.compile(r'^a$', re.MULTILINE)", r"re.compile(r'^cost\$')"),
    ),
    SourceRule(
        name="field-patterns-are-anchored",
        remedy="Anchor the pattern with `^` and `$`: pydantic searches, so one matching character passes the rest.",
        find=unanchored_field_patterns,
        flags=("Field(pattern=r'[a-z]')", "StringConstraints(pattern=r'^[a-z]')"),
        allows=("Field(pattern=r'^[a-z]+$')", r"Field(pattern=r'\S')", "Field(pattern=NAME)"),
    ),
    SourceRule(
        name="agent-state-is-returned",
        remedy='Return the change, with `Command(update={"key": value})` from a tool: assigning it is never saved.',
        find=assigned_agent_state,
        flags=("runtime.state['token'] = token", "runtime.state.update(token=token)", "request.state['n'] += 1"),
        allows=("token = runtime.state['token']", "state = {}\nstate['a'] = 1", "runtime.state.get('token')"),
    ),
    SourceRule(
        name="person-messages-are-told-apart",
        remedy="Use `automation.agent.synthetic.is_person_message`: DAIV also adds messages with the human role.",
        find=unmarked_person_checks,
        flags=(
            "def f(m):\n    return m.type == 'human'",
            "def f(m):\n    return getattr(m, 'type', '') in ('human', 'user')",
            "def f(m):\n    return isinstance(m, HumanMessage)",
        ),
        allows=(
            "def f(m):\n    return is_person_message(m)",
            "def f(m):\n    return isinstance(m, HumanMessage) and not is_synthetic(m)",
            "def f(m):\n    return m.type == 'tool'",
        ),
        reviewed={
            "automation/agent/deferred/inline.py::_insertion_point": "a provider's rule on turn order",
            "automation/agent/deferred/inline.py::_load_results": "an anchor in the history, whoever wrote it",
            "chat/api/threads.py::_is_user_message": "what the browser sent, before DAIV adds its own messages",
        },
    ),
    SourceRule(
        name="message-text-is-read-as-text",
        remedy="Read `message.text`: `content` is a list of blocks on some providers, and `str()` returns its repr.",
        find=message_content_as_text,
        flags=("str(response.content)", "str(getattr(response, 'content', response))"),
        allows=("response.text", "str(response)"),
    ),
    SourceRule(
        name="prompt-variables-are-not-escaped",
        remedy="Write `{{{name}}}` or `{{&name}}`: mustache HTML-escapes `{{name}}`, so code reaches the model as "
        "`&lt;`. Inside an element, as in `<name>{{name}}</name>`, escaping is wanted and allowed.",
        find=escaped_prompt_variables,
        flags=("t = f('Diff: {{diff}}', 'mustache')", "T = 'on {{ branch }}'\nf(T, template_format='mustache')"),
        allows=(
            "t = f('Diff: {{{diff}}}', 'mustache')",
            "t = f('{{#on}}<name>{{name}}</name>{{/on}}', 'mustache')",
            "t = 'Diff: {{diff}}'",
        ),
    ),
    SourceRule(
        name="urls-carry-no-secret",
        remedy="Send the credential in a header: a URL ends up in git config, logs and error reports.",
        find=secrets_in_urls,
        flags=("f'https://oauth2:{token}@{host}'", "url.replace('://', f'://x:{self.api_key}@')"),
        allows=("f'https://{host}/{token}'", "f'{user}@{host}'"),
    ),
    SourceRule(
        name="every-form-is-validated",
        remedy="Call each `is_valid()` first and combine the results: `and` skips the later ones' errors.",
        find=short_circuited_validation,
        flags=("form.is_valid() and formset.is_valid()",),
        allows=("form.is_valid() and ready", "all([form.is_valid(), formset.is_valid()])"),
    ),
    SourceRule(
        name="invalidation-waits-for-commit",
        remedy="Use `transaction.on_commit`: a reader otherwise caches the old row again before the commit.",
        find=uncommitted_invalidation,
        flags=(
            "class A(models.Model):\n    def save(self):\n        self.invalidate_cache()",
            "@receiver(post_save)\ndef f(**kwargs):\n    cache.delete(KEY)",
        ),
        allows=(
            "class A(models.Model):\n    def save(self):\n        transaction.on_commit(self.invalidate_cache)",
            "@receiver(post_save)\ndef f(**kwargs):\n    transaction.on_commit(lambda: cache.delete(KEY))",
            "class Files:\n    def delete(self):\n        self.invalidate_cache()",
        ),
    ),
    SourceRule(
        name="async-code-awaits-the-agent",
        remedy="Await `ainvoke`, `astream` or `abatch`: the sync call blocks every request on the event loop.",
        find=blocking_agent_calls,
        flags=("async def f():\n    return agent.invoke(x)",),
        allows=(
            "async def f():\n    return await agent.ainvoke(x)",
            "async def f():\n    async with client.stream('GET', url) as r:\n        pass",
            "def f():\n    return agent.invoke(x)",
        ),
    ),
    SourceRule(
        name="async-views-check-the-user-themselves",
        remedy="Check `await request.auser()` in the handler: Django's auth mixins query the user synchronously.",
        find=sync_auth_on_async_views,
        flags=("class V(LoginRequiredMixin, View):\n    async def get(self): ...",),
        allows=(
            "class V(LoginRequiredMixin, View):\n    def get(self): ...",
            "class V(LoginRequiredMixin, View):\n    def get(self): ...\n    async def rows(self): ...",
        ),
    ),
    SourceRule(
        name="htmx-fragments-vary",
        remedy='Add `vary_on_headers("HX-Request")`: a cache, or the Back button, otherwise shows the bare fragment.',
        find=unvaried_htmx_answers,
        flags=(
            "class V(View):\n    def get(self, request):\n        return is_htmx(request)",
            "def rows(request):\n    return request.headers.get('HX-Request')",
        ),
        allows=(
            "@method_decorator(vary_on_headers('HX-Request'), name='dispatch')\n"
            "class V(View):\n    def get(self, request):\n        return is_htmx(request)",
            "@vary_on_headers('HX-Request')\ndef rows(request):\n    return is_htmx(request)",
            "class V(View):\n    def post(self, request):\n        return is_htmx(request)",
        ),
    ),
    SourceRule(
        name="prompts-name-no-year",
        remedy="Take the date from the run's context: a year written in a prompt steers searches to stale results.",
        find=dated_prompts,
        flags=("SEARCH_DESCRIPTION = 'Add the year, such as django 2025'", "PROMPT = f'It is 2026. {task}'"),
        allows=("RELEASED = '2026-01-01'", "PROMPT = 'Port 20250 is open'"),
    ),
    SourceRule(
        name="translations-stay-out-of-f-strings",
        remedy="Give the translation a name before the f-string: gettext before 0.23 skips a call inside one, so its "
        "text is missing from the catalogs and `make check-translations` passes here and fails in CI.",
        find=translations_in_f_strings,
        flags=("f'{label or gettext(\"No category\")} ({count})'", "f'{_(\"Name\")}: {name}'"),
        allows=("empty = gettext('No category')\nf'{label or empty} ({count})'", "gettext('%(n)s rows') % {'n': n}"),
    ),
)
