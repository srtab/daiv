(() => {
  const CALL_KINDS = {
    write_todos: null,
    ask_user_question: "question",
    publish_artifact: "publish",
    delegate_jobs: "delegated",
  };

  const NO_PUBLISH = Object.freeze([]);

  // Text only grows while it streams, so a segment found non-blank is not read (or tracked) again.
  const nonBlank = new WeakSet();

  const isText = (seg) => {
    if (nonBlank.has(seg)) return true;
    if (!String(seg.content ?? "").trim()) return false;
    nonBlank.add(seg);
    return true;
  };

  const kindOf = (seg) => {
    if (seg.type === "thinking") return "step";
    if (seg.type === "text") return isText(seg) ? "text" : null;
    if (seg.type !== "tool_call") return null;
    return Object.hasOwn(CALL_KINDS, seg.name) ? CALL_KINDS[seg.name] : "step";
  };

  // Built once per value of `fields` on the object and per `ctxId`, so a re-derive reuses what did not change.
  const memoByObject = (fields, build) => {
    const cache = new WeakMap();
    return (object, ctx, ctxId) => {
      const hit = cache.get(object);
      if (hit && hit.ctxId === ctxId && fields.every((f) => hit.values[f] === object[f])) return hit.value;
      const value = build(object, ctx);
      cache.set(object, { ctxId, values: Object.fromEntries(fields.map((f) => [f, object[f]])), value });
      return value;
    };
  };

  const rowFor = memoByObject(["args", "result", "status", "startedAt", "endedAt"], (seg, ctx) =>
    window.toolRow(seg, ctx),
  );

  // A publish that landed with a merge request goes in the run's card, every other one on a row below it.
  const publishFor = memoByObject([], (entries) => {
    const inCard = ({ status, merge_request_iid: iid }) => iid != null && ["opened", "pushed"].includes(status);
    return { mergeRequests: entries.filter(inCard), publishRows: entries.filter((entry) => !inCard(entry)) };
  });

  const artifactFor = memoByObject(["args", "result", "status"], (seg, latest) => window.artifactItem(seg, latest));

  const delegatedFor = memoByObject(["args", "result", "status", "legs"], (seg) => window.delegatedItem(seg));

  let lastRows = null;
  let lastRowsKey = null;
  let lastRowsId = 0;

  // By value, as a caller may rebuild the list on every derive; the same list skips stringifying its icon URIs.
  const rowsIdOf = (mcpRows) => {
    if (mcpRows === lastRows) return lastRowsId;
    lastRows = mcpRows;
    const key = JSON.stringify(mcpRows.map((row) => [row?.name, row?.icon, row?.read_only_tools]));
    if (key !== lastRowsKey) {
      lastRowsKey = key;
      lastRowsId += 1;
    }
    return lastRowsId;
  };

  const sumKey = (key, live) => {
    const prefix = live ? "live_sum_" : "sum_";
    const labelKey = prefix + key;
    return labelKey in window.TranscriptLabels.defaults ? labelKey : `${prefix}other`;
  };

  const sentenceCase = (s) => s.charAt(0).toLocaleUpperCase(PAGE_LANG) + s.slice(1);

  const lowerFirst = (s) => s.charAt(0).toLocaleLowerCase(PAGE_LANG) + s.slice(1);

  const tally = (rows) => {
    const counts = { failed: 0, added: 0, removed: 0 };
    for (const row of rows) {
      if (row.failed) counts.failed++;
      if (row.diff) {
        counts.added += row.diff.added;
        counts.removed += row.diff.removed;
      }
    }
    return counts;
  };

  const summarize = (steps) => {
    const T = window.TranscriptLabels;
    const line = { icon: steps[0]?.row.icon ?? "", text: "", ...tally(steps.map((s) => s.row)), running: null };
    // Clauses by tense: insertion order puts the part holding the first step first.
    const byTense = new Map();
    let thoughtSecs = 0;
    let timed = true;
    for (const { seg, row } of steps) {
      const running = seg.status === "running";
      if (running) line.running = row.livePhrase;
      const { key, name } = row.category;
      if (key === "thinking") {
        if (row.thoughtSecs == null) timed = false;
        else thoughtSecs += row.thoughtSecs;
        continue;
      }
      if (!byTense.has(running)) byTense.set(running, new Map());
      const clauses = byTense.get(running);
      const id = `${key}\n${name ?? ""}`;
      const clause = clauses.get(id) ?? { key, name, row, count: 0 };
      clause.count++;
      clauses.set(id, clause);
    }
    const [first, second] = [...byTense].map(([live, clauses]) => {
      const [only] = clauses.values();
      if (live && clauses.size === 1 && only.count === 1 && only.row.hasLiveLabel) {
        return lowerFirst(only.row.livePhrase);
      }
      return [...clauses.values()].map((c) => T.tn(sumKey(c.key, live), c.count, { name: c.name ?? "" })).join(", ");
    });
    if (first) {
      line.text = sentenceCase(second ? T.t("sum_parts", { first, second }) : first);
    } else {
      line.text = timed ? T.t("thought_for", { duration: T.duration(thoughtSecs) }) : T.t("thought");
    }
    return line;
  };

  // A row is cached per segment value, so the same rows mean the same line.
  const lineCache = new WeakMap();

  const lineFor = (steps) => {
    const rows = steps.map((s) => s.row);
    const hit = lineCache.get(rows[0]);
    if (hit && sameList(hit.rows, rows, identical)) return hit.line;
    const line = summarize(steps);
    lineCache.set(rows[0], { rows, line });
    return line;
  };

  // The working line's phrase: the last running entry's, or "" while thinking or between steps.
  const activityOf = (entries, servers, serversId, latest) => {
    for (let i = entries.length - 1; i >= 0; i--) {
      const { kind, seg } = entries[i];
      if (kind === "publish" ? artifactFor(seg, latest, latest).state === "running" : seg.status === "running") {
        return seg.type === "thinking" ? "" : `${rowFor(seg, servers, serversId).livePhrase}…`;
      }
    }
    return "";
  };

  const wakeSkipKey = (reason) => {
    const key = `setup_wake_${reason}`;
    return key in window.TranscriptLabels.defaults ? key : "setup_wake_egress_failed";
  };

  const SETUP_STEPS = {
    wake: ({ state, reason }, T) => ({
      label: T.t("setup_wake"),
      detail: state === "skipped" ? T.t(wakeSkipKey(reason)) : "",
    }),
    clone: ({ repos = [], ref }, T) =>
      repos.length === 1
        ? { label: T.t("setup_clone_one", { name: repos[0] }), detail: ref }
        : { label: T.tn("setup_clone", repos.length), detail: repos.join(", ") },
    connect: ({ count, missing = [] }, T) => ({
      label: T.tn("setup_connect", count),
      detail: missing.length ? T.t("setup_connect_missing", { names: missing.join(", ") }) : "",
      gap: missing.length === 1 ? T.t("setup_without_one", { name: missing[0] }) : T.tn("setup_without", missing.length),
    }),
    start: ({ env, state }, T) => {
      const gap = T.t("setup_without_docker");
      return { label: T.t("setup_start"), detail: state === "gap" ? gap : env, gap };
    },
    copy: (_step, T) => ({ label: T.t("setup_copy") }),
    update: ({ ref, result }, T) => ({
      label: ref ? T.t("setup_update", { branch: ref }) : T.t("setup_update_blank"),
      detail: result === "diverged" || result === "unreachable" ? T.t(`setup_update_${result}`) : "",
      gap: T.t("setup_not_updated", { branch: ref }),
    }),
    hooks: ({ missing = [] }, T) => ({
      label: T.t("setup_hooks"),
      detail: T.t("setup_hooks_missing", { names: missing.join(", ") }),
      gap:
        missing.length === 1
          ? T.t("setup_without_hooks_one", { name: missing[0] })
          : T.tn("setup_without_hooks", missing.length),
    }),
  };

  const setupStepOf = (step) => {
    const T = window.TranscriptLabels;
    const { label, detail, gap } = SETUP_STEPS[step.id](step, T);
    const timed = step.started_at && step.ended_at && step.state !== "skipped";
    return {
      id: step.id,
      state: step.state,
      stateName: T.t(`setup_state_${step.state}`),
      label,
      detail: detail || "",
      gap: step.state === "gap" ? gap : "",
      startedAt: step.state === "running" ? step.started_at : 0,
      time: timed ? T.duration(T.wholeSeconds(step.started_at, step.ended_at)) : "",
    };
  };

  const buildSetupView = (listing) => {
    const T = window.TranscriptLabels;
    const steps = listing.steps.filter((step) => Object.hasOwn(SETUP_STEPS, step.id)).map(setupStepOf);
    const hooksOff = listing.steps.find((step) => step.id === "hooks")?.missing?.length ?? 0;
    const view = { outcome: listing.outcome, steps, hooksOff, gap: "", label: "", spoken: T.t("setup_say_preparing") };
    if (listing.outcome === "ready") {
      const seconds = T.wholeSeconds(listing.started_at, listing.ended_at);
      view.label = T.t("setup_ready", { duration: T.duration(seconds) });
      view.gap = steps.map((step) => step.gap).filter(Boolean).join(" · ");
      view.spoken = [seconds < 60 ? T.tn("setup_say_ready", seconds) : view.label, view.gap].filter(Boolean).join(", ");
    } else if (listing.outcome) {
      const failed = steps.find((step) => step.state === "failed");
      view.label = T.t(`setup_${listing.outcome}`);
      view.spoken = failed ? T.t("setup_say_failed", { step: failed.label }) : view.label;
    }
    return view;
  };

  // Cached by listing: a page replaces one whole, never changes it in place.
  window.setupView = memoByObject([], buildSetupView);

  // An ended listing outranks those that led to it, whichever of the run's turns holds it; one that never ended says
  // nothing once the run got past its setup.
  const setupFor = (run, streaming, started) => {
    const listings = [...run.turns.map(({ turn }) => turn), ...run.statuses].map(({ setup }) => setup).filter(Boolean);
    const ended = listings.findLast(({ outcome }) => outcome);
    const preparing = streaming && !started && !ended;
    const listing = ended ?? (preparing ? listings.at(-1) : null);
    return { preparing, setup: listing ? window.setupView(listing) : null };
  };

  const turnKey = (turn, ti) => turn.id || `@${ti}`;

  const answered = (run) => run.turns.some(({ turn }) => turn.role === "assistant" && turn.segments?.length);

  const splitRuns = (turns) => {
    const runs = [];
    let run = null;
    const open = (turn, ti) => {
      run = {
        first: turn,
        firstIndex: ti,
        anchor: turn.role === "user" ? turn : null,
        runId: turn.run_id || null,
        turns: [],
        statuses: [],
        event: null,
      };
      runs.push(run);
    };
    turns.forEach((turn, ti) => {
      // Something the session remembered between runs is a block of its own, and the turn after it opens another.
      if (turn.role === "inbox_event") {
        open(turn, ti);
        run.event = turn;
        run = null;
        return;
      }
      // A run without a prompt starts at its first turn, which carries its run_id (a failed one's is its marker).
      const opens = !run || turn.role === "user" || (turn.run_id && run.runId && turn.run_id !== run.runId);
      // A stop its owner asked for leaves the answer where it stopped, with no marker under it.
      if (turn.role === "run_status" && turn.silent && !opens && answered(run)) return;
      if (opens) open(turn, ti);
      if (turn.role === "run_status") run.statuses.push(turn);
      else run.turns.push({ turn, ti });
    });
    return runs;
  };

  const shallowSame = (a, b) => {
    if (a === b) return true;
    if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
    const keys = Object.keys(b);
    return keys.length === Object.keys(a).length && keys.every((k) => a[k] === b[k]);
  };

  const sameList = (a, b, same) => a.length === b.length && a.every((x, i) => same(x, b[i]));
  const identical = (a, b) => a === b;

  // Fields holding objects rebuilt on every derive; everything else must be the same value or object.
  const NESTED = {
    line: shallowSame,
    steps: (a, b) => sameList(a, b, shallowSame),
    items: (a, b) => sameList(a, b, shallowSame),
  };

  const sameItem = (a, b) => {
    const keys = Object.keys(b);
    if (keys.length !== Object.keys(a).length) return false;
    return keys.every((k) => a[k] === b[k] || (Object.hasOwn(NESTED, k) && NESTED[k](a[k], b[k])));
  };

  // A changed group keeps its unchanged steps' objects, so their open bodies are not rebuilt.
  const reuseSteps = (prevSteps, steps) => {
    const byKey = new Map(prevSteps.map((step) => [step.key, step]));
    return steps.map((step) => {
      const old = byKey.get(step.key);
      return old && shallowSame(old, step) ? old : step;
    });
  };

  const reuseBlock = (prev, block) => {
    const prevItems = new Map(
      [...prev.items, ...prev.endingText, ...prev.cards, ...prev.endingTail].map((item) => [item.key, item]),
    );
    const keep = (list, prevList) => {
      const next = list.map((item) => {
        const old = prevItems.get(item.key);
        if (!old) return item;
        if (sameItem(old, item)) return old;
        return old.steps && item.steps ? { ...item, steps: reuseSteps(old.steps, item.steps) } : item;
      });
      return sameList(next, prevList, identical) ? prevList : next;
    };
    const next = {
      ...block,
      stats: shallowSame(prev.stats, block.stats) ? prev.stats : block.stats,
      items: keep(block.items, prev.items),
      endingText: keep(block.endingText, prev.endingText),
      cards: keep(block.cards, prev.cards),
      endingTail: keep(block.endingTail, prev.endingTail),
      statuses: sameList(block.statuses, prev.statuses, identical) ? prev.statuses : block.statuses,
    };
    return shallowSame(prev, next) ? prev : next;
  };

  // An unchanged block or item keeps its previous object, so x-for leaves its scope (and x-html bodies) alone.
  const reuse = (blocks, previous) => {
    if (!previous?.length) return blocks;
    const prevBlocks = new Map(previous.map((block) => [block.key, block]));
    const next = blocks.map((block) => {
      const prev = prevBlocks.get(block.key);
      return prev ? reuseBlock(prev, block) : block;
    });
    return sameList(next, previous, identical) ? previous : next;
  };

  window.buildRunBlocks = (turns, opts = {}) => {
    const servers = { mcpRows: opts.mcpRows ?? [] };
    const serversId = rowsIdOf(servers.mcpRows);
    const latest = opts.latestArtifactsById;
    const used = new Set();
    const claim = (base) => {
      let key = base;
      for (let n = 2; used.has(key); n++) key = `${base}~${n}`;
      used.add(key);
      return key;
    };

    const runs = splitRuns(turns);
    const lastRun = runs.findLastIndex((run) => !run.event);

    const blocks = runs.map((run, ri) => {
      const key = claim(
        run.event?.id || run.anchor?.id || run.anchor?.run_id || `head-${turnKey(run.first, run.firstIndex)}`,
      );

      const entries = [];
      const stepRows = [];
      let lastStep = -1;
      for (const { turn, ti } of run.turns) {
        if (turn.role === "user") continue;
        const tk = turnKey(turn, ti);
        (turn.segments || []).forEach((seg, si) => {
          const kind = kindOf(seg);
          if (!kind) return;
          const entry = { kind, seg, turn, ti, at: `${tk}-${si}`, ref: seg.id || `${tk}-${si}`, row: null };
          if (kind === "step") {
            entry.row = rowFor(seg, servers, serversId);
            stepRows.push(entry.row);
            lastStep = entries.length;
          }
          entries.push(entry);
        });
      }

      const stats = { steps: stepRows.length, ...tally(stepRows) };
      const streaming = run.turns.some(({ turn }) => turn.streaming);
      const live = streaming || (ri === lastRun && Boolean(opts.inFlight));
      const folded = !live && stats.steps > 0;
      const foldEnd = folded ? lastStep + 1 : entries.length;

      const itemOf = (e) => {
        if (e.kind === "text") return { kind: "text", key: claim(`t-${e.at}`), seg: e.seg };
        if (e.kind === "question") {
          const row = rowFor(e.seg, servers, serversId);
          return { kind: "question", key: claim(`q-${e.ref}`), seg: e.seg, turnIndex: e.ti, row };
        }
        if (e.kind === "delegated" && !folded) return delegatedCard(e);
        return { kind: "special", key: claim(`x-${e.ref}`), seg: e.seg, row: rowFor(e.seg, servers, serversId) };
      };
      const delegatedCard = (e) => {
        const { legs, goal, error } = delegatedFor(e.seg);
        return { kind: "delegated", key: claim(`d-${e.ref}`), seg: e.seg, legs, goal, error };
      };

      const items = [];
      let pending = [];
      const flush = () => {
        if (pending.length === 1) {
          items.push({ kind: "step", ...pending[0] });
        } else if (pending.length > 1) {
          items.push({ kind: "group", key: claim(`g-${pending[0].key}`), steps: pending, line: lineFor(pending) });
        }
        pending = [];
      };
      for (const e of entries.slice(0, foldEnd)) {
        if (e.kind === "step") {
          pending.push({ key: claim(`s-${e.ref}`), seg: e.seg, row: e.row });
          continue;
        }
        flush();
        if (e.kind === "publish" && !folded) {
          const artifact = artifactFor(e.seg, latest, latest);
          const last = items[items.length - 1];
          if (last?.kind !== "artifacts") {
            items.push({ kind: "artifacts", key: claim(`a-${e.ref}`), items: [artifact] });
          } else if (!artifact.id || !last.items.some((it) => it.id === artifact.id)) {
            last.items.push(artifact);
          }
        } else {
          items.push(itemOf(e));
        }
      }
      flush();

      // A folded run shows its closing text, then its cards, then the rest of its ending (a question, a special call).
      const endingText = [];
      const endingTail = [];
      const cards = [];
      if (folded) {
        // A publish or a delegate call after the last step shows only in the run's cards.
        const inTail = (e) => e.kind !== "publish" && e.kind !== "delegated";
        for (const item of entries.slice(foldEnd).filter(inTail).map(itemOf)) {
          (item.kind === "text" ? endingText : endingTail).push(item);
        }
        for (const e of entries) {
          if (e.kind === "delegated") cards.push(delegatedCard(e));
        }
        const published = [];
        const seen = new Set();
        for (const e of entries) {
          if (e.kind !== "publish") continue;
          const artifact = artifactFor(e.seg, latest, latest);
          if (artifact.id && seen.has(artifact.id)) continue;
          if (artifact.id) seen.add(artifact.id);
          published.push(artifact);
        }
        if (published.length) cards.push({ kind: "artifacts", key: claim(`c-${key}`), items: published });
        const shots = entries.flatMap((e) => (e.kind === "step" ? window.shownMedia(e.seg) : []));
        if (shots.length) cards.push({ kind: "screenshots", key: claim(`m-${key}`), items: shots });
      }

      const publish = run.turns.findLast(({ turn }) => turn.publish)?.turn.publish ?? NO_PUBLISH;
      // The run's publish results show above its question, before the run folds too.
      if (!folded && publish.length) {
        while (items.at(-1)?.kind === "question") endingTail.unshift(items.pop());
      }

      const lastText = entries.slice(folded ? foldEnd : 0).findLast((e) => e.kind === "text");
      return {
        key,
        anchor: run.anchor,
        event: run.event,
        runId: run.runId,
        live,
        folded,
        stats,
        startedAt: run.anchor?.started_at || null,
        endedAt: run.turns.at(-1)?.turn.received_at || null,
        items,
        endingText,
        cards,
        endingTail,
        statuses: run.statuses,
        lastTurn: run.turns.findLast(({ turn }) => turn.role === "assistant")?.turn ?? null,
        ...publishFor(publish),
        isLatest: ri === lastRun,
        // Copies only text the page shows: in a folded run, what follows its last step.
        copyTurn: !streaming && lastText ? lastText.turn : null,
        activity: live ? activityOf(entries, servers, serversId, latest) : "",
        ...setupFor(run, streaming, entries.length > 0 || run.turns.some(({ turn }) => turn.ready)),
      };
    });
    return reuse(blocks, opts.previous);
  };
})();
