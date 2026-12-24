from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from automation.agent.deferred.index import DeferredToolsIndex

_INSTRUCTIONS = """\
## `tool_search` (deferred tools)

Some tools are deferred — only their names and summaries are loaded into your context. Their full schemas are not loaded until you call `tool_search` to load them. Once loaded, the tool is callable for the rest of the session. If you can no longer see a loaded tool's schema, call `tool_search` again.

How to use:
- Prefer `select` (a JSON array of exact tool names from `<available-deferred-tools>` below) — fastest and most precise.
- Use `query` (a keyword string) only when you can't identify the right tool from its name.
- Do NOT call a deferred tool by name without loading it first — the call will fail.
- `select` must be an array, not a string. `["gitlab"]` is correct; `"[\"gitlab\"]"` or `"gitlab"` is not.

Notes:
- The list below is exhaustive and stable across the conversation. It shows what *can* be loaded, not what you have already loaded this session.
- When the user asks what tools or capabilities you have, include the deferred tools alongside your loaded tools, marked as deferred.

<example>
{"name": "tool_search", "arguments": {"select": ["gitlab"]}}            # preferred when the name is known
{"name": "tool_search", "arguments": {"query": "open pull request"}}    # only when browsing by capability
</example>"""  # noqa: E501


_DISPATCH_INSTRUCTIONS = """\
Deferred tools never join your tool list, even once loaded. Run a loaded tool with `call_tool`: pass its exact name and its arguments as a JSON object matching the schema `tool_search` returned.

<example>
{"name": "call_tool", "arguments": {"name": "gitlab", "arguments": {"project_id": "group/repo", "iid": 12}}}
</example>"""  # noqa: E501


def deferred_tool_lines(index: DeferredToolsIndex) -> str:
    return "\n".join(f"{entry.name}: {entry.summary}" for entry in index.deferred_entries())


def build_deferred_tools_block(index: DeferredToolsIndex, *, dispatch: bool = False) -> str:
    """Render the deferred-tools advertisement appended to the system prompt.

    The output is intentionally independent of which tools have already been loaded.
    Anthropic hashes the cached prefix in tools → system → messages order, so a per-call
    change to the system block invalidates the cache from the system block onward — in
    observed traces ~22k tokens of fresh cache creation per deferred-tool load.

    ``dispatch`` adds how to run a loaded tool through ``call_tool``.
    """
    if not (body := deferred_tool_lines(index)):
        return ""

    instructions = f"{_INSTRUCTIONS}\n\n{_DISPATCH_INSTRUCTIONS}" if dispatch else _INSTRUCTIONS
    return f"{instructions}\n\n<available-deferred-tools>\n{body}\n</available-deferred-tools>"
