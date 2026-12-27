from __future__ import annotations

import logging
from contextlib import asynccontextmanager, suppress
from inspect import isclass
from itertools import batched
from typing import TYPE_CHECKING, Any

from django.conf import settings

import orjson
from langchain_core.messages import AnyMessage, RemoveMessage
from langgraph.checkpoint.base import DeltaChannelHistory, get_checkpoint_id, writes_sort_key
from langgraph.checkpoint.redis.aio import AsyncRedisSaver
from langgraph.checkpoint.redis.base import BaseRedisSaver
from langgraph.checkpoint.redis.jsonplus_redis import JsonPlusRedisSerializer
from langgraph.checkpoint.redis.util import from_storage_safe_id, to_storage_safe_id, to_storage_safe_str
from langgraph.graph.message import REMOVE_ALL_MESSAGES, add_messages
from pydantic import BaseModel
from redis.exceptions import RedisError
from redisvl.exceptions import RedisVLError
from redisvl.query import FilterQuery
from redisvl.query.filter import Num, Tag

from core.checkpoint_types import registered_checkpoint_types

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable, Mapping, Sequence

    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver, PendingWrite

logger = logging.getLogger("daiv.checkpointer")

# ``_DeltaSnapshot`` wraps a full channel value when ``DeltaChannel`` writes a periodic
# snapshot into ``channel_values`` (see ``aresolve_thread_messages`` and the lossy-legacy
# unwrap in ``_unwrap_delta_snapshot``). It is a beta langgraph type; import defensively so
# a relocation can't break module import. ``langgraph-checkpoint-redis`` 0.5.2 now
# round-trips ``_DeltaSnapshot`` natively on both the encode path
# (``_preprocess_redis_json`` emits a ``{"__delta_snapshot__": True, "value": ...}`` marker)
# and the decode path (``_revive_if_needed`` reconstructs it from that marker), so the
# bespoke ``DAIVRedisSerializer`` overrides that existed to prevent Sentry DAIV-1S are gone
# (see the class docstring). This import is now only needed by ``_unwrap_delta_snapshot``,
# which unwraps a *live* ``_DeltaSnapshot`` a 0.5.2 read path hands back. With it ``None``
# (langgraph relocated the type) that helper degrades to its lossy-legacy heuristic, so a
# relocation log stays visible rather than silently misfiring.
try:
    from langgraph.checkpoint.serde.types import _DeltaSnapshot
except ImportError:  # pragma: no cover - defensive against langgraph beta churn
    _DeltaSnapshot = None  # ty: ignore[invalid-assignment]
    logger.error(
        "langgraph._DeltaSnapshot is no longer importable from langgraph.checkpoint.serde.types; "
        "_unwrap_delta_snapshot will fall back to its lossy-legacy heuristic instead of unwrapping "
        "a live _DeltaSnapshot. Update the import path."
    )


