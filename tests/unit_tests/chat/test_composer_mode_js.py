from tests.unit_tests.chat.chat_stream_driver import run_chat_stream
from tests.unit_tests.jsdriver import requires_node

pytestmark = requires_node

TWO = [{"repo_id": "g/a", "ref": "main"}, {"repo_id": "g/b", "ref": ""}]
GLOBALS = "history: { replaceState: () => {} }, setTimeout,"

SETUP = """
const chat = registry.chat({
  endpoint: "/api/chat",
  batchEndpoint: "/api/chat/batches",
  sessionsUrl: "/dashboard/sessions/",
  csrfToken: "t",
  maxChatRepos: 5,
  maxHandoffRepos: 20,
  ...payload.config,
});
Object.assign(chat, { scrollToBottom: () => {}, autosize: () => {}, $nextTick: () => {}, _streamRun: async () => "x" });
const limits = () => dispatched.filter((e) => e.type === "daiv:workspace-limits").map((e) => e.detail);
const assigned = [];
sandbox.window.location.assign = (url) => assigned.push(url);
"""


def _run(script: str, payload: dict | None = None) -> dict:
    return run_chat_stream(script, payload or {}, extra_globals=GLOBALS)


def test_switching_mode_publishes_the_modes_limits():
    out = _run(
        SETUP
        + """
chat.setWorkspaceMode("handoff");
const cap = chat.workspaceCap;
chat.setWorkspaceMode("chat");
process.stdout.write(JSON.stringify({ limits: limits(), cap, back: chat.workspaceCap }));
"""
    )

    assert out["limits"] == [
        {"maxRepos": 20, "uniqueRepos": False, "showMain": False},
        {"maxRepos": 5, "uniqueRepos": True, "showMain": True},
    ]
    assert out["cap"] == 20
    assert out["back"] == 5


SWITCH_BACK = (
    SETUP
    + """
chat.setWorkspaceMode("handoff");
chat.applyRepoSelection(payload.repos);
const reason = chat.chatBlockedReason;
chat.setWorkspaceMode("chat");
process.stdout.write(JSON.stringify({ reason, mode: chat.workspaceMode, limits: limits().length }));
"""
)


def test_chat_is_refused_over_the_limit_with_how_many_to_remove():
    repos = [{"repo_id": f"g/r{i}", "ref": "main"} for i in range(8)]

    out = _run(SWITCH_BACK, {"repos": repos})

    assert out == {"reason": "A chat holds up to 5 repositories. Remove 3 to chat.", "mode": "handoff", "limits": 1}


def test_chat_is_refused_when_a_repository_is_listed_twice():
    repos = [{"repo_id": "g/a", "ref": "main"}, {"repo_id": "g/a", "ref": "dev"}]

    out = _run(SWITCH_BACK, {"repos": repos})

    assert out == {"reason": "g/a is listed twice. A chat holds each repository once.", "mode": "handoff", "limits": 1}


def test_a_list_that_fits_switches_back_to_chat():
    out = _run(SWITCH_BACK, {"repos": TWO})

    assert out == {"reason": "", "mode": "chat", "limits": 2}


SWITCH_TO_HAND_OFF = (
    SETUP
    + """
chat.applyRepoSelection(payload.repos);
const reason = chat.handoffBlockedReason;
chat.setWorkspaceMode("handoff");
process.stdout.write(JSON.stringify({ reason, mode: chat.workspaceMode, limits: limits().length }));
"""
)


def test_hand_off_is_refused_over_its_limit_with_how_many_to_remove():
    repos = [{"repo_id": f"g/r{i}", "ref": "main"} for i in range(5)]

    out = _run(SWITCH_TO_HAND_OFF, {"repos": repos, "config": {"maxHandoffRepos": 3}})

    assert out["reason"] == "A hand-off takes up to 3 repositories. Remove 2 to hand off."
    assert (out["mode"], out["limits"]) == ("chat", 0)


def test_a_chat_list_within_the_hand_off_limit_switches_to_hand_off():
    out = _run(SWITCH_TO_HAND_OFF, {"repos": TWO, "config": {"maxHandoffRepos": 3}})

    assert out == {"reason": "", "mode": "handoff", "limits": 1}


def test_a_hand_off_url_opens_the_composer_in_hand_off():
    out = _run(
        SETUP + "process.stdout.write(JSON.stringify({ mode: chat.workspaceMode, cap: chat.workspaceCap }));",
        {"config": {"workspaceMode": "handoff"}},
    )

    assert out == {"mode": "handoff", "cap": 20}


def test_hand_off_labels_the_auto_environment_per_repository():
    out = _run(
        SETUP
        + """
chat.autoEnvLabel = "Auto · python";
const chatLabel = chat.workspaceAutoEnvLabel;
chat.setWorkspaceMode("handoff");
process.stdout.write(JSON.stringify({ chat: chatLabel, handoff: chat.workspaceAutoEnvLabel }));
"""
    )

    assert out == {"chat": "Auto · python", "handoff": "Auto · per repository"}


def test_the_model_picker_follows_the_main_repository_in_a_chat_and_every_one_in_a_hand_off():
    out = _run(
        SETUP
        + """
chat.applyRepoSelection(payload.repos);
const chatRepos = chat.agentRepos;
chat.setWorkspaceMode("handoff");
process.stdout.write(JSON.stringify([chatRepos, chat.agentRepos]));
""",
        {"repos": TWO},
    )

    assert out == [TWO[:1], TWO]


