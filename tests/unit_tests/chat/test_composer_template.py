"""Markup-level guards for the redesigned chat composer.

These assert the *anatomy* the composer is built around — one row of plug, text and
buttons, the progress drawer tucked behind it, everything else behind a sheet — and that
the surfaces it replaced are really gone. They deliberately
don't assert on the Alpine-only branches (both the locked and the live model label ship
in the HTML; which one shows is a client-side decision).
"""

from __future__ import annotations

import json
import re

import pytest
from bs4 import BeautifulSoup
from skills.models import DisabledBuiltinSkill

from tests.unit_tests.chat.chat_pages import create_session, render_new_chat, render_thread
from tests.unit_tests.chat.chat_stream_driver import CHAT_STREAM_JS
from tests.unit_tests.htmltree import ElementStack
from tests.unit_tests.mcp_connectors.helpers import only_servers
from tests.unit_tests.plugins.helpers import install, skill
from tests.unit_tests.sessions.conftest import grant_read_access
from tests.unit_tests.test_picker_popovers import CONTAINER as POPOVER_CONTAINER
from tests.unit_tests.test_picker_popovers import INPUT_CSS, SURFACE_CONTAINERS, X_SHOW
from tests.unit_tests.test_template_comments import DAIV_DIR


@pytest.mark.django_db
def test_summary_strip_and_rail_are_gone(member_client, member_user):
    """Both duplicated what the composer now carries: the strip repeated repo/branch, the
    rail repeated todos and files. One anatomy at every width means neither survives."""
    hero = render_new_chat(member_client)
    thread = render_thread(member_client, create_session(member_user))

    for html in (hero, thread):
        assert "chat-summary" not in html
        assert "chat-rail" not in html


@pytest.mark.django_db
def test_a_thread_shows_repo_and_branch_in_its_details_not_the_dock(member_client, member_user):
    """The session page's details panel carries them, so a second copy in the dock would only repeat it."""
    html = render_thread(member_client, create_session(member_user))

    assert 'class="chat-context"' not in html
    start = html.index('data-testid="session-details"')
    details = html[start : html.index("</aside>", start)]
    assert 'x-for="(row, index) in repositoryRows"' in details
    assert 'x-text="row.repo_id"' in details
    assert 'x-text="row.ref"' in details


@pytest.mark.django_db
def test_send_is_icon_only(member_client, member_user):
    """Icon-only Send is what buys the width the model label needs; the old labelled
    button class must not survive alongside it."""
    html = render_thread(member_client, create_session(member_user))

    assert "composer-send" in html
    assert "icons/arrow-up.svg" in html
    assert "chat-composer__btn" not in html


@pytest.mark.django_db
def test_a_new_session_can_send_as_a_hand_off(member_client, member_user):
    """The hand-off bolt and placeholder ship only where there is no session yet; which shows is Alpine's call."""
    hero = render_new_chat(member_client)
    thread = render_thread(member_client, create_session(member_user))

    def send(html: str) -> str:
        return str(BeautifulSoup(html, "html.parser").select_one('button.composer-send[type="submit"]'))

    assert "icons/bolt.svg" in send(hero) and "Describe the task to hand off…" in hero
    assert "icons/bolt.svg" not in send(thread) and "Describe the task to hand off…" not in thread


@pytest.mark.django_db
def test_composer_rests_at_one_row(member_client, member_user):
    """A fixed second row put the action row a dead line below the text; the box's height
    is its content now (`field-sizing` in input.css, `autosize()` where that's missing)."""
    html = render_thread(member_client, create_session(member_user))

    assert 'rows="1"' in html


CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
TEXTAREA_RULE = re.compile(r"\.chat-composer__textarea\s*\{([^}]*)\}")
VERTICAL_PADDING = re.compile(r"padding-(?:top|bottom|block)\b")
PADDING = re.compile(r"\bpadding\s*:\s*([^;!]+)")


