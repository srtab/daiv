"""When a new session offers its starter tasks, and says that sending needs a repository, in the real chat component."""

from __future__ import annotations

from tests.unit_tests.chat.test_unsent_message_js import _run
from tests.unit_tests.jsdriver import requires_node

pytestmark = requires_node

WATCH = """
const shows = (chat) => chat.offersStarterTasks;
const chat = open();
"""


def test_the_tasks_show_only_while_the_box_is_empty():
    out = _run(
        WATCH
        + """
const seen = [shows(chat)];
for (const text of ["/", "", " ", ""]) { chat.draftMessage = text; seen.push(shows(chat)); }
return seen;
"""
    )

    assert out == [True, False, True, False, True]


def test_text_back_after_a_reload_hides_the_tasks():
    assert _run(WATCH + 'chat.draftMessage = "half a thought"; return shows(open());') is False


def test_the_first_message_never_brings_the_tasks_back():
    out = _run(
        WATCH
        + """
chat.draftMessage = "hello";
const sent = chat.submit();
await tick();
const waiting = [chat.draftMessage, shows(chat)];
await answer(200);
await sent;
return { waiting, accepted: [chat.draftMessage, shows(chat)], left: left.length };
"""
    )

    assert out == {"waiting": ["", False], "accepted": ["", False], "left": 1}


def test_a_refused_first_message_hides_the_tasks_until_the_box_is_emptied():
    out = _run(
        WATCH
        + """
chat.draftMessage = "hello";
const sent = chat.submit();
await tick();
await answer(400);
await sent;
const refused = [chat.draftMessage, shows(chat)];
chat.draftMessage = "";
return { refused, emptied: shows(chat) };
"""
    )

    assert out == {"refused": ["hello", False], "emptied": True}


def test_an_accepted_hand_off_leaves_the_tasks_hidden_while_the_page_goes():
    out = _run(
        WATCH
        + """
chat.setWorkspaceMode("handoff");
chat.draftMessage = "hello";
const sent = chat.submit();
await tick();
await answer(200, { batch_id: "b" });
await sent;
return { text: chat.draftMessage, shown: shows(chat), left };
"""
    )

    assert out == {"text": "", "shown": False, "left": ["/sessions/?batch=b"]}


def test_a_hand_offs_page_the_browser_kept_works_again_on_the_way_back():
    out = _run(
        WATCH
        + """
chat.setWorkspaceMode("handoff");
chat.draftMessage = "hello";
const sent = chat.submit();
await tick();
await answer(200, { batch_id: "b" });
await sent;
chat.onPageShow({ persisted: true });
return { shown: shows(chat), sends: chat.canSend("again") };
"""
    )

    assert out == {"shown": True, "sends": True}


def test_enter_held_since_it_picked_a_task_does_not_send():
    out = _run(
        WATCH
        + """
const asked = [];
const enter = (repeat) => chat.onPromptKeydown({
  key: "Enter", repeat, preventDefault() {}, target: { form: { requestSubmit: () => asked.push(repeat) } },
});
chat.draftMessage = "Explain how this repository is structured and where to start reading.";
enter(true);
enter(false);
return asked;
"""
    )

    assert out == [False]


def test_a_reload_that_finds_the_message_sent_goes_on_without_the_tasks():
    out = _run(
        WATCH
        + """
chat.draftMessage = "hello";
chat.submit();
await tick();
const { id, threadId } = lastSent();
taken[id] = {};
navigation = "reload";
const again = open();
await tick();
return { text: again.draftMessage, shown: shows(again), left: left.length === 1 && left[0].includes(threadId) };
"""
    )

    assert out == {"text": "", "shown": False, "left": True}


def test_sending_again_a_message_that_had_arrived_goes_on_without_the_tasks():
    out = _run(
        WATCH
        + """
chat.draftMessage = "hello";
const sent = chat.submit();
await tick();
const { id } = lastSent();
taken = null;
await answer(0);
await sent;
const again = open();
await tick();
taken = { [id]: {} };
await again.submit();
return { text: again.draftMessage, shown: shows(again), left: left.length };
"""
    )

    assert out == {"text": "", "shown": False, "left": 1}


def test_the_page_asks_for_a_repository_only_when_there_is_text_to_send():
    out = _run(
        WATCH
        + """
const repo = [{ repo_id: "r", ref: "main" }];
chat.applyRepoSelection([]);
const seen = [chat.needsRepository];
chat.draftMessage = "hello"; seen.push(chat.needsRepository);
chat.applyRepoSelection(repo); seen.push(chat.needsRepository);
chat.applyRepoSelection([]); seen.push(chat.needsRepository);
return seen;
"""
    )

    assert out == [False, True, False, True]


def test_the_review_task_is_left_out_while_a_hand_off_holds_several_repositories():
    out = _run(
        WATCH
        + """
const [one, two] = [[{ repo_id: "a", ref: "main" }], [{ repo_id: "a", ref: "main" }, { repo_id: "b", ref: "main" }]];
chat.applyRepoSelection(two);
const seen = [chat.offersOneRepositoryTasks];
chat.setWorkspaceMode("handoff"); seen.push(chat.offersOneRepositoryTasks);
chat.applyRepoSelection(one); seen.push(chat.offersOneRepositoryTasks);
return seen;
"""
    )

    assert out == [True, False, True]


PICK = """
const box = { value: "", focus() { this.focused = true; }, setSelectionRange(...range) { this.range = range; } };
chat.$refs = { prompt: box };
"""


def test_picking_a_task_fills_the_box_and_sends_nothing():
    out = _run(
        WATCH
        + PICK
        + """
chat.$nextTick = () => {};
chat.fillPrompt("What happens: ", "\\nWhat should happen: ");
const { range, focused, value } = box;
return { text: chat.draftMessage, value, range, focused, posted: posted.length, menu: chat.slashMenuOpen };
"""
    )

    assert out == {
        "text": "What happens: \nWhat should happen: ",
        "value": "What happens: \nWhat should happen: ",
        "range": [14, 14],
        "focused": True,
        "posted": 0,
        "menu": False,
    }


def _focus_after_the_picker_closes(repos: str, focused: str) -> str:
    return _run(
        WATCH
        + f"""
const went = [];
chat.$refs = {{
  prompt: {{ focus: () => went.push("box") }},
  sendNeed: {{ querySelector: () => ({{ focus: () => went.push("button") }}) }},
}};
const body = {{}};
sandbox.document.body = body;
sandbox.document.activeElement = {focused};
chat.addRepository();
chat.applyRepoSelection({repos});
dispatched.find((event) => event.type === "daiv:open-repo-picker").detail.onClose();
return went;
"""
    )


def test_focus_goes_where_the_person_left_off_once_the_picker_closes():
    chosen, in_picker = '[{ repo_id: "r", ref: "main" }]', "{ closest: () => ({}) }"

    assert _focus_after_the_picker_closes(chosen, in_picker) == ["box"]
    assert _focus_after_the_picker_closes("[]", in_picker) == ["button"]
    assert _focus_after_the_picker_closes("[]", "body") == ["button"]


def test_focus_stays_on_a_control_the_person_moved_to():
    assert _focus_after_the_picker_closes("[]", "{ closest: () => null }") == []
