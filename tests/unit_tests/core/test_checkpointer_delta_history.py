"""``DAIVRedisSaver.aget_delta_channel_history`` against the stock parent-chain walk, on a real Redis.

The override reads the checkpoint index and the write registries directly, so only a Redis with JSON and search
(Redis 8, or Redis Stack) can tell whether it still returns what ``AsyncRedisSaver`` would. CI points
``DAIV_TEST_REDIS_URL`` at one; without it these tests skip.
"""

from __future__ import annotations

import os
import uuid
from typing import Annotated, TypedDict
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, RemoveMessage, ToolMessage
from langgraph.channels.delta import DeltaChannel
from langgraph.checkpoint.redis.aio import AsyncRedisSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import _messages_delta_reducer
from langgraph.types import Send
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redisvl.exceptions import RedisSearchError

from core.checkpointer import DAIVRedisSaver, aresolve_thread_messages, open_checkpointer

REDIS_URL = os.environ.get("DAIV_TEST_REDIS_URL", "")

# Enough that task ids, which are hashes, cannot fall in call order by chance.
PARALLEL_TOOLS = 8

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="needs a Redis with JSON and search in DAIV_TEST_REDIS_URL")


def _append(state: list[str], writes: list[list[str]]) -> list[str]:
    return [*state, *(event for write in writes for event in write)]


class _State(TypedDict):
    messages: Annotated[list[AnyMessage], DeltaChannel(_messages_delta_reducer, snapshot_frequency=3)]
    events: Annotated[list[str], DeltaChannel(_append, snapshot_frequency=2)]


def _model(state: _State) -> dict:
    if state["messages"][-1].content == "forget":
        return {"messages": [RemoveMessage(id=state["messages"][0].id)], "events": ["forget"]}
    return {"messages": [AIMessage(content=f"answer {len(state['messages'])}")], "events": ["model"]}


def _fan_out(state: _State) -> list[Send] | str:
    if state["events"][-1] == "forget":
        return END
    return [Send("tool", {"n": n}) for n in range(PARALLEL_TOOLS)]


def _tool(arg: dict) -> dict:
    return {"messages": [ToolMessage(content=f"tool {arg['n']}", tool_call_id=f"call-{arg['n']}")]}


def _graph(saver: AsyncRedisSaver):
    builder = StateGraph(_State)
    builder.add_node("model", _model)
    builder.add_node("tool", _tool)
    builder.add_edge(START, "model")
    builder.add_conditional_edges("model", _fan_out, ["tool", END])
    builder.add_edge("tool", END)
    return builder.compile(checkpointer=saver)


@pytest.fixture
async def saver(settings):
    settings.DJANGO_REDIS_CHECKPOINT_URL = REDIS_URL
    settings.DJANGO_REDIS_CHECKPOINT_TTL_MINUTES = 60 * 24 * 7
    for attempt in range(2):
        try:
            async with open_checkpointer() as saver:
                yield saver
            return
        except ResponseError as exc:
            if attempt or "already exists" not in str(exc):
                raise


@pytest.fixture
async def thread(saver):
    """A thread of six turns: parallel tool writes in one superstep, a removed message, several snapshots."""
    thread_id = str(uuid.uuid4())
    config = {"configurable": {"thread_id": thread_id}}
    graph = _graph(saver)
    for turn, text in enumerate(["one", "two", "three", "forget", "four", "five"]):
        await graph.ainvoke({"messages": [HumanMessage(content=text, id=f"h{turn}")], "events": [text]}, config)
    yield graph, config
    await saver.adelete_thread(thread_id)


async def _checkpoints(saver, config) -> list:
    return [tup async for tup in saver.alist(config)]


async def _stock(saver, config, channels):
    return await AsyncRedisSaver.aget_delta_channel_history(saver, config=config, channels=channels)


async def _assert_matches_stock(saver, target, channels) -> None:
    assert await saver.aget_delta_channel_history(config=target, channels=channels) == await _stock(
        saver, target, channels
    )


def _without_the_stock_walk():
    return patch.multiple(
        AsyncRedisSaver,
        aget_delta_channel_history=AsyncMock(side_effect=AssertionError),
        aget_tuple=AsyncMock(side_effect=AssertionError),
    )


def _checkpoint_key(saver, tup) -> str:
    return saver._make_redis_checkpoint_key_cached(**tup.config["configurable"])