def test_the_prompt_keeps_its_vertical_spacing_out_of_its_padding():
    """WebKit sizes an empty `field-sizing: content` textarea to its placeholder without the
    box's own padding, so vertical padding on the prompt cuts off its wrapped last line on iOS."""
    rule = TEXTAREA_RULE.search(CSS_COMMENT.sub("", INPUT_CSS.read_text(encoding="utf-8")))
    assert rule, "no .chat-composer__textarea rule — is this test still looking?"

    padding = PADDING.search(rule.group(1))
    assert padding, "the prompt's padding declaration moved — is this test still looking?"
    assert padding.group(1).split()[0] in {"0", "0px"}
    assert not VERTICAL_PADDING.search(rule.group(1))


@pytest.mark.django_db
def test_progress_lives_in_a_drawer_not_a_sheet(member_client, member_user):
    html = render_thread(member_client, create_session(member_user))

    assert 'class="progress-drawer"' in html
    assert "composer-sheet--progress" not in html
    assert "composer-trigger--pill" not in html


@pytest.mark.django_db
def test_there_is_no_tools_trigger_when_there_is_nothing_to_switch(member_client):
    only_servers()

    assert 'class="composer-trigger"' not in render_new_chat(member_client)


@pytest.mark.django_db
def test_the_tools_menu_opens_straight_onto_plugins_and_servers(member_client, member_user):
    only_servers(("sentry", "active"), ("grafana", "on-demand"))
    install(member_user, {"skills/go/SKILL.md": skill()}, name="devkit")

    page = BeautifulSoup(render_thread(member_client, create_session(member_user)), "html.parser")

    menu = page.select_one(".chat-composer__tools .tools-menu")
    assert [name.get_text(strip=True) for name in menu.select(".tools-menu__name")] == [
        "devkitPersonal",
        "sentry",
        "grafana",
    ]
    assert menu.select_one("#tools-menu-subtitle span").string == "This session, from your next message"


@pytest.mark.django_db
def test_a_hand_off_says_the_choice_is_for_every_session_it_starts(member_client):
    only_servers(("sentry", "active"))

    subtitle = BeautifulSoup(render_new_chat(member_client), "html.parser").select_one("#tools-menu-subtitle")

    assert {span["x-show"]: span.string for span in subtitle.select("span")} == {
        "!(sendsHandOff)": "This session, from your next message",
        "sendsHandOff": "Every session this hand-off starts",
    }


@pytest.mark.django_db
def test_the_drawer_tucks_behind_the_composer_and_outside_its_form(member_client, member_user):
    """Before the form in the dock is what lets the composer paint over its lower edge; outside
    the form keeps it out of the controls that go inert while a turn runs, which is when it is read."""
    html = render_thread(member_client, create_session(member_user))

    assert html.index('class="chat-dock"') < html.index('class="progress-drawer"') < html.index('class="chat-composer"')


@pytest.mark.django_db
def test_an_archived_session_hides_the_drawer_with_the_composer(member_client, member_user):
    """One wrapper hides both, so nothing tucked against the composer outlives it."""
    html = render_thread(member_client, create_session(member_user))
    wrapper = html.rindex('x-show="!archived"', 0, html.index('class="progress-drawer"'))

    assert wrapper < html.index('class="chat-composer"')
    assert html.count('x-show="!archived"') == 1


@pytest.mark.django_db
def test_the_read_only_bar_takes_the_composer_s_place_below_the_drawer(member_client, member_user, admin_user):
    """The drawer still names the run's step for a viewer who can't answer; only the form gives way to the bar."""
    grant_read_access(member_user, "group/project")
    html = render_thread(member_client, create_session(admin_user))
    dock = BeautifulSoup(html, "html.parser").select_one(".chat-dock")

    wrapper = dock.select_one('[x-show="!archived"]')
    assert [child["class"][0] for child in wrapper.find_all(recursive=False)] == ["progress-drawer", "chat-archived"]
    assert dock.select_one(".chat-composer") is None


