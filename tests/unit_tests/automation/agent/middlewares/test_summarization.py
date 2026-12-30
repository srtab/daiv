from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from deepagents.middleware import SummarizationMiddleware
from deepagents.middleware.summarization import compute_summarization_defaults
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from automation.agent.hooks.texts import HookText, HookTexts
from automation.agent.memory_marks import leave_out_of_memory
from automation.agent.middlewares.summarization import (
    COMPACTION_WINDOW_FRACTION,
    MAX_IMAGES_BEFORE_COMPACTION,
    build_summarization_middleware,
    event_without,
)
from automation.agent.usage_tracking import ResolvedWindow

LARGE_CONTENT = "x" * 3000
MODULE = "automation.agent.middlewares.summarization"


def _conversation(turns: int) -> list:
    messages = [HumanMessage("Write the module", id="h0")]
    for i in range(turns):
        content = LARGE_CONTENT if i == 0 else "small"
        messages.append(
            AIMessage(
                "",
                id=f"a{i}",
                tool_calls=[{"id": f"t{i}", "name": "write_file", "args": {"file_path": "/f", "content": content}}],
            )
        )
        messages.append(ToolMessage("ok", tool_call_id=f"t{i}", id=f"tm{i}"))
    return messages


async def _first_write_as_sent(middleware) -> str:
    """The ``content`` argument of the conversation's first tool call, as the model receives it."""
    messages = _conversation(turns=15)
    request = ModelRequest(
        model=FakeListChatModel(responses=["ok"]),
        messages=messages,
        state={"messages": messages},
        runtime=SimpleNamespace(context=None),
    )
    sent: list = []

    async def handler(req: ModelRequest) -> ModelResponse:
        sent.extend(req.messages)
        return ModelResponse(result=[AIMessage("done")])

    await middleware.awrap_model_call(request, handler)
    [first_call] = next(m for m in sent if m.id == "a0").tool_calls
    return first_call["args"]["content"]


async def test_old_tool_arguments_reach_the_model_unchanged_when_the_window_is_known():
    model = FakeListChatModel(responses=["ok"], profile={"max_input_tokens": 200_000})

    assert await _first_write_as_sent(build_summarization_middleware(model, StateBackend())) == LARGE_CONTENT


async def test_the_conversation_is_old_enough_to_be_truncated():
    truncating = SummarizationMiddleware(
        model=FakeListChatModel(responses=["ok"]),
        backend=StateBackend(),
        truncate_args_settings={"trigger": ("messages", 20), "keep": ("messages", 20)},
    )

    assert await _first_write_as_sent(truncating) != LARGE_CONTENT


def _built_with(model, catalog_window: int | None) -> dict:
    """The arguments the builder passes to deepagents' summarization, with the catalog lookup stubbed."""
    resolved = ResolvedWindow(catalog_window, "genai_prices") if catalog_window else None
    with (
        patch(f"{MODULE}.resolve_window_by_name", return_value=resolved),
        patch(f"{MODULE}.SharedHistoryMiddleware") as summarization,
    ):
        build_summarization_middleware(model, StateBackend())
    return summarization.call_args.kwargs


def test_a_profiled_window_keeps_deepagents_trigger_without_truncation():
    model = FakeListChatModel(responses=["ok"], profile={"max_input_tokens": 200_000})

    kwargs = _built_with(model, catalog_window=None)

    assert kwargs["trigger"] == compute_summarization_defaults(model)["trigger"]
    assert kwargs["truncate_args_settings"] is None


def test_a_catalog_window_below_the_fixed_trigger_moves_compaction_under_it():
    model = SimpleNamespace(profile=None, model_name="openai/small-model")

    kwargs = _built_with(model, catalog_window=128_000)

    assert kwargs["trigger"] == ("tokens", int(128_000 * COMPACTION_WINDOW_FRACTION))
    assert kwargs["truncate_args_settings"] is None


def test_a_catalog_window_above_the_fixed_trigger_keeps_it():
    model = SimpleNamespace(profile=None, model_name="anthropic/claude-sonnet-4.6")

    kwargs = _built_with(model, catalog_window=1_000_000)

    assert kwargs["trigger"] == compute_summarization_defaults(model)["trigger"]
    assert kwargs["truncate_args_settings"] is None


def test_an_unknown_window_keeps_deepagents_truncation():
    model = SimpleNamespace(profile=None, model_name="vendor/uncatalogued-model")

    kwargs = _built_with(model, catalog_window=None)

    defaults = compute_summarization_defaults(model)
    assert kwargs["trigger"] == defaults["trigger"]
    assert kwargs["truncate_args_settings"] == defaults["truncate_args_settings"]