class DAIVRedisSerializer(JsonPlusRedisSerializer):
    """Redis checkpoint serializer that round-trips DAIV domain pydantic models.

    The stock ``_default_handler`` encodes plain pydantic models from ``obj.__dict__``; this
    class overrides it to emit ``model_dump(mode="json")`` so nested models and types serialise
    cleanly (the agent stores a :class:`~codebase.base.MergeRequest` in ``GitState.merge_request``).
    LangChain objects (messages) carry ``to_json`` and keep flowing through the parent's safe path
    untouched.

    ``set`` no longer needs an override here. A checkpointed ``set`` (e.g.
    ``loaded_tool_names``) was silently nulled by older ``JsonPlusRedisSerializer`` revivers;
    ``langgraph-checkpoint-redis`` reconstructs it upstream in ``_revive_if_needed``, so the
    bespoke ``_reviver`` this class used to carry is gone. ``tests/unit_tests/core/test_checkpointer.py``
    guards the round-trip (mechanism detailed there) so a downgrade or upstream regression fails
    loudly rather than nulling production sets.

    ``_DeltaSnapshot`` no longer needs an override here. deepagents >= 0.6 stores ``messages``
    in a langgraph ``DeltaChannel`` whose periodic snapshot blob is a ``_DeltaSnapshot``
    NamedTuple living in ``channel_values``. The stock redis serializer used to have no
    ``_DeltaSnapshot`` support -- it treated the NamedTuple as a plain tuple, orjson emitted a
    bare JSON array ``[value]``, and the read path returned a nested list ``[[msg, ...]]`` with
    the wrapper lost, which later made ``convert_to_messages([[msg, ...]])`` raise
    ``NotImplementedError: Message as a sequence must be (role string, template)`` (Sentry
    DAIV-1S). This class used to carry bespoke ``_preprocess_interrupts`` / ``_revive_if_needed``
    overrides that round-tripped ``_DeltaSnapshot`` through an ``lc:2`` constructor envelope.
    ``langgraph-checkpoint-redis`` 0.5.2 fixed that upstream: ``_preprocess_redis_json`` now
    emits a ``{"__delta_snapshot__": True, "value": ...}`` marker and ``_revive_if_needed``
    reconstructs it, so the overrides (and the ``_DELTA_SNAPSHOT_ID`` / ``_is_delta_snapshot_envelope``
    machinery they needed) are gone -- the stock encode/decode paths round-trip it losslessly.
    ``_unwrap_delta_snapshot`` still unwraps a *live* ``_DeltaSnapshot`` on the messages read
    path, and tolerates the lossy legacy form from checkpoints written before the 0.5.2 fix.

    On the happy path decode round-trips: the redis read path (``_revive_if_needed``)
    reconstructs the ``lc:2`` envelope for any importable class by delegating to the base
    reviver (``_reviver`` → ``_revive_lc2``). But that reviver can fall back to returning the raw
    envelope ``dict`` on a reconstruction failure -- so if a model's schema drifts across a
    deploy (a field renamed/required/retyped, or the class relocated), a checkpointed model
    silently comes back as a ``dict`` with no log. Consumers must therefore not assume the
    revived value is the model: ``merge_request`` reads all go through
    ``automation.agent.git_state.checkpointed_merge_request``, which rejects a degraded value
    rather than letting an ``AttributeError`` surface far downstream. ``__init__`` passes the types
    apps registered with :func:`core.checkpoint_types.register_checkpoint_type` (``MergeRequest``,
    from ``AutomationConfig.ready()``) as ``allowed_json_modules``: in
    ``langgraph-checkpoint-redis`` 0.5.2 the read path consults it for real -- a class not on
    the allowlist (and not a known-safe LangGraph/LangChain type) is refused by
    ``_check_allowed_json_modules`` and revives to the raw ``dict`` with a warning, so the
    allowlist is now a runtime gate, not just the documented decode gate it was in 0.5.1.

    Exceptions (LangGraph's ``ERROR`` pending writes) are stored as ``repr(exc)``, as LangGraph's
    msgpack encoder does; the ``lc:2`` exception envelopes written before revive to ``None``
    without the allowlist warning.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("allowed_json_modules", registered_checkpoint_types())
        super().__init__(**kwargs)

    def _reviver(self, value: dict[str, Any]) -> Any:
        if value.get("lc") == 2:
            with suppress(ValueError):
                cls = self._constructor_class(value)
                if isclass(cls) and issubclass(cls, BaseException):
                    return None
        return super()._reviver(value)

    def _default_handler(self, obj: Any) -> Any:
        if isinstance(obj, BaseException):
            return repr(obj)
        # Intercept plain pydantic models (those without ``to_json``) and encode them
        # via ``model_dump(mode="json")`` rather than the stock ``__dict__`` path, so
        # nested models and types serialise cleanly. LangChain messages are pydantic
        # too but carry ``to_json``, so the guard yields them to the parent's safe path.
        if isinstance(obj, BaseModel) and not hasattr(obj, "to_json"):
            cls = type(obj)
            return {
                "lc": 2,
                "type": "constructor",
                # Module kept dotted (not split into parts) so it matches the
                # class-based allowlist entry ``(cls.__module__, cls.__name__)`` and
                # the reviver imports it cleanly.
                "id": [cls.__module__, cls.__name__],
                "kwargs": obj.model_dump(mode="json"),
            }
        return super()._default_handler(obj)


class DAIVRedisSaver(AsyncRedisSaver):
    """``AsyncRedisSaver`` that replays writes in the order the run applied them, and rebuilds ``DeltaChannel`` history
    in a fixed number of round trips.

    The stock saver stores each write's ``task_path`` but ignores it on read, so parallel tool results come back in an
    arbitrary order. Newer Claude models reject a thinking block whose earlier messages moved, and the prompt cache
    misses from the first moved result on. Here ``aget_tuple`` and the delta history sort writes by ``writes_sort_key``;
    ``alist`` still doesn't.

    The stock ``aget_delta_channel_history`` follows the parent chain with one ``aget_tuple`` per ancestor, about
    seven sequential Redis calls each, so a thread 50 checkpoints past its last snapshot costs ~350 round trips on
    every page load and every run start. Here the chain comes from one search on the checkpoint index, as deep as the
    target's ``counters_since_delta_snapshot`` says the snapshot is; the seed and the write-key registries come in one
    pipeline, and the requested channels' writes in another.
    Like the stock walk, the chain ends at the first ancestor that no longer exists.

    Whatever this cannot answer exactly as the stock walk would goes to it: a target without the counters or a stored
    timestamp, a chain the search did not cover (a fork with siblings in range), a Redis error, no key registry, or a
    TTL refresh on read, which only the stock ``aget_tuple`` performs.
    """

    async def aget_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, DeltaChannelHistory]:
        if channels and self._key_registry is not None and not (self.ttl_config or {}).get("refresh_on_read"):
            try:
                history = await self._abatched_delta_history(config, channels)
            except RedisError, RedisVLError:
                logger.warning("Batched delta history failed, walking the parent chain instead", exc_info=True)
                history = None
            if history is not None:
                return history
        return await super().aget_delta_channel_history(config=config, channels=channels)

    async def _abatched_delta_history(
        self, config: RunnableConfig, channels: Sequence[str]
    ) -> dict[str, DeltaChannelHistory] | None:
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        head = await self._aread_head(thread_id, checkpoint_ns, get_checkpoint_id(config))
        if head is None:
            return None
        parent_id, checkpoint_ts, metadata = head
        history: dict[str, DeltaChannelHistory] = {channel: {"writes": []} for channel in channels}
        if not parent_id:
            return history
        counters = metadata.get("counters_since_delta_snapshot") or {}
        if checkpoint_ts is None or any(channel not in counters for channel in channels):
            return None
        depth = max(int(counters[channel][1]) for channel in channels)
        parents = await self._aparent_ids(thread_id, checkpoint_ns, checkpoint_ts, metadata.get("step"), depth + 2)

        chain: list[str] = []
        cursor = parent_id
        while cursor and cursor in parents:
            chain.append(cursor)
            cursor = parents[cursor]

        pipeline = self._redis.pipeline(transaction=False)
        for chain_id in chain:
            key = self._make_redis_checkpoint_key_cached(thread_id, checkpoint_ns, chain_id)
            for channel in channels:
                pipeline.json().get(key, f'$.checkpoint.channel_values["{channel}"]')
            pipeline.zrange(self._key_registry.make_write_keys_zset_key(thread_id, checkpoint_ns, chain_id), 0, -1)
        if cursor:
            pipeline.exists(self._make_redis_checkpoint_key_cached(thread_id, checkpoint_ns, cursor))
        replies = await pipeline.execute()
        complete = not (cursor and replies.pop())

        remaining = set(channels)
        visits: list[tuple[list[bytes | str], frozenset[str]]] = []
        for *stored, write_keys in batched(replies, len(channels) + 1, strict=True):
            if not remaining:
                break
            if None in stored:
                complete = True
                break
            visits.append((write_keys, frozenset(remaining)))
            for channel, value in zip(channels, stored, strict=True):
                if channel in remaining and value:
                    history[channel]["seed"] = self._recursive_deserialize(value[0])
                    remaining.discard(channel)
        if remaining and not complete:
            return None

        await self._aappend_writes(history, visits)
        return history

    async def _aappend_writes(
        self, history: dict[str, DeltaChannelHistory], visits: list[tuple[list[bytes | str], frozenset[str]]]
    ) -> None:
        """Append each visited checkpoint's writes to the channels active at it, oldest checkpoint first."""
        documents = await self._aread_writes([write_key for keys, _ in visits for write_key in keys])
        for keys, active in reversed(visits):
            stored = [documents[key] for key in keys if key in documents and documents[key]["channel"] in active]
            for write in self._load_ordered_writes(stored):
                history[write[1]]["writes"].append(write)

    async def _aload_pending_writes(
        self, thread_id: str, checkpoint_ns: str = "", checkpoint_id: str = ""
    ) -> list[PendingWrite]:
        write_keys = await self._key_registry.get_write_keys(thread_id, checkpoint_ns, checkpoint_id)
        return self._load_ordered_writes((await self._aread_writes(write_keys)).values())

    async def _aread_writes(self, write_keys: Sequence[bytes | str]) -> dict[bytes | str, dict[str, Any]]:
        """The stored writes behind ``write_keys``, without the expired ones."""
        pipeline = self._redis.pipeline(transaction=False)
        for write_key in write_keys:
            pipeline.json().get(write_key)
        documents = zip(write_keys, await pipeline.execute(), strict=True)
        return {write_key: document for write_key, document in documents if document}

    def _load_ordered_writes(self, documents: Iterable[dict[str, Any]]) -> list[PendingWrite]:
        """One checkpoint's stored writes, deserialized in the order the run applied them."""
        ordered = sorted(
            documents,
            key=lambda document: writes_sort_key(document.get("task_path", ""), document["task_id"], document["idx"]),
        )
        return BaseRedisSaver._load_writes(
            self.serde, {(document["task_id"], document["idx"]): document for document in ordered}
        )

    async def _aread_head(
        self, thread_id: str, checkpoint_ns: str, checkpoint_id: str | None
    ) -> tuple[str, float | None, dict[str, Any]] | None:
        """The target's parent id, stored timestamp and metadata; ``None`` when it does not exist."""
        if checkpoint_id:
            key = self._make_redis_checkpoint_key_cached(thread_id, checkpoint_ns, checkpoint_id)
        elif not (key := await self._redis.get(self._make_redis_checkpoint_latest_key(thread_id, checkpoint_ns))):
            return None
        document = await self._redis.json().get(key, "$.parent_checkpoint_id", "$.checkpoint_ts", "$.metadata")
        if not document or not document.get("$.parent_checkpoint_id"):
            return None
        metadata = (document.get("$.metadata") or [None])[0]
        if isinstance(metadata, str | bytes):
            metadata = orjson.loads(metadata)
        return (
            from_storage_safe_id(document["$.parent_checkpoint_id"][0] or ""),
            (document.get("$.checkpoint_ts") or [None])[0],
            metadata or {},
        )

    async def _aparent_ids(
        self, thread_id: str, checkpoint_ns: str, checkpoint_ts: float, step: int | None, limit: int
    ) -> dict[str, str]:
        """Each of the thread's ``limit`` newest checkpoints at or before ``checkpoint_ts``, mapped to its parent.

        A ``step`` bounds the match to the ``limit`` steps before it, so a long thread is not sorted whole.
        """
        filter_expression = (
            (Tag("thread_id") == to_storage_safe_id(thread_id))
            & (Tag("checkpoint_ns") == to_storage_safe_str(checkpoint_ns))
            & (Num("checkpoint_ts") <= checkpoint_ts)
        )
        if step is not None:
            filter_expression &= Num("step") >= step - limit
        query = FilterQuery(
            filter_expression=filter_expression,
            return_fields=["checkpoint_id", "parent_checkpoint_id"],
            num_results=limit,
            sort_by=("checkpoint_id", "DESC"),
        )
        return {
            from_storage_safe_id(doc["checkpoint_id"]): from_storage_safe_id(doc["parent_checkpoint_id"] or "")
            for doc in (await self.checkpoints_index.search(query)).docs
        }