@pytest.mark.django_db
def test_the_new_chat_page_keeps_its_composer(member_client):
    soup = BeautifulSoup(render_new_chat(member_client), "html.parser")

    assert soup.select_one(".chat-composer") is not None
    assert soup.select_one('[data-testid="composer-read-only"], [data-testid="composer-runs-as-you"]') is None
    assert not soup.select_one('[x-show="!archived"]').has_attr("x-cloak")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("label", "shown_when"), [("Progress", "latestTodos.length"), ("Files changed", "filesTouched.length")]
)
def test_the_open_drawer_lists_only_what_the_run_has(member_client, member_user, label, shown_when):
    html = render_thread(member_client, create_session(member_user))
    drawer = html[html.index('class="progress-drawer"') :]
    heading = re.search(rf'composer-sheet__label">\s*{label}', drawer).start()
    section = re.findall(r"<section[^>]*>", drawer[:heading])[-1]

    assert X_SHOW.search(section)[1] == shown_when
    assert "Nothing planned yet." not in html
    assert "No files touched yet." not in html


@pytest.mark.django_db
def test_the_plug_and_the_buttons_flank_the_text(member_client, member_user):
    only_servers(("sentry", "active"))
    html = render_thread(member_client, create_session(member_user))
    composer = html[html.index('class="chat-composer"') :]

    plug = composer.index('class="composer-trigger"')
    text = composer.index('id="chat_prompt"')
    assert plug < text < composer.index('class="chat-composer__buttons"')


# Whole tag, so the assertion survives a reordering of the partial's attributes.
SCRIM_TAG = re.compile(r"<div[^>]*class=\"sheet-backdrop\"[^>]*>")


@pytest.mark.django_db
def test_the_composer_sheets_dim_the_transcript_behind_them(member_client):
    """Below 1100px the composer's sheets cover the transcript, so they dim it; the progress
    drawer opens in place on the same `sheet` state and leaves it undimmed. The pickers in the
    dock are `.picker-popover`s and covered template-side by
    `test_every_popover_dims_the_page_behind_its_sheet`; the composer's own sheets are not, and
    share the one scrim that `sheet` opens — so this is their only guard."""
    scrims = [X_SHOW.search(tag)[1] for tag in SCRIM_TAG.findall(render_new_chat(member_client))]

    expected = "sheet && sheet !== 'progress'"
    assert scrims.count(expected) == 1, f"expected exactly one scrim for the composer sheets, got {scrims}"


@pytest.mark.django_db
def test_model_label_is_locked_for_an_existing_thread(member_client, member_user, model_providers):
    """The API rejects a changed ``agent_model`` after the first turn."""
    session = create_session(member_user, agent_model="openrouter:z-ai/glm-5.2", agent_thinking_level="high")
    composer = BeautifulSoup(render_thread(member_client, session), "html.parser").select_one("form.chat-composer")

    (trigger,) = composer.select(".chat-composer__model [aria-disabled=true]")
    assert trigger.select_one(".model-label__name").get_text() == "glm-5.2"
    assert trigger["title"] == "Fixed for this session"
    assert composer.find_all(attrs={"data-picker": True}) == []


@pytest.mark.django_db
def test_a_new_session_s_picker_offers_the_viewer_s_recent_models(member_client, member_user, model_providers):
    create_session(member_user, agent_model="openrouter:z-ai/glm-5.2")
    composer = BeautifulSoup(render_new_chat(member_client), "html.parser").select_one("form.chat-composer")

    (picker,) = composer.find_all(attrs={"data-picker": True})
    assert json.loads(picker["data-picker"])["recent"] == ["openrouter:z-ai/glm-5.2"]
    assert picker["x-effect"] == "follow(agentRepos)"


@pytest.mark.django_db
def test_the_hero_greets_above_the_workspace_card(member_client):
    """What the first turn runs over is set in the Workspace card under the greeting, not in the composer."""
    html = render_new_chat(member_client)

    eyebrow = html.index('class="chat-hero__eyebrow"')
    title = html.index('class="chat-hero__title"')
    card = html.index('data-testid="workspace-card"')
    assert eyebrow < title < card < html.index('class="chat-dock"')