@pytest.mark.parametrize("attribute", ["model_name", "model"])
def test_the_catalog_is_looked_up_by_the_configured_model_name(attribute):
    model = SimpleNamespace(profile=None, **{attribute: "z-ai/glm-5.1"})

    with (
        patch(f"{MODULE}.resolve_window_by_name", return_value=None) as lookup,
        patch(f"{MODULE}.SharedHistoryMiddleware"),
    ):
        build_summarization_middleware(model, StateBackend())

    lookup.assert_called_once_with("z-ai/glm-5.1")


def _screenshots(count: int) -> list:
    """A conversation of ``count`` small browser screenshots, each a tool call and its image result."""
    messages = [HumanMessage("Check the page", id="h0")]
    for i in range(count):
        call = {"id": f"t{i}", "name": "browser_screenshot", "args": {}}
        messages.append(AIMessage("", id=f"a{i}", tool_calls=[call]))
        image = {"type": "image", "base64": "iVBORw0KGgo=", "mime_type": "image/png"}
        messages.append(ToolMessage([image], tool_call_id=f"t{i}", id=f"tm{i}"))
    return messages


def _profiled_middleware(window: int):
    model = FakeListChatModel(responses=["ok"], profile={"max_input_tokens": window})
    return build_summarization_middleware(model, StateBackend())


@pytest.mark.parametrize("window", [200_000, 1_000_000])
def test_compaction_runs_once_the_conversation_holds_its_screenshot_budget(window):
    middleware = _profiled_middleware(window)
    below, at = _screenshots(MAX_IMAGES_BEFORE_COMPACTION - 10), _screenshots(MAX_IMAGES_BEFORE_COMPACTION)

    assert not middleware._should_summarize(below, middleware.token_counter(below))
    assert middleware._should_summarize(at, middleware.token_counter(at))


@pytest.mark.parametrize("window", [200_000, 1_000_000])
def test_what_compaction_keeps_holds_too_few_screenshots_to_compact_again(window):
    middleware = _profiled_middleware(window)
    messages = _screenshots(MAX_IMAGES_BEFORE_COMPACTION)

    kept = messages[middleware._determine_cutoff_index(messages) :]

    assert sum(isinstance(m, ToolMessage) for m in kept) < MAX_IMAGES_BEFORE_COMPACTION // 2


async def test_the_text_of_the_runs_hooks_counts_and_is_summarized():
    model = FakeListChatModel(responses=["ok"], profile={"max_input_tokens": 200_000})
    texts = HookTexts([1])
    heard = [
        HookText(plugin_id=plugin_id, plugin="demo", digest="a", source="startup", text="x" * 4000)
        for plugin_id in (1, 2)
    ]
    plain = HumanMessage("Hi", id="1")
    messages = [texts.attach(plain, heard)]
    middleware = build_summarization_middleware(model, StateBackend(), texts)

    with patch.object(middleware._lc_helper, "_acreate_summary", AsyncMock(return_value="s")) as standalone:
        await middleware._acreate_summary(messages)

    added = middleware.token_counter(messages) - middleware.token_counter([plain])
    assert 1000 <= added < 1100
    [summarized] = standalone.await_args.args[0]
    assert summarized.content.count("<plugin-hook") == 1


async def test_screenshots_below_the_budget_reach_the_model_unchanged():
    messages = _screenshots(MAX_IMAGES_BEFORE_COMPACTION - 10)
    request = ModelRequest(
        model=FakeListChatModel(responses=["ok"]),
        messages=messages,
        state={"messages": messages},
        runtime=SimpleNamespace(context=None),
    )
    sent: list = []

    async def handler(req: ModelRequest) -> ModelResponse:
        sent.extend(req.messages)
        return ModelResponse(result=[AIMessage("done")])

    await _profiled_middleware(1_000_000).awrap_model_call(request, handler)

    assert sent == messages