@asynccontextmanager
async def open_checkpointer() -> AsyncGenerator[AsyncRedisSaver]:
    """Yield a configured :class:`DAIVRedisSaver` using project settings.

    Single source of truth for the Redis connection + TTL. The default serializer is
    swapped for :class:`DAIVRedisSerializer` so domain pydantic models in agent state
    survive the checkpoint round-trip.
    """
    async with DAIVRedisSaver.from_conn_string(
        settings.DJANGO_REDIS_CHECKPOINT_URL, ttl={"default_ttl": settings.DJANGO_REDIS_CHECKPOINT_TTL_MINUTES}
    ) as cp:
        cp.serde = DAIVRedisSerializer()
        yield cp


def _unwrap_delta_snapshot(value: Any) -> Any:
    """Unwrap a ``DeltaChannel`` snapshot to its stored value; pass anything else through.

    Two encodings are unwrapped:

    * A live ``_DeltaSnapshot`` NamedTuple -- what the stock ``langgraph-checkpoint-redis``
      0.5.2 serializer round-trips (``_preprocess_redis_json`` / ``_revive_if_needed`` reconstruct
      it from the ``__delta_snapshot__`` marker) for checkpoints written after 0.5.2 -- yields
      its ``.value``.
    * The *lossy legacy* form from a checkpoint written BEFORE that fix: the stock serializer emitted
      the single-field NamedTuple as a bare JSON array ``[value]``, so a ``messages`` snapshot comes
      back doubly-nested as ``[[msg, ...]]`` with the wrapper lost. Such checkpoints still live in
      Redis until their TTL expires, so reading one (e.g. rendering an old session in the dashboard)
      must unwrap the inner list rather than feed ``[[msg, ...]]`` to ``add_messages`` -- which unpacks
      the inner list as ``(role, template)`` and raises ``NotImplementedError: Message as a sequence
      must be (role string, template)`` (Sentry DAIV-1S / DAIV-1T).

    The lossy heuristic (length-1 list whose sole element is a list) is unambiguous for the ``messages``
    channel this helper serves: a genuine messages list holds messages (objects or ``lc`` envelope
    dicts), never lists, so it never misfires -- and a lossy empty snapshot ``[[]]`` correctly unwraps
    to ``[]``. A genuine list is returned unchanged (identity preserved) so the inline fast-path caller
    can keep returning it as-is.
    """
    if _DeltaSnapshot is not None and isinstance(value, _DeltaSnapshot):
        return value.value
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], list):
        return value[0]
    return value