@pytest.mark.django_db
def test_progress_drawer_tints_the_line_counts(member_client, member_user):
    """``+x`` and ``−y`` are tinted wherever they appear — on the drawer's bar and on the
    Files changed group label — rather than rendered as one flat string."""
    html = render_thread(member_client, create_session(member_user))

    assert "diff-stat__plus" in html
    assert "diff-stat__minus" in html


@pytest.mark.django_db
def test_the_composer_sheets_host_no_floating_popover(member_client):
    """A bottom sheet clips what overflows it and has nothing below it for a popover to open into."""
    only_servers(("sentry", "active"))
    page = BeautifulSoup(render_new_chat(member_client), "html.parser")

    sheets = page.select(".chat-composer .composer-sheet")
    assert len(sheets) == 2
    assert not any(POPOVER_CONTAINER.search(str(sheet)) for sheet in sheets)


COMMAND_MENU = DAIV_DIR / "chat" / "templates" / "chat" / "_command_menu.html"


@pytest.mark.django_db
def test_composer_renders_the_command_autocomplete(member_client, member_user):
    """The "/" menu ships on both the empty hero state and an existing thread, seeded by
    the ``chat-slash-commands`` json_script; ``@mousedown.prevent`` is what keeps the
    textarea focused through a row click."""
    hero = render_new_chat(member_client)
    thread = render_thread(member_client, create_session(member_user))

    for html in (hero, thread):
        assert "composer-autocomplete" in html
        assert "chat-slash-commands" in html
        assert "slashMenuOpen" in html
        assert "@mousedown.prevent" in html


def test_autocomplete_is_not_a_picker_popover_or_sheet():
    """The menu spans the composer's own width, so the phone-overflow problem that forces
    trigger-anchored pickers into bottom sheets never applies — and a bottom sheet would
    cover the textarea being typed in."""
    source = COMMAND_MENU.read_text(encoding="utf-8")

    assert not POPOVER_CONTAINER.search(source)
    assert 'class="composer-sheet ' not in source
    assert "x-transition" not in source


@pytest.mark.django_db
def test_autocomplete_rows_are_options_the_textarea_drives(member_client):
    """Enter rewrites the field, so the field has to say what it is bound to. Rows are
    options rather than tab stops — Shift+Tab must not land inside the menu."""
    html = render_new_chat(member_client)

    assert 'role="listbox"' in html
    assert 'role="option"' in html
    assert 'aria-controls="chat-command-menu"' in html
    assert ':aria-activedescendant="slashMenuOpen ?' in html
    assert 'tabindex="-1"' in html


def test_autocomplete_never_steals_a_key_it_was_not_offered():
    """Two ways the menu could eat a keystroke meant for the draft: an IME committing a
    candidate with Enter, and a re-armed menu after the user dismissed it."""
    js = CHAT_STREAM_JS.read_text(encoding="utf-8")

    assert "e.isComposing" in js
    assert "if (this.slashToken === null) this.slashDismissed = false;" in js


def test_autocomplete_kind_badge_avoids_a_js_string_literal():
    """A translation carrying an apostrophe would close the literal an ``x-text`` ternary
    compiles, so the two words render as sibling elements instead."""
    source = COMMAND_MENU.read_text(encoding="utf-8")

    assert "? '{% translate" not in source


def test_autocomplete_announces_via_its_own_surface_group_slot():
    """One slot per surface: the menu must not share the sheets' close callback, or
    opening it would not dismiss an open sheet (and vice versa)."""
    js = CHAT_STREAM_JS.read_text(encoding="utf-8")

    assert "surfaceGroup.join(() => this.closeSheet())" in js
    assert "surfaceGroup.join(() => { this.slashDismissed = true; })" in js