@pytest.mark.parametrize(
    ("cut_at", "seen"), [("h2", ["h2", "a2", "h3"]), ("r2", ["a2", "h3"])], ids=["at-a-kept-one", "at-a-deleted-one"]
)
@pytest.mark.parametrize("by_id", [True, False], ids=["by-id", "by-index"])
def test_an_event_still_cuts_at_the_same_place_once_messages_are_deleted(cut_at, seen, by_id):
    order = ["h1", "r1", "a1", "h2", "r2", "a2", "h3"] if cut_at == "h2" else ["h1", "r1", "h2", "r2", "a2", "h3"]
    messages = [HumanMessage(name, id=name) for name in order]
    summary = HumanMessage("summary")
    event = {"cutoff_index": order.index(cut_at), "summary_message": summary, "file_path": None}
    event |= {"created_at_index": order.index("a2")} | ({"cutoff_message_id": cut_at} if by_id else {})
    left = [message for message in messages if message.id not in {"r1", "r2"}]

    moved = event_without(event, messages, {"r1", "r2"})

    assert [message.id for message in left[moved["cutoff_index"] :]] == seen
    assert moved["cutoff_message_id"] == seen[0]
    assert left[moved["created_at_index"]].id == "a2"
    assert moved["summary_message"] is summary


def test_an_event_keeps_the_reasoning_after_the_summary_once_older_messages_expired():
    messages = [HumanMessage(name, id=name) for name in ("h1", "r1", "kept", "last", "new")]
    event = {"cutoff_index": 5, "cutoff_message_id": "kept", "created_at_index": 7}
    event["summary_message"] = HumanMessage("summary")
    left = [message for message in messages if message.id != "r1"]

    moved = event_without(event, messages, {"r1"})

    assert left[moved["cutoff_index"]].id == "kept"
    assert left[moved["created_at_index"]].id == "new"


def _result(call_id: str, content: str | list, *, skill: bool) -> ToolMessage:
    message = ToolMessage(content, tool_call_id=call_id, id=f"tm-{call_id}")
    if skill:
        leave_out_of_memory(message)
    return message


async def _sent_on_disk(root, results: list, *later, window: int = 200_000, rejected: bool = False) -> list:
    """The messages of the call the model answers, for a turn of ``results`` and ``later``, with ``/workspace`` at
    ``root``. When ``rejected``, the model first rejects a call as too long."""
    calls = [{"id": result.tool_call_id, "name": "bash", "args": {}} for result in results]
    messages = [HumanMessage("Go", id="h0"), AIMessage("", id="a0", tool_calls=calls), *results, *later]
    model = FakeListChatModel(responses=["A summary"], profile={"max_input_tokens": window})
    files = FilesystemBackend(root_dir=root, virtual_mode=True)
    backend = CompositeBackend(default=StateBackend(), routes={"/workspace/": files}, artifacts_root="/workspace")
    request = ModelRequest(
        model=model, messages=messages, state={"messages": messages}, runtime=SimpleNamespace(context=None)
    )
    rejections = [ContextOverflowError("prompt is too long")] if rejected else []
    handler = AsyncMock(side_effect=[*rejections, ModelResponse(result=[AIMessage("done")])])

    await build_summarization_middleware(model, backend).awrap_model_call(request, handler)

    return handler.await_args.args[0].messages


async def test_a_rejected_calls_results_are_each_saved_by_their_own_mark(tmp_path):
    skill, log = f"A skill. {LARGE_CONTENT}", f"A build log. {LARGE_CONTENT}"

    await _sent_on_disk(
        tmp_path, [_result("skill", skill, skill=True), _result("log", log, skill=False)], rejected=True
    )

    root = tmp_path / "large_tool_results"
    saved = {str(path.relative_to(root)): path.read_text() for path in root.rglob("*") if path.is_file()}
    assert saved == {"skills/skill": skill, "log": log}


async def test_a_rejected_call_recovers_when_its_result_is_a_saved_skills_note(tmp_path):
    saved = tmp_path / "large_tool_results/skills/c1"
    saved.parent.mkdir(parents=True)
    saved.write_text("The whole of a long skill")
    note = (
        "Tool result too large, the result of this tool call c1 was saved in the filesystem at this path: "
        "/workspace/large_tool_results/skills/c1"
    )
    result = _result("c1", f"{note}\n\nHere is a preview:\n{LARGE_CONTENT}", skill=True)

    sent = await _sent_on_disk(tmp_path, [result], rejected=True)

    assert sent[-1].text == note
    assert saved.read_text() == "The whole of a long skill"


@pytest.mark.parametrize("skill", [True, False], ids=["skill", "other"])
async def test_compaction_saves_no_image_of_a_skill(tmp_path, skill):
    image = _result("c1", [{"type": "image", "base64": "iVBORw0KGgo=", "mime_type": "image/png"}], skill=skill)
    later = [HumanMessage(LARGE_CONTENT, id=f"h{i}") for i in range(1, 150)]

    await _sent_on_disk(tmp_path, [image], *later, window=100_000)

    assert list(tmp_path.glob("conversation_history/*.md"))
    assert any(tmp_path.glob("conversation_history/media/*")) is not skill