@pytest.mark.parametrize("channels", [["messages"], ["events"], ["messages", "events"]])
async def test_matches_the_stock_walk_at_every_checkpoint(saver, thread, channels):
    _, config = thread
    checkpoints = await _checkpoints(saver, config)
    assert len(checkpoints) > 10

    for target in [*(tup.config for tup in checkpoints), config]:
        await _assert_matches_stock(saver, target, channels)


def _tool_call_ids(messages: list[AnyMessage]) -> list[str]:
    return [message.tool_call_id for message in messages if isinstance(message, ToolMessage)]


@pytest.mark.parametrize("walk", [DAIVRedisSaver, AsyncRedisSaver])
async def test_parallel_tool_results_replay_in_call_order(saver, walk):
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    turn = {"messages": [HumanMessage(content="one", id="h0")], "events": ["one"]}
    live = (await _graph(saver).ainvoke(turn, config))["messages"]

    with patch.object(DAIVRedisSaver, "aget_delta_channel_history", walk.aget_delta_channel_history):
        replayed = await aresolve_thread_messages(saver, config, {})
    await saver.adelete_thread(config["configurable"]["thread_id"])

    assert _tool_call_ids(live) == [f"call-{n}" for n in range(PARALLEL_TOOLS)]
    assert _tool_call_ids(replayed) == _tool_call_ids(live)


async def _deep_target(saver, config) -> dict:
    return next(
        tup.config
        for tup in await _checkpoints(saver, config)
        if "messages" not in tup.checkpoint["channel_values"] and tup.metadata["step"] > 5
    )


async def test_reads_a_deep_chain_without_walking_it(saver, thread):
    _, config = thread
    target = await _deep_target(saver, config)
    expected = await _stock(saver, target, ["messages"])

    with _without_the_stock_walk():
        history = await saver.aget_delta_channel_history(config=target, channels=["messages"])

    assert history == expected
    assert "seed" in history["messages"]


async def test_a_fork_matches_the_stock_walk(saver, thread):
    graph, config = thread
    checkpoints = await _checkpoints(saver, config)
    branch = {"messages": [HumanMessage(content="branch", id="hb")]}
    fork = await graph.aupdate_state(checkpoints[len(checkpoints) // 2].config, branch, as_node="model")

    for target in (fork, checkpoints[0].config):
        await _assert_matches_stock(saver, target, ["messages"])


async def test_an_expired_ancestor_ends_the_chain_as_the_stock_walk_does(saver, thread):
    _, config = thread
    latest, parent, *_ = await _checkpoints(saver, config)
    await saver._redis.delete(_checkpoint_key(saver, parent))

    with _without_the_stock_walk():
        history = await saver.aget_delta_channel_history(config=latest.config, channels=["messages"])

    assert history == await _stock(saver, latest.config, ["messages"])
    assert history["messages"] == {"writes": []}


async def test_an_ancestor_gone_before_it_is_read_ends_the_chain_as_the_stock_walk_does(saver, thread):
    _, config = thread
    latest, parent, *_ = await _checkpoints(saver, config)
    search = saver._aparent_ids

    async def _search_then_expire(*args):
        parents = await search(*args)
        await saver._redis.delete(_checkpoint_key(saver, parent))
        return parents

    with patch.object(saver, "_aparent_ids", _search_then_expire), _without_the_stock_walk():
        history = await saver.aget_delta_channel_history(config=latest.config, channels=["messages"])

    assert history == await _stock(saver, latest.config, ["messages"])
    assert history["messages"] == {"writes": []}


@pytest.mark.parametrize("error", [RedisSearchError("search failed"), RedisConnectionError("connection lost")])
async def test_a_redis_error_falls_back_to_the_stock_walk(saver, thread, error):
    _, config = thread
    target = await _deep_target(saver, config)

    with patch.object(saver, "_aparent_ids", AsyncMock(side_effect=error)) as search:
        history = await saver.aget_delta_channel_history(config=target, channels=["messages"])

    search.assert_awaited_once()
    assert history == await _stock(saver, target, ["messages"])


async def test_a_thread_without_checkpoints_has_no_history(saver):
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    assert await saver.aget_delta_channel_history(config=config, channels=["messages"]) == {"messages": {"writes": []}}


async def test_the_graph_loads_the_state_the_stock_walk_loads(saver, thread):
    graph, config = thread
    with patch.object(DAIVRedisSaver, "aget_delta_channel_history", AsyncRedisSaver.aget_delta_channel_history):
        stock = await graph.aget_state(config)

    state = await graph.aget_state(config)

    assert state.values == stock.values
    assert state.values["messages"][0].content == "answer 1"