@pytest.mark.django_db
def test_the_skip_link_lands_on_the_session_pages_own_main(member_client, member_user):
    """The session page replaces the shell's body block, `<main>` included."""
    page = BeautifulSoup(render_thread(member_client, create_session(member_user)), "html.parser")

    target = page.select_one("a.skip-link")["href"].removeprefix("#")
    assert [main.get("id") for main in page.select("main")] == [target]


TODOS_WRAPPER = re.compile(r"\.chat-todos \{([^}]*)\}")


@pytest.mark.django_db
def test_progress_drawer_mounts_its_todo_rows_in_the_sizing_wrapper(member_client, member_user):
    """`.chat-todo` carries no type or spacing of its own. Bare rows inherit the 16px body
    font — out of scale with every other line in the drawer — and sit flush, so a todo long
    enough to wrap is indistinguishable from two todos."""
    html = render_thread(member_client, create_session(member_user))
    drawer = html[html.index('class="progress-drawer"') :]

    assert drawer.index('class="chat-todos"') < drawer.index('class="chat-todo"')

    wrapper = TODOS_WRAPPER.search(INPUT_CSS.read_text(encoding="utf-8"))
    assert wrapper, ".chat-todos is gone — the rows it sizes are mounted in nothing"
    assert "font-size:" in wrapper.group(1), ".chat-todos no longer sizes the rows it wraps"
    assert "gap:" in wrapper.group(1), ".chat-todos no longer separates the rows it wraps"


# The composer's in-flight look is a list of controls rather than one `opacity` on the form,
# because a fade there is a stacking context and traps the sheets opened from the action row
# (`test_surface_stacking`). A list has the failure the single rule did not: a control added
# later simply never fades. So the roster is read back out of the stylesheet and checked
# against what the composer actually renders.
SENDING = re.compile(r"\.chat-composer--sending\s+\.([\w-]+)")
CONTROL_TAGS = frozenset({"button", "textarea", "input", "select"})
# Exempt by name so it stays a decision, not a gap: `context-meter` is the live reading
# itself; dimming it mid-turn hides it exactly when it moves.
# The prompt and Send/Stop stay live: a message sent mid-turn waits for the session's next run.
CRISP = frozenset({"context-meter", "chat-composer__textarea", "composer-send"})


def _is_invisible(classes: list[str], attrs: dict[str, str]) -> bool:
    """A hidden input or a screen-reader-only one paints nothing, so it can't go inert."""
    return attrs.get("type") == "hidden" or "sr-only" in classes


class _ComposerControls(ElementStack):
    """The class lists of every control the composer renders outside a floating surface.

    Controls inside a sheet or popover are excluded: those open *over* the composer and stay
    live while a turn runs.
    """

    def __init__(self):
        super().__init__()
        self.controls = []

    def visit(self, tag, classes, attrs):
        if tag not in CONTROL_TAGS or _is_invisible(classes, attrs):
            return
        if not self.within(lambda t, c: t == "form" and "chat-composer" in c):
            return
        if self.within(lambda t, c: bool(SURFACE_CONTAINERS.intersection(c))):
            return
        self.controls.append(classes)


@pytest.mark.django_db
def test_every_composer_control_goes_inert_while_a_turn_is_in_flight(member_client, member_user):
    """`.chat-composer--sending` names its controls one by one, so the composer is only as
    inert as that list is current. A control added to the action row and left off it reads
    as live mid-turn beside neighbours that have dimmed.
    """
    faded = {match.group(1) for match in SENDING.finditer(INPUT_CSS.read_text(encoding="utf-8"))}
    assert faded, "the composer no longer dims anything while sending — is this test still looking?"

    only_servers(("sentry", "active"))
    parser = _ComposerControls()
    parser.feed(render_thread(member_client, create_session(member_user)))
    assert parser.controls, "no composer controls found — is this test still looking?"

    missed = [
        " ".join(classes) or "<unclassed>" for classes in parser.controls if not (faded | CRISP).intersection(classes)
    ]
    assert not missed, "composer controls that never go inert while sending:\n" + "\n".join(missed)