async def aresolve_thread_messages(
    cp: BaseCheckpointSaver, config: RunnableConfig, channel_values: dict[str, Any]
) -> list[AnyMessage]:
    """Return a thread's full ``messages`` list, reconstructing ``DeltaChannel`` state.

    deepagents >= 0.6 declares the agent's ``messages`` key as langgraph's (beta)
    ``DeltaChannel``. Its ``checkpoint()`` returns a sentinel on non-snapshot supersteps,
    so ``messages`` is **absent** from the checkpoint's ``channel_values`` on essentially
    every finished chat (snapshots only land every ~50 message updates). The accumulated
    list must instead be replayed from ancestor writes via the
    ``aget_delta_channel_history`` contract. ``langgraph-checkpoint-redis`` 0.5.1 does not
    reconstruct delta channels inside ``aget_tuple`` (by design — that is what keeps the
    checkpoint O(N)), so a raw ``channel_values["messages"]`` read comes back empty and
    the transcript renders blank on reload.

    Resolution order:

    * ``messages`` resolves to a list in ``channel_values`` (a plain inline list from
      deepagents < 0.6 ``add_messages``, or a ``_DeltaSnapshot`` wrapping one) — return it.
    * otherwise (absent on a non-snapshot delta step) — replay ``seed + writes`` from the
      delta history.

    The replay folds writes through the public ``add_messages`` reducer. deepagents' own
    ``_messages_delta_reducer`` is ``add_messages`` semantics (id-dedup, ``RemoveMessage``
    tombstones, ``REMOVE_ALL_MESSAGES`` reset) minus per-chunk coercion — and only full
    messages are ever checkpointed. It also ignores the deletion of a message it does not hold,
    where ``add_messages`` raises, so ``_applicable`` drops those first: each write expires on its
    own, and a deletion can outlive the message it deletes. Returns ``[]`` when nothing is
    recoverable.
    """
    raw = _unwrap_delta_snapshot(channel_values.get("messages"))
    if isinstance(raw, list):
        return raw

    # ``channel_values`` comes from the caller's read, so a legacy inline thread costs no history read;
    # ``config`` should name that same checkpoint, or a newer one may supply the messages.
    history = await cp.aget_delta_channel_history(config=config, channels=["messages"])
    entry = history.get("messages") or {}
    seed = _unwrap_delta_snapshot(entry.get("seed"))
    messages: list[AnyMessage] = list(seed) if isinstance(seed, list) else []
    # PendingWrite is ``(task_id, channel, value)``; fold each channel write oldest-to-newest.
    for write in entry.get("writes") or []:
        messages = add_messages(messages, _applicable(write[2], messages))
    return messages


def _applicable(write: AnyMessage | list[AnyMessage], messages: list[AnyMessage]) -> list[AnyMessage]:
    """The messages of ``write`` without the deletions of messages that neither ``messages`` nor ``write`` holds yet."""
    held = {REMOVE_ALL_MESSAGES, *(message.id for message in messages)}
    kept = []
    for message in write if isinstance(write, list) else [write]:
        if isinstance(message, RemoveMessage) and message.id not in held:
            continue
        held.add(message.id)
        kept.append(message)
    return kept


async def aread_thread_values(cp: BaseCheckpointSaver, thread_id: str) -> dict[str, Any] | None:
    """The thread's latest channel values with ``messages`` resolved (see :func:`aresolve_thread_messages`), or
    ``None`` when it has no checkpoint: never written, or expired."""
    config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
    checkpoint = await cp.aget_tuple(config)
    if checkpoint is None:
        return None
    channel_values = (checkpoint.checkpoint or {}).get("channel_values", {})
    return {**channel_values, "messages": await aresolve_thread_messages(cp, checkpoint.config, channel_values)}