HAND_OFF = (
    SETUP
    + """
const sent = [];
let release;
sandbox.fetch = (url, init) => {
  sent.push({ url, headers: init.headers, body: JSON.parse(init.body) });
  return new Promise((resolve) => {
    release = () => resolve({
      ok: payload.status < 400,
      status: payload.status,
      json: async () => payload.response,
      clone() { return this; },
    });
  });
};
chat.setWorkspaceMode("handoff");
chat.applyRepoSelection(payload.repos);
chat.applyAgentSelection({ model: "anthropic:claude-sonnet-5-5", thinking_level: "high" });
chat.selectedSandboxEnvId = payload.env || "";
if (payload.touchMcp) {
  chat.mcpCatalog = [{ name: "github", available: true, is_default: false }];
  chat.toggleMcp("github");
}
if (payload.touchPlugins) {
  chat.pluginCatalog = [{ name: "devkit", available: true, is_default: false }];
  chat.togglePlugin("devkit");
}
chat.draftMessage = "do it";
const first = chat.submit();
const busy = { handingOff: chat.handingOff, canSend: chat.canSend() };
const second = chat.submit();
release();
await Promise.all([first, second]);
process.stdout.write(JSON.stringify({
  sent, assigned, busy, thread: chat.thread, turns: chat.turns.length,
  error: chat.handOffError, draft: chat.draftMessage, handingOff: chat.handingOff,
}));
"""
)


def test_a_hand_off_posts_the_batch_and_opens_its_sessions():
    out = _run(HAND_OFF, {"repos": TWO, "env": "e-1", "status": 202, "response": {"batch_id": "b-1"}})

    assert len(out["sent"]) == 1
    request = out["sent"][0]
    assert request["url"] == "/api/chat/batches"
    assert request["headers"]["X-CSRFToken"] == "t"
    assert request["body"] == {
        "prompt": "do it",
        "repos": TWO,
        "agent_model": "anthropic:claude-sonnet-5-5",
        "agent_thinking_level": "high",
        "sandbox_environment_id": "e-1",
    }
    assert out["assigned"] == ["/dashboard/sessions/?batch=b-1"]
    assert out["thread"] is None
    assert out["turns"] == 0


def test_a_touched_tools_selection_is_sent_with_the_hand_off():
    out = _run(HAND_OFF, {"repos": TWO, "touchMcp": True, "status": 202, "response": {"batch_id": "b-1"}})

    assert out["sent"][0]["body"]["mcp_servers"] == {"github": True}
    assert "sandbox_environment_id" not in out["sent"][0]["body"]


def test_touched_plugin_switches_are_sent_with_the_hand_off():
    out = _run(HAND_OFF, {"repos": TWO, "touchPlugins": True, "status": 202, "response": {"batch_id": "b-1"}})

    body = out["sent"][0]["body"]
    assert body["plugins"] == {"devkit": True}
    assert "mcp_servers" not in body


def test_a_second_send_during_a_hand_off_is_ignored():
    out = _run(HAND_OFF, {"repos": TWO, "status": 202, "response": {"batch_id": "b-1"}})

    assert len(out["sent"]) == 1
    assert out["busy"] == {"handingOff": True, "canSend": False}


def test_a_refused_hand_off_keeps_the_prompt_and_shows_the_error():
    out = _run(HAND_OFF, {"repos": TWO, "status": 400, "response": {"detail": "nope"}})

    assert out["error"] == "nope"
    assert out["draft"] == "do it"
    assert out["handingOff"] is False
    assert out["assigned"] == []


def test_an_inaccessible_repository_shows_the_servers_reason():
    out = _run(
        HAND_OFF, {"repos": TWO, "status": 404, "response": {"detail": "Repository not found or not accessible."}}
    )

    assert out["error"] == "Repository not found or not accessible."


def test_a_chat_first_turn_is_unchanged():
    out = _run(
        SETUP
        + """
const urls = [];
sandbox.fetch = async (url) => {
  urls.push(url);
  return { ok: false, status: 400, json: async () => ({ detail: "no" }), clone() { return this; } };
};
chat.applyRepoSelection(payload.repos);
await chat.submit("hi").catch(() => {});
process.stdout.write(JSON.stringify({ urls, thread: !!chat.thread }));
""",
        {"repos": TWO},
    )

    assert out == {"urls": ["/api/chat"], "thread": True}


def test_a_hand_off_after_a_refused_first_chat_turn_posts_the_batch():
    out = _run(
        SETUP
        + """
Object.assign(chat, { _pushRunStatus: () => {}, _finishTurn: () => { chat.streaming = false; } });
const urls = [];
sandbox.fetch = async (url) => {
  urls.push(url);
  const ok = url.endsWith("/batches");
  return { ok, status: ok ? 202 : 400, json: async () => (ok ? { batch_id: "b-1" } : { detail: "no" }),
           clone() { return this; } };
};
chat.applyRepoSelection(payload.repos);
await chat.submit("hi");
const refused = chat.firstTurnRefused;
chat.setWorkspaceMode("handoff");
await chat.submit("hi again");
process.stdout.write(JSON.stringify({ urls, refused, assigned }));
""",
        {"repos": TWO},
    )

    assert out == {
        "urls": ["/api/chat", "/api/chat/batches"],
        "refused": True,
        "assigned": ["/dashboard/sessions/?batch=b-1"],
    }


def test_the_limit_reasons_write_their_numbers_in_the_pages_number_format():
    repos = [{"repo_id": f"g/r{i}", "ref": "main"} for i in range(2500)]
    script = (
        SETUP
        + """
chat.applyRepoSelection(payload.repos);
process.stdout.write(JSON.stringify([chat.chatBlockedReason, chat.handoffBlockedReason]));
"""
    )

    out = _run(script, {"repos": repos, "config": {"maxChatRepos": 1000, "maxHandoffRepos": 1000}})

    assert out == [
        "A chat holds up to 1,000 repositories. Remove 1,500 to chat.",
        "A hand-off takes up to 1,000 repositories. Remove 1,500 to hand off.",
    ]