@pytest.mark.django_db
def test_context_meter_trigger_and_sheet_render(member_client):
    """Before a thread exists the meter opens a composer sheet: ring trigger in the buttons
    cluster, panel on the same ``sheet`` state, seeds in json_scripts."""
    html = render_new_chat(member_client)

    assert 'class="context-meter"' in html
    assert "composer-sheet--context" in html
    assert "toggleSheet('context')" in html
    assert "chat-context-usage" in html
    assert "chat-session-spend" in html


@pytest.mark.django_db
def test_a_threads_context_meter_opens_the_details_panel(member_client, member_user):
    """A session page shows usage in its details panel, so the ring opens that instead of a sheet."""
    html = render_thread(member_client, create_session(member_user))

    assert 'class="context-meter"' in html
    assert "openDetails('context')" in html
    assert "composer-sheet--context" not in html


@pytest.mark.django_db
def test_context_meter_trigger_precedes_the_model_label(member_client, member_user):
    html = render_thread(member_client, create_session(member_user))
    buttons = html.index('class="chat-composer__buttons"')

    assert buttons < html.index('class="context-meter"') < html.index("model-label")


@pytest.mark.django_db
def test_a_session_page_leaves_the_environment_to_its_details(member_client, member_user):
    page = BeautifulSoup(render_thread(member_client, create_session(member_user)), "html.parser")

    assert "lockedEnvLabel" in str(page.select_one("[data-testid=session-details]"))
    assert "lockedEnvLabel" not in str(page.select_one("form.chat-composer"))


@pytest.mark.django_db
def test_a_new_chat_shows_its_locked_environment_with_its_usage(member_client):
    """A new chat's page has no session sidebar, and its Workspace card goes with the first message, so the context
    ring's sheet is then the only place the environment shows."""
    only_servers()
    sheet = BeautifulSoup(render_new_chat(member_client), "html.parser").select_one(".composer-sheet--context")

    assert sheet["aria-label"] == "Session"
    assert sheet.select_one(".composer-sheet__title").get_text(strip=True) == "Session"
    environment = sheet.select_one(".composer-sheet__env[aria-disabled=true]")
    assert environment.find_previous("h3").string == "Environment"
    assert environment.select_one("[x-text]")["x-text"] == "lockedEnvLabel"
    assert environment.select_one(".sr-only").string == "Locked for this conversation"
    assert environment.find("button") is None
    assert "daiv:env-changed" not in str(sheet)


@pytest.mark.django_db
def test_only_a_new_session_offers_starter_tasks_less_the_one_an_admin_turned_off(member_client, member_user):
    def tasks(html: str) -> list[str]:
        return [node.get_text(strip=True) for node in BeautifulSoup(html, "html.parser").select(".starter__task")]

    before = tasks(render_new_chat(member_client))
    DisabledBuiltinSkill.objects.create(name="code-review")

    assert before == ["Explain this repository", "Plan a change", "Fix a bug", "Review a merge request"]
    assert tasks(render_new_chat(member_client)) == before[:3]
    assert tasks(render_thread(member_client, create_session(member_user))) == []


@pytest.mark.django_db
def test_the_send_line_is_announced_from_the_start_and_opens_the_cards_picker(member_client):
    soup = BeautifulSoup(render_new_chat(member_client), "html.parser")

    line = soup.select_one('[data-testid="send-need"]')
    assert line["role"] == "status"
    assert all(child.name == "template" for child in line.find_all(recursive=False))
    assert soup.select_one('[data-testid="workspace-card"] [\\@daiv\\:open-repo-picker\\.window]')


@pytest.mark.django_db
def test_only_the_review_task_depends_on_how_many_repositories_a_hand_off_holds(member_client):
    soup = BeautifulSoup(render_new_chat(member_client), "html.parser")

    conditional = soup.select('.starter__task[x-show="offersOneRepositoryTasks"]')
    assert [node.get_text(strip=True) for node in conditional] == ["Review a merge request"]
