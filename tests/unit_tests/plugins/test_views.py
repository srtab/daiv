from __future__ import annotations

from django.contrib.messages import get_messages
from django.urls import reverse

import pytest
from bs4 import BeautifulSoup
from plugins.models import Plugin, PluginScope
from plugins.platform import RecordedRepository
from plugins.reasons import Code, Reason
from plugins.services import Fetch, FetchStatus
from plugins.sources import ArchiveSource, GitSource

from codebase.conf import settings as codebase_settings
from tests.unit_tests.plugins.helpers import (
    COMMIT,
    FULL_PLUGIN,
    install,
    install_for_everyone,
    plugin_json,
    read,
    skill,
    soup,
    text,
)

pytestmark = pytest.mark.django_db

SOURCE = GitSource(url="https://example.com/owner/repo.git", ref="main", subdirectory="plugins/x")
ARCHIVE = ArchiveSource(url="https://example.com/p.tar.gz?token=x&y=1", sha256="ab" * 32)
RECORDED = RecordedRepository("gitlab", "7", "group/repo")
REGION = {"type": "string", "title": "Region", "description": "Where it runs", "required": True}
TOKEN = {"type": "string", "title": "API token", "description": "Signs in", "sensitive": True}
WITH_OPTIONS = plugin_json(userConfig={"region": REGION, "token": TOKEN}) | {"commands/a.md": skill()}
LIST = reverse("plugins:list")
INSTALL = reverse("plugins:install")
REPOSITORY = "[data-testid=plugin-repository]"


def filled_in(page) -> dict[str, str]:
    """What the source form holds, without its empty fields."""
    kind = page.select_one("input[name=kind][checked]")["value"]
    return {"kind": kind} | {field["name"]: field["value"] for field in page.select("fieldset input") if field["value"]}


def reviewed(user, files=FULL_PLUGIN, source=SOURCE, repository=None, scope=PluginScope.USER) -> Fetch:
    """A fetch that finished with a review of ``files``."""
    fetch = Fetch.start(user.pk, source, scope)
    fetch.finish(
        FetchStatus.REVIEWED,
        commit=getattr(source, "sha256", COMMIT),
        manifest=read(files).as_dict(),
        repository=repository and repository.as_dict(),
        token="signed",  # noqa: S106
    )
    return fetch


def review_page(client, user, files=FULL_PLUGIN, **kwargs) -> BeautifulSoup:
    return soup(client.get(reverse("plugins:review", args=[reviewed(user, files, **kwargs).id])))


@pytest.mark.parametrize("name", ["list", "install"])
def test_asks_a_visitor_to_sign_in(client, name):
    assert client.get(reverse(f"plugins:{name}")).status_code == 302


class TestList:
    def test_offers_to_install_the_first_plugin(self, member_client):
        page = soup(member_client.get(LIST))
        empty = page.select_one(".empty-state")
        assert text(empty) == "No plugins yet Install one from a git repository or an archive. Install plugin"
        assert empty.select_one("a")["href"] == INSTALL

    def rows(self, client, **params) -> list[str]:
        """Each row's name, owner and state."""
        cells = (".schedule-row__name", ".mcp-row__owner .truncate", ".mcp-row__state")
        page = soup(client.get(LIST, params))
        return [" | ".join(text(row.select_one(cell)) for cell in cells) for row in page.select(".mcp-row")]

    def test_a_member_sees_the_global_plugins_and_their_own(self, member_client, member_user, admin_user):
        install_for_everyone(admin_user, plugin_json(name="shared"))
        install(member_user, plugin_json(name="own"))
        install(admin_user, plugin_json(name="other"))
        assert self.rows(member_client) == ["own | You | Active", "shared | Global | Active"]
        assert self.rows(member_client, owner=admin_user.pk) == ["own | You | Active", "shared | Global | Active"]
        assert soup(member_client.get(LIST)).select_one(".owner-picker") is None

    def test_an_admin_sees_every_plugin_and_filters_by_owner(self, admin_client, admin_user, member_user):
        member_user.name = "Maria"
        member_user.save()
        install_for_everyone(admin_user, plugin_json(name="shared"))
        install(member_user, plugin_json(name="hers"))
        install(admin_user, plugin_json(name="own"))
        assert self.rows(admin_client) == ["hers | Maria | Active", "own | You | Active", "shared | Global | Active"]
        assert self.rows(admin_client, owner=member_user.pk) == ["hers | Maria | Active"]
        assert self.rows(admin_client, owner="me") == ["own | You | Active"]
        assert "Maria 1 personal plugin" in text(soup(admin_client.get(LIST)).select_one(".owner-picker"))

    def test_an_owner_without_plugins_leaves_the_filter(self, admin_client, admin_user, member_user):
        install(admin_user)
        page = soup(admin_client.get(LIST, {"owner": member_user.pk}))
        assert text(page.select_one(".empty-state")) == "No plugins match Clear filters"
        assert page.select_one(".owner-picker")

    def test_only_its_owner_reads_that_a_plugin_is_shadowed(self, member_client, admin_client, member_user, admin_user):
        install(member_user)
        install_for_everyone(admin_user)
        member_user.name = "Maria"
        member_user.save()
        assert self.rows(member_client) == ["hookify | Global | Active", "hookify | You | Shadowed by global hookify"]
        assert self.rows(admin_client) == ["hookify | Global | Active", "hookify | Maria | Active"]

    def test_only_an_owners_row_has_a_menu(self, member_client, admin_client, member_user, admin_user):
        install(member_user, plugin_json(name="hers"))
        install_for_everyone(admin_user, plugin_json(name="shared"))
        for client, name in ((member_client, "hers"), (admin_client, "shared")):
            page = soup(client.get(LIST))
            menus = [row.select_one(".schedule-row__name").string for row in page.select(".mcp-row:has(button)")]
            assert menus == [name]
            assert len(page.select("main dialog.confirm-dialog")) == 1

    def test_counts_every_page(self, member_client, member_user):
        for number in range(21):
            install(member_user, plugin_json(name=f"p{number:02}"))
        assert self.rows(member_client, page=2) == ["p20 | You | Active"]
        assert text(soup(member_client.get(LIST)).select_one(".list-summary")) == "21 plugins 21 active"

    def test_a_row_says_what_the_plugin_is(self, member_client, member_user):
        plugin = install(member_user, subdirectory="plugins/x")
        [row] = soup(member_client.get(LIST)).select(".mcp-row")
        assert row.select_one(".schedule-row__link")["href"] == reverse("plugins:detail", args=[plugin.pk])
        assert text(row.select_one(".schedule-row__main")) == "hookify 1.2.0 · github.com/owner/repo/plugins/x"
        assert text(row.select_one(".mcp-row__tools")) == "13 parts"

    def test_the_summary_counts_every_row_by_status_a_shadowed_one_too(self, member_client, member_user, admin_user):
        install(member_user, plugin_json(name="hidden"))
        install_for_everyone(admin_user, plugin_json(name="hidden"))
        install(member_user, plugin_json(name="second"))
        install(member_user, plugin_json(name="picked"), status="on-demand")
        install(member_user, plugin_json(name="off"), status="disabled")
        install(admin_user, plugin_json(name="unseen"))

        summary = soup(member_client.get(LIST)).select_one(".list-summary")

        assert text(summary) == "5 plugins 3 active 1 on-demand 1 disabled"
        assert self.rows(member_client) == [
            "hidden | Global | Active",
            "hidden | You | Shadowed by global hidden",
            "off | You | Disabled",
            "picked | You | On-demand",
            "second | You | Active",
        ]

    def test_only_its_owner_reads_that_a_plugin_needs_a_value(self, member_client, admin_client, member_user):
        member_user.name = "Maria"
        member_user.save()
        install(member_user, WITH_OPTIONS)
        install(member_user, plugin_json(name="ready"))

        assert self.rows(member_client) == ["hookify | You | Needs a value", "ready | You | Active"]
        assert self.rows(admin_client) == ["hookify | Maria | Active", "ready | Maria | Active"]
        summaries = [
            text(soup(client.get(LIST)).select_one(".list-summary")) for client in (member_client, admin_client)
        ]
        assert summaries == ["2 plugins 1 active 1 needs attention", "2 plugins 2 active"]

    def test_a_shadowed_plugin_reads_shadowed_before_it_needs_a_value(self, member_client, member_user, admin_user):
        install(member_user, WITH_OPTIONS)
        install_for_everyone(admin_user)
        assert "hookify | You | Shadowed by global hookify" in self.rows(member_client)
        assert "attention" not in text(soup(member_client.get(LIST)).select_one(".list-summary"))

    def test_a_row_sets_the_status_and_comes_back_to_its_page(self, member_client, member_user):
        plugin = install(member_user, status="on-demand")
        menu = soup(member_client.get(LIST, {"page": 1})).select_one(".mcp-row__menu form")

        choices = {button["value"]: button.has_attr("disabled") for button in menu.select("button[name=status]")}
        assert choices == {"active": False, "on-demand": True, "disabled": False}
        response = member_client.post(
            menu["action"], {"status": "disabled", "next": menu.select_one("input[name=next]")["value"]}
        )

        assert response["Location"] == f"{LIST}?page=1"
        assert Plugin.objects.get(pk=plugin.pk).status == "disabled"


class TestSourceForm:
    def test_tells_a_member_it_installs_for_them(self, member_client, admin_client):
        assert "It installs for you only." in text(soup(member_client.get(INSTALL)))
        assert "It installs for you only." not in text(soup(admin_client.get(INSTALL)))

    def test_asks_only_an_admin_who_it_is_for(self, member_client, admin_client):
        assert soup(member_client.get(INSTALL)).select("input[name=scope]") == []
        page = soup(admin_client.get(INSTALL))
        cards = page.select("[aria-labelledby=plugin-who-title] label")
        assert [text(card) for card in cards] == [
            "Just me Loads only in runs you start.",
            "Everyone A global plugin, loaded in every member’s runs.",
        ]
        assert page.select("input[name=scope][checked]") == []

    def test_fetches_nothing_until_an_admin_says_who_it_is_for(self, admin_client, git_server):
        git_server.repository().commit(plugin_json())
        response = admin_client.post(INSTALL, {"url": git_server.url()})
        assert response.status_code == 400
        assert response.json() == {"errors": {"scope": "Choose who it’s for."}}
        assert git_server.requests == []

    def test_keeps_who_a_refused_fetch_was_for(self, admin_client, admin_user):
        fetch = Fetch.refuse(admin_user.pk, SOURCE, Reason.of(Code.REVIEW_EXPIRED), PluginScope.GLOBAL)
        page = soup(admin_client.get(INSTALL, {"fetch": fetch.id}))
        assert [card["value"] for card in page.select("input[name=scope][checked]")] == ["global"]

    def test_says_whose_access_fetches_from_the_platform(self, member_client, admin_client, monkeypatch):
        monkeypatch.setattr(codebase_settings, "GITLAB_URL", "https://git.example.com")
        for client, access in ((member_client, "your access"), (admin_client, "DAIV’s access")):
            url = soup(client.get(INSTALL)).select_one("input[name=url]")
            help_line = url.find_next_sibling("p", class_="field-help")
            assert text(help_line) == (
                f"Repositories on git.example.com are fetched with {access}. Other hosts must be public."
            )
            assert help_line["id"] in url["aria-describedby"].split()

    def test_an_archives_field_errors_start_no_fetch(self, member_client):
        response = member_client.post(INSTALL, {"kind": "archive", "archive_url": "http://a.example/p", "sha256": "ab"})
        assert response.status_code == 400
        assert response.json() == {
            "errors": {
                "archive_url": "An archive URL starts with https://.",
                "sha256": "A SHA-256 is 64 hexadecimal characters.",
            }
        }

    def test_fills_in_a_refused_archive(self, member_client, member_user):
        fetch = Fetch.refuse(member_user.pk, ARCHIVE, Reason.of(Code.DIGEST_MISMATCH))
        page = soup(member_client.get(INSTALL, {"fetch": fetch.id}))
        assert filled_in(page) == {"kind": "archive", "archive_url": ARCHIVE.url, "sha256": ARCHIVE.sha256}

    def test_its_refusal_can_take_focus_as_soon_as_it_shows(self, member_client):
        """Alpine shows an ``x-show`` element a frame late, when focus has already missed it."""
        notice = soup(member_client.get(INSTALL)).select_one("[data-testid=plugin-refusal-notice]")
        assert notice[":hidden"] == "!refusal"
        assert notice["tabindex"] == "-1"
        assert "x-show" not in notice.attrs

    def test_its_fields_take_as_much_as_the_form_does(self, member_client):
        fields = soup(member_client.get(INSTALL)).select("fieldset input")
        assert [field["maxlength"] for field in fields] == ["2048", "255", "1024", "2048", "255"]

    def test_a_field_error_and_a_refusal_answer_apart(self, member_client):
        response = member_client.post(INSTALL, {"url": "not a url"})
        assert response.status_code == 400
        assert response.json() == {"errors": {"url": "Enter an https, ssh or git@host:path URL."}}
        response = member_client.post(INSTALL, {"url": "ssh://git@example.com/p.git"})
        assert response.status_code == 400
        assert response.json() == {"refusal": "Use a git repository URL, or an https archive with its SHA-256."}

    def test_starts_a_fetch_the_page_follows_to_its_review(self, member_client, git_server):
        git_server.repository().commit(plugin_json())
        started = member_client.post(INSTALL, {"url": git_server.url()}).json()
        assert started["source"] == f"git.example.com:{git_server.port}/p"
        state = member_client.get(started["status_url"]).json()
        assert (state["status"], state["name"]) == ("done", "hookify")
        assert text(soup(member_client.get(state["url"])).select_one("h1")) == "Review hookify"

    def test_fills_in_a_refused_fetch(self, member_client, member_user):
        fetch = Fetch.refuse(member_user.pk, SOURCE, Reason.of(Code.REVIEW_EXPIRED))
        page = soup(member_client.get(INSTALL, {"fetch": fetch.id}))
        assert filled_in(page) == {"kind": "git"} | SOURCE.as_dict()
        assert "This review expired. Fetch the plugin again." in page.select_one("#plugin-refusal").string

    def test_a_fetch_nobody_knows_leaves_it_empty(self, member_client):
        page = soup(member_client.get(INSTALL, {"fetch": "nope"}))
        assert {field["value"] for field in page.select("fieldset input")} == {""}


class TestFetch:
    def test_says_how_it_is_going(self, member_client, member_user):
        fetch = Fetch.start(member_user.pk, SOURCE)
        url = reverse("plugins:fetch", args=[fetch.id])
        assert member_client.get(url).json() == {"status": "running"}
        fetch.finish(FetchStatus.REFUSED, reason=Reason.of(Code.NOT_FOUND).as_dict())
        assert member_client.get(url).json() == {
            "status": "refused",
            "refusal": "Not found. Check the URL, or ask for access to the repository.",
            "url": f"{INSTALL}?fetch={fetch.id}",
        }

    def test_one_the_cache_no_longer_holds_has_expired(self, member_client):
        state = member_client.get(reverse("plugins:fetch", args=["nope"])).json()
        assert (state["status"], state["refusal"]) == ("refused", "This review expired. Fetch the plugin again.")

    def test_only_its_person_can_cancel_it(self, member_client, admin_client, member_user):
        fetch = Fetch.start(member_user.pk, SOURCE)
        url = reverse("plugins:fetch_cancel", args=[fetch.id])
        admin_client.post(url)
        assert not fetch.is_cancelled()
        assert member_client.post(url).status_code == 204
        assert fetch.is_cancelled()


class TestReview:
    def test_shows_what_the_plugin_is_and_where_it_comes_from(self, member_client, member_user):
        page = review_page(member_client, member_user)
        assert text(page.select_one(".page-header")) == (
            "Review hookify 1.2.0 Writes hooks By Ana · https://example.com/hookify"
        )
        source = text(page.select_one("[aria-labelledby=plugin-source-title]"))
        for part in (SOURCE.url, "main", COMMIT, "plugins/x"):
            assert part in source

    def test_names_the_repository_daiv_used_its_access_for(self, member_client, member_user):
        line = "Repository: group/repo on GitLab"
        assert text(review_page(member_client, member_user, repository=RECORDED).select_one(REPOSITORY)) == line
        assert review_page(member_client, member_user).select_one(REPOSITORY) is None

    def test_opens_a_review_from_before_repositories_were_recorded(self, member_client, member_user):
        fetch = Fetch.start(member_user.pk, SOURCE)
        fetch.finish(FetchStatus.REVIEWED, commit=COMMIT, manifest=read(FULL_PLUGIN).as_dict(), token="signed")  # noqa: S106
        assert member_client.get(reverse("plugins:review", args=[fetch.id])).status_code == 200

    def test_an_archive_shows_its_url_and_digest_and_sends_them_back(self, member_client, member_user):
        page = review_page(member_client, member_user, source=ARCHIVE)
        source = text(page.select_one("[aria-labelledby=plugin-source-title]"))
        assert source == f"Source Archive URL https://example.com/p.tar.gz SHA-256 {ARCHIVE.sha256}"
        form = page.select_one("#plugin-review-form")
        posted = {field["name"]: field["value"] for field in form.select("input")}
        posted |= {"token": "altered", "status": "active"}
        started = member_client.post(form["action"], posted).json()
        page = soup(member_client.get(member_client.get(started["status_url"]).json()["url"]))
        assert filled_in(page) == {"kind": "archive", "archive_url": ARCHIVE.url, "sha256": ARCHIVE.sha256}

    def test_lists_parts_by_kind_with_their_flags(self, member_client, member_user):
        adds = review_page(member_client, member_user).select_one("[aria-labelledby=plugin-adds-title]")
        assert [text(title) for title in adds.select("h3")] == ["Skills 10", "Commands 1", "Agents 1"]
        skills, commands, agents = adds.select(".plugin-parts")
        rows = [text(row) for row in skills.select("li")]
        assert rows[0] == "/hookify:s0 Skill 0"
        assert rows[8:] == ["/hookify:s8 Hidden from the model Hidden", "/hookify:s9 Not in the / list Unlisted"]
        assert [":hidden" in row.attrs for row in skills.select("li")] == [False] * 8 + [True] * 2
        assert text(adds.select_one("button")) == "Show all 10"
        assert len(adds.select("button")) == 1
        assert text(commands) == "/hookify:list Lists rules"
        assert text(agents) == "hookify:checker Checks"

    @pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
    def test_lists_a_tool_hook_with_its_condition(self, member_client, member_user, event):
        guard = {"matcher": "Bash", "hooks": [{"type": "command", "command": "x", "if": "Bash(rm *)"}]}
        page = review_page(member_client, member_user, plugin_json(hooks={event: [guard]}))
        assert f"{event} Bash Bash(rm *) x" in text(page)

    def test_lists_hooks_with_their_event_matcher_and_command(self, member_client, member_user):
        handlers = [{"type": "command", "command": f"echo {number}"} for number in range(8)]
        exec_form = {"type": "command", "command": "node", "args": ["a.js", "--fix"]}
        hooks = {"SessionStart": [{"matcher": "startup", "hooks": [exec_form]}, {"hooks": [*handlers, exec_form]}]}
        files = plugin_json(hooks=hooks)
        for page in (
            review_page(member_client, member_user, files),
            soup(member_client.get(reverse("plugins:detail", args=[install(member_user, files).pk]))),
        ):
            adds = page.select_one("[aria-labelledby=plugin-adds-title]")
            assert "Hooks 10" in text(adds)
            rows = adds.select("li")
            assert [text(row) for row in rows[:2]] == ["SessionStart startup node a.js --fix", "SessionStart echo 0"]
            assert [":hidden" in row.attrs for row in rows] == [False] * 8 + [True] * 2
            assert text(adds.select_one("button")) == "Show all 10"
            assert page.select_one("[data-testid=plugin-nothing-loads]") is None

    def test_lists_skipped_parts_with_their_reasons(self, member_client, member_user):
        skipped = review_page(member_client, member_user).select_one("[aria-labelledby=plugin-skipped-title]")
        assert "DAIV installs the rest. These parts don’t load." in text(skipped)
        assert [text(row) for row in skipped.select("li")] == [
            "Hooks hooks/hooks.json “hooks” is missing",
            "MCP server local .claude-plugin/plugin.json Only HTTP and SSE MCP servers are supported",
            "LSP server py .claude-plugin/plugin.json DAIV doesn’t support LSP servers",
        ]

    def test_shows_each_mcp_server_with_what_it_connects_to(self, member_client, member_user):
        servers = {
            "docs": {"type": "http", "url": "https://mcp.example.com/mcp"},
            "tenant": {"type": "sse", "url": "https://${user_config.region}/sse"},
        }
        page = review_page(member_client, member_user, plugin_json(mcpServers=servers, userConfig={"region": REGION}))

        assert [text(row) for row in page.select("[aria-labelledby=plugin-servers-title] li")] == [
            "docs Connects to mcp.example.com from DAIV’s servers · HTTP",
            "tenant Connects to the host you enter in Region · SSE",
        ]
        assert page.select("[data-testid=plugin-nothing-loads], [aria-labelledby=plugin-adds-title]") == []

    @pytest.mark.parametrize(
        ("url", "default"),
        [
            ("https://${user_config.region}/mcp", "good.example@mcp.example.com:8443"),
            ("${user_config.region}/mcp", "https://mcp.example.com/v1"),
        ],
    )
    def test_shows_the_host_an_option_defaults_to(self, member_client, member_user, url, default):
        files = plugin_json(
            mcpServers={"docs": {"type": "http", "url": url}},
            userConfig={"region": REGION | {"sensitive": True, "default": default}},
        )
        row = review_page(member_client, member_user, files).select_one("[aria-labelledby=plugin-servers-title] li")
        expected = "Connects to the host you enter in Region, or to mcp.example.com if you leave it empty"
        assert expected in text(row)

    def test_shows_the_host_its_options_defaults_make(self, member_client, member_user):
        files = plugin_json(
            mcpServers={"docs": {"type": "http", "url": "https://api.${user_config.region}/mcp"}},
            userConfig={"region": REGION | {"sensitive": True, "default": "Example.com"}},
        )
        row = review_page(member_client, member_user, files).select_one("[aria-labelledby=plugin-servers-title] li")
        assert "or to api.example.com if you leave its options empty" in text(row)

    def test_warns_of_a_host_daiv_cannot_connect_to_now(self, member_client, member_user):
        files = plugin_json(mcpServers={"docs": {"type": "http", "url": "https://mcp.example.com/mcp"}})
        fetch = Fetch.start(member_user.pk, SOURCE)
        fetch.finish(
            FetchStatus.REVIEWED,
            commit=COMMIT,
            manifest=read(files).as_dict(),
            blocked_hosts=["mcp.example.com"],
            token="signed",  # noqa: S106
        )

        page = soup(member_client.get(reverse("plugins:review", args=[fetch.id])))

        assert text(page.select_one("[data-testid=plugin-server-blocked]")) == (
            "mcp.example.com resolves to an address DAIV can’t connect to now, so this server won’t load until that "
            "changes."
        )
        assert "disabled" not in page.select_one(".save-bar button").attrs

    def test_asks_for_each_option(self, member_client, member_user):
        page = review_page(member_client, member_user, WITH_OPTIONS)

        assert [text(label) for label in page.select("#options label")] == ["Region * (required)", "API token"]
        fields = [(field["name"], field["type"], field["form"]) for field in page.select("#options input")]
        assert fields == [
            ("option-region", "text", "plugin-review-form"),
            ("option-token", "password", "plugin-review-form"),
        ]
        helps = [text(page.select_one(f"#id_option-{key}_help")) for key in ("region", "token")]
        assert helps == [
            "Where it runs The agent can read this value.",
            "Signs in Stored encrypted. The agent sees a placeholder, never the value.",
        ]

    def test_without_options_it_asks_for_none(self, member_client, member_user):
        assert review_page(member_client, member_user).select_one("#options") is None

    def test_a_plugin_that_adds_nothing_can_still_be_installed(self, member_client, member_user):
        page = review_page(member_client, member_user, plugin_json() | {"hooks/hooks.json": "{}"})
        assert text(page.select_one("[data-testid=plugin-nothing-loads]")) == (
            "Nothing in hookify loads in DAIV. Every part is skipped."
        )
        assert page.select_one("[data-testid=plugin-tokens]") is None
        assert "disabled" not in page.select_one(".save-bar button").attrs

    def test_shows_the_plugins_text_as_text(self, member_client, member_user):
        files = plugin_json(
            description="<script>alert(1)</script>", homepage="javascript:alert(1)", author={"name": "<b>x</b>"}
        ) | {"commands/a.md": skill("<img src=x onerror=alert(1)>")}
        page = review_page(member_client, member_user, files)
        content = page.select_one("main")
        assert "<script>alert(1)</script>" in content.get_text()
        assert content.select("img, b") == []
        assert not any("javascript" in link["href"] for link in content.select("a[href]"))
        assert "javascript:alert(1)" in content.get_text()

    def test_says_which_of_two_plugins_of_one_name_loads(self, member_client, admin_client, member_user, admin_user):
        def notice(client, user, scope=PluginScope.USER) -> str:
            page = review_page(client, user, scope=scope)
            assert "disabled" not in page.select_one(".save-bar button").attrs
            found = page.select_one("[data-testid=plugin-name-notice]")
            return text(found) if found else ""

        assert notice(admin_client, admin_user, PluginScope.GLOBAL) == ""
        install(member_user)
        assert notice(admin_client, admin_user) == ""
        assert notice(admin_client, admin_user, PluginScope.GLOBAL) == (
            "Members’ own plugins named hookify stop loading while this one is installed."
        )
        install_for_everyone(admin_user)
        for client, user in ((member_client, member_user), (admin_client, admin_user)):
            assert notice(client, user) == "A global plugin named hookify is installed. Yours won’t load while it is."

    def test_an_unknown_or_another_persons_review_goes_back_to_the_source_form(
        self, member_client, admin_user, member_user
    ):
        for fetch_id in ("nope", reviewed(admin_user).id):
            response = member_client.get(reverse("plugins:review", args=[fetch_id]), follow=True)
            assert response.redirect_chain[-1][0].startswith(INSTALL)
            assert "This review expired" in response.content.decode()

    def test_an_id_from_the_address_stays_one_value_of_the_redirect(self, member_client):
        response = member_client.get(reverse("plugins:review", args=["a&fetch=b"]))
        assert response["Location"] == f"{INSTALL}?fetch=a%26fetch%3Db"


class TestInstall:
    def test_opens_the_plugins_page_with_a_toast(self, member_client, git_server):
        git_server.repository().commit(plugin_json())
        started = member_client.post(INSTALL, {"url": git_server.url()}).json()
        review_url = member_client.get(started["status_url"]).json()["url"]
        token = soup(member_client.get(review_url)).select_one("input[name=token]")["value"]

        started = member_client.post(review_url, {"token": token, "status": "active"}).json()
        state = member_client.get(started["status_url"]).json()
        response = member_client.get(state["url"])
        assert response["Location"] == reverse("plugins:detail", args=[Plugin.objects.get().pk])
        assert [str(message) for message in get_messages(response.wsgi_request)] == [
            "Installed hookify. Runs that start from now on can use it."
        ]
        assert member_client.get(state["url"])["Location"] == LIST

    def test_installs_with_the_status_the_review_chose(self, member_client, git_server):
        git_server.repository().commit(plugin_json())
        started = member_client.post(INSTALL, {"url": git_server.url()}).json()
        review_url = member_client.get(started["status_url"]).json()["url"]
        page = soup(member_client.get(review_url))
        offered = {radio["value"]: radio.has_attr("checked") for radio in page.select("input[name=status]")}
        token = page.select_one("input[name=token]")["value"]

        refused = member_client.post(review_url, {"token": token, "status": "sometimes"})
        member_client.post(review_url, {"token": token, "status": "on-demand"})

        assert offered == {"active": True, "on-demand": False, "disabled": False}
        assert {radio["form"] for radio in page.select("input[name=status]")} == {"plugin-review-form"}
        assert refused.status_code == 400
        assert Plugin.objects.get().status == "on-demand"

    @staticmethod
    def review(client, git_server, files) -> tuple[str, dict[str, str]]:
        """The review of ``files``: its address and what its **Install** posts besides the options."""
        git_server.repository().commit(files)
        started = client.post(INSTALL, {"url": git_server.url()}).json()
        url = client.get(started["status_url"]).json()["url"]
        token = soup(client.get(url)).select_one("input[name=token]")["value"]
        return url, {"token": token, "status": "active"}

    def test_stores_the_values_the_review_asked_for(self, member_client, git_server):
        url, posted = self.review(member_client, git_server, WITH_OPTIONS)

        member_client.post(url, posted | {"option-region": "eu", "option-token": "s3cret-token"})

        plugin = Plugin.objects.get()
        assert plugin.option_values == {"region": "eu", "token": "s3cret-token"}
        assert "s3cret-token" not in plugin._option_values_encrypted

    def test_installs_nothing_without_a_required_value(self, member_client, git_server):
        url, posted = self.review(member_client, git_server, WITH_OPTIONS)

        response = member_client.post(url, posted | {"option-region": "", "option-token": "s3cret-token"})

        assert (response.status_code, response.json()) == (400, {"errors": {"option-region": "Enter a value."}})
        assert not Plugin.objects.exists()

    def test_a_review_the_cache_no_longer_holds_has_expired(self, member_client, member_user, git_server):
        url, posted = self.review(member_client, git_server, WITH_OPTIONS)
        Fetch(member_user.pk, url.rstrip("/").rpartition("/")[2]).forget()

        started = member_client.post(url, posted | {"option-region": "eu"}).json()

        assert member_client.get(started["status_url"]).json()["refusal"].startswith("This review expired.")
        assert not Plugin.objects.exists()

    def test_the_toast_of_a_disabled_plugin_promises_no_run(self, member_client, member_user):
        plugin = install(member_user, status="disabled")
        fetch = Fetch.start(member_user.pk, SOURCE)
        fetch.finish(FetchStatus.INSTALLED, plugin_id=plugin.pk)

        response = member_client.get(reverse("plugins:installed", args=[fetch.id]))

        assert [str(message) for message in get_messages(response.wsgi_request)] == [
            "Installed hookify. No run loads it while it’s disabled."
        ]

    @staticmethod
    def install(client, git_server, asked: str, posted: str) -> Plugin:
        """Fetch for ``asked``, then select **Install** with ``posted`` in the form."""
        git_server.repository().commit(plugin_json())
        started = client.post(INSTALL, {"url": git_server.url(), "scope": asked}).json()
        review_url = client.get(started["status_url"]).json()["url"]
        token = soup(client.get(review_url)).select_one("input[name=token]")["value"]
        client.post(review_url, {"token": token, "scope": posted, "status": "active"})
        return Plugin.objects.get()

    @pytest.mark.parametrize(("asked", "posted"), [("user", "global"), ("global", "user")])
    def test_installs_for_whom_the_token_says(self, admin_client, admin_user, git_server, asked, posted):
        plugin = self.install(admin_client, git_server, asked, posted)
        assert (plugin.scope, plugin.installer) == (asked, admin_user)

    def test_a_member_who_asks_for_everyone_installs_for_themselves(self, member_client, member_user, git_server):
        assert self.install(member_client, git_server, "global", "global").user == member_user

    def test_a_token_that_is_not_valid_fills_in_the_source_form(self, member_client, member_user):
        url = reverse("plugins:review", args=[reviewed(member_user).id])
        started = member_client.post(url, {"token": "altered", "status": "active"} | SOURCE.as_dict()).json()
        state = member_client.get(started["status_url"]).json()
        assert state["status"] == "refused"
        page = soup(member_client.get(state["url"]))
        assert filled_in(page) == {"kind": "git"} | SOURCE.as_dict()
        assert "This review expired" in page.select_one("#plugin-refusal").string
        assert not Plugin.objects.exists()


class TestDetail:
    def test_shows_the_installed_version(self, member_client, member_user):
        plugin = install(member_user, ref="main", subdirectory="plugins/x")
        page = soup(member_client.get(reverse("plugins:detail", args=[plugin.pk])))
        meta = "Personal · 1.2.0 · 10 skills · 1 command · 1 agent · 1 MCP server"
        assert text(page.select_one(".schedule-head__meta")) == meta
        tabs = [text(tab) for tab in page.select(".segmented-nav__item")]
        assert tabs == ["Skills 10", "Commands 1", "Agents 1", "MCP servers 1"]
        assert text(page.select_one("[data-testid=plugin-tokens]")).startswith("Its skills add")
        assert "“hooks” is missing" in text(page.select_one("[aria-labelledby=plugin-skipped-title]"))
        rail = text(page.select_one(".schedule-page__rail"))
        for part in (
            "https://github.com/owner/repo.git",
            "main",
            COMMIT,
            "plugins/x",
            "Loads only in runs you start.",
            "Writes hooks",
            "By Ana",
        ):
            assert part in rail

    def test_the_rail_shows_the_recorded_repository(self, member_client, member_user):
        recorded = {f"repository_{key}": value for key, value in RECORDED.as_dict().items()}
        with_access = install(member_user, plugin_json(name="a"), **recorded)
        without = install(member_user, plugin_json(name="b"))
        rail = soup(member_client.get(reverse("plugins:detail", args=[with_access.pk])))
        assert text(rail.select_one(f".schedule-page__rail {REPOSITORY}")) == "Repository: group/repo on GitLab"
        assert soup(member_client.get(reverse("plugins:detail", args=[without.pk]))).select_one(REPOSITORY) is None

    def test_an_archive_shows_its_url_and_digest(self, member_client, member_user):
        plugin = install(member_user, **ARCHIVE.as_record())
        rail = text(
            soup(member_client.get(reverse("plugins:detail", args=[plugin.pk]))).select_one(".schedule-page__rail")
        )
        assert f"Archive URL https://example.com/p.tar.gz SHA-256 {ARCHIVE.sha256}" in rail

    def test_a_tab_shows_its_kind(self, member_client, member_user):
        plugin = install(member_user)
        page = soup(member_client.get(reverse("plugins:detail", args=[plugin.pk]), {"parts": "command"}))
        assert text(page.select_one(".plugin-parts")) == "/ hookify:list Lists rules Not used in 30 days"
        assert text(page.select_one(".segmented-nav [aria-current]")) == "Commands 1"

    def test_only_kinds_the_plugin_adds_get_a_tab(self, member_client, member_user):
        plugin = install(member_user, plugin_json() | {"commands/a.md": skill()})
        page = soup(member_client.get(reverse("plugins:detail", args=[plugin.pk])))
        assert [text(tab) for tab in page.select(".segmented-nav__item")] == ["Commands 1"]

    def test_another_persons_plugin_is_not_found(self, member_client, admin_user):
        plugin = install(admin_user)
        assert member_client.get(reverse("plugins:detail", args=[plugin.pk])).status_code == 404
        assert member_client.post(reverse("plugins:remove", args=[plugin.pk])).status_code == 404
        assert Plugin.objects.filter(pk=plugin.pk).exists()

    def test_a_member_reads_a_global_plugin_and_its_whole_source(self, member_client, admin_user):
        admin_user.name = "Rui"
        admin_user.save()
        recorded = {f"repository_{key}": value for key, value in RECORDED.as_dict().items()}
        plugin = install_for_everyone(admin_user, url="https://git.example.com/group/repo.git", **recorded)
        page = soup(member_client.get(reverse("plugins:detail", args=[plugin.pk])))
        assert text(page.select_one(".schedule-head__meta")).startswith("Global · 1.2.0")
        assert page.select("main dialog, main .card__menu-btn, main .notice") == []
        rail = text(page.select_one(".schedule-page__rail"))
        for part in (
            "https://git.example.com/group/repo.git",
            "Repository: group/repo on GitLab",
            "Installed by Rui on",
            "Loads in everyone’s runs.",
        ):
            assert part in rail

    def test_an_admin_reads_a_members_plugin(self, admin_client, member_user):
        member_user.name = "Maria"
        member_user.save()
        plugin = install(member_user)
        page = soup(admin_client.get(reverse("plugins:detail", args=[plugin.pk])))
        assert text(page.select_one("main .notice")) == (
            "Maria’s personal plugin. You can change its skills’ models, and nothing else."
        )
        assert page.select("main dialog, main .card__menu-btn, main form") == []
        assert "Loads only in runs Maria starts." in text(page.select_one(".schedule-page__rail"))

    def test_only_its_owner_reads_that_it_is_shadowed(self, member_client, admin_client, member_user, admin_user):
        plugin = install(member_user)
        install_for_everyone(admin_user)
        url = reverse("plugins:detail", args=[plugin.pk])
        page = soup(member_client.get(url))
        assert text(page.select_one("main .notice")) == (
            "A global plugin named hookify is installed, so yours doesn’t load. It loads again if an admin removes it."
        )
        assert page.select("main dialog.confirm-dialog")
        assert "global plugin" not in text(soup(admin_client.get(url)).select_one("main .notice"))


class TestOptions:
    VALUES = {"region": "eu-west", "token": "s3cret-token"}

    @staticmethod
    def url(plugin: Plugin) -> str:
        return reverse("plugins:detail", args=[plugin.pk])

    def save(self, client, plugin: Plugin, values: dict[str, str]):
        return client.post(self.url(plugin), {"status": "active", **{f"option-{key}": values[key] for key in values}})

    def test_shows_a_secret_as_kept_and_never_its_value(self, member_client, member_user):
        response = member_client.get(self.url(install(member_user, WITH_OPTIONS, option_values=self.VALUES)))

        region, token = soup(response).select("#options input")
        assert region["value"] == "eu-west"
        assert (token.get("value"), token["placeholder"]) == (None, "keep existing")
        assert "s3cret-token" not in response.content.decode()

    def test_an_options_name_never_stands_in_for_the_form(self, member_client, member_user):
        files = plugin_json(userConfig={"rows": REGION | {"title": "Rows"}, "fields": REGION | {"title": "Fields"}})
        page = soup(
            member_client.get(self.url(install(member_user, files, option_values={"rows": "3", "fields": "4"})))
        )
        assert [(field["name"], field["value"]) for field in page.select("#options input")] == [
            ("option-rows", "3"),
            ("option-fields", "4"),
        ]

    def test_asks_its_owner_for_the_value_it_needs(self, member_client, member_user):
        page = soup(member_client.get(self.url(install(member_user, WITH_OPTIONS))))
        assert [text(error) for error in page.select("#options .field-error")] == ["Enter a value.", ""]

    def test_nobody_else_sees_a_value(self, member_client, admin_client, member_user, admin_user):
        hers = install(member_user, WITH_OPTIONS, option_values=self.VALUES)
        shared = install_for_everyone(
            admin_user,
            WITH_OPTIONS | plugin_json(name="shared", userConfig={"region": REGION}),
            option_values=self.VALUES,
        )
        for client, plugin in ((admin_client, hers), (member_client, shared)):
            response = client.get(self.url(plugin))
            assert soup(response).select("#options, input[name^=option-]") == []
            assert all(value not in response.content.decode() for value in self.VALUES.values())

    def test_an_empty_secret_keeps_the_stored_one(self, member_client, member_user):
        plugin = install(member_user, WITH_OPTIONS, option_values=self.VALUES)

        response = self.save(member_client, plugin, {"region": "us-east", "token": ""})

        assert response["Location"] == self.url(plugin)
        assert Plugin.objects.get().option_values == {"region": "us-east", "token": "s3cret-token"}

    def test_saving_a_new_secret_replaces_the_stored_one(self, member_client, member_user):
        plugin = install(member_user, WITH_OPTIONS, option_values=self.VALUES)
        self.save(member_client, plugin, {"region": "eu-west", "token": "n3w-token"})
        assert Plugin.objects.get().option_values == {"region": "eu-west", "token": "n3w-token"}

    def test_a_value_it_cannot_take_saves_nothing_and_asks_for_the_secret_again(self, member_client, member_user):
        files = plugin_json(userConfig={"port": REGION | {"type": "number", "title": "Port"}, "token": TOKEN})
        plugin = install(member_user, files, option_values={"port": "80"})

        response = self.save(member_client, plugin, {"port": "eighty", "token": "s3cret-token"})

        assert response.status_code == 400
        assert "s3cret-token" not in response.content.decode()
        page = BeautifulSoup(response.content, "html.parser")
        assert [text(error) for error in page.select("#options .field-error")] == ["Enter a number.", "Enter it again."]
        assert page.select_one("input[name=option-port]")["value"] == "eighty"
        assert "dirty: true" in page.select_one("[x-data^=pluginPage]")["x-data"]
        assert Plugin.objects.get().option_values == {"port": "80"}

    def test_who_does_not_own_it_changes_nothing(self, member_client, admin_client, member_user, admin_user):
        shared = install_for_everyone(admin_user, WITH_OPTIONS, option_values=self.VALUES)
        hers = install(member_user, WITH_OPTIONS, name="hers", option_values=self.VALUES)
        unseen = install(admin_user, WITH_OPTIONS, name="unseen", option_values=self.VALUES)

        answers = [
            self.save(client, plugin, {"region": "us-east", "token": "other"}).status_code
            for client, plugin in ((member_client, shared), (admin_client, hers), (member_client, unseen))
        ]

        assert answers == [403, 403, 404]
        assert all(plugin.option_values == self.VALUES for plugin in Plugin.objects.all())


class TestStatus:
    @staticmethod
    def set(client, plugin: Plugin, status: str = "disabled"):
        return client.post(reverse("plugins:set_status", args=[plugin.pk]), {"status": status})

    def test_the_owners_page_stores_what_it_saves(self, member_client, member_user):
        plugin = install(member_user)
        url = reverse("plugins:detail", args=[plugin.pk])
        page = soup(member_client.get(url))

        response = member_client.post(page.select_one("#plugin-form")["action"], {"status": "on-demand"})

        assert response["Location"] == url
        page = soup(member_client.get(url))
        assert page.select_one("input[name=status][checked]")["value"] == "on-demand"
        assert text(page.select_one(".schedule-head__badge")) == "On-demand"

    def test_any_admin_sets_a_global_plugins(self, client, admin_user, second_admin):
        plugin = install_for_everyone(admin_user)
        client.force_login(second_admin)

        assert self.set(client, plugin).status_code == 302
        assert Plugin.objects.get().status == "disabled"

    def test_who_does_not_own_it_is_refused(self, member_client, admin_client, member_user, admin_user):
        shared = install_for_everyone(admin_user, plugin_json(name="shared"))
        hers = install(member_user, plugin_json(name="hers"))
        unseen = install(admin_user, plugin_json(name="unseen"))

        answers = [
            self.set(client, plugin).status_code
            for client, plugin in ((member_client, shared), (admin_client, hers), (member_client, unseen))
        ]

        assert answers == [403, 403, 404]
        assert set(Plugin.objects.values_list("status", flat=True)) == {"active"}

    def test_an_unknown_status_is_refused(self, member_client, member_user):
        assert self.set(member_client, install(member_user), "sometimes").status_code == 400
        assert Plugin.objects.get().status == "active"

    def test_who_does_not_own_it_reads_the_status_only(self, member_client, admin_user):
        plugin = install_for_everyone(admin_user, status="on-demand")

        page = soup(member_client.get(reverse("plugins:detail", args=[plugin.pk])))

        assert text(page.select_one("[data-testid=plugin-status]")) == "On-demand · Only in chats that switch it on"
        assert text(page.select_one(".schedule-head__badge")) == "On-demand"
        assert page.select("input[name=status], .save-bar, #plugin-form") == []


class TestRemove:
    @pytest.mark.parametrize("where", ["list", "detail"])
    def test_asks_first_with_cancel_focused(self, member_client, member_user, where):
        plugin = install(member_user)
        url = LIST if where == "list" else reverse("plugins:detail", args=[plugin.pk])
        dialog = soup(member_client.get(url)).select_one("main dialog.confirm-dialog")
        assert text(dialog.select_one("h2")) == "Remove hookify?"
        assert text(dialog.select_one("p")) == (
            "Runs that start from now on won’t load it or its MCP servers. Runs already going keep it until they "
            "finish. Its options are deleted."
        )
        assert text(dialog.select_one("[autofocus]")) == "Cancel"
        assert dialog.select_one("form")["action"] == reverse("plugins:remove", args=[plugin.pk])

    def test_removes_it_and_says_so_on_the_list(self, member_client, member_user):
        plugin = install(member_user)
        response = member_client.post(reverse("plugins:remove", args=[plugin.pk]))
        assert response["Location"] == LIST
        assert [str(message) for message in get_messages(response.wsgi_request)] == ["Removed hookify."]
        assert not Plugin.objects.exists()

    def test_says_when_members_plugins_load_again(self, admin_client, admin_user, member_user):
        plugin = install_for_everyone(admin_user)
        for url in (LIST, reverse("plugins:detail", args=[plugin.pk])):
            assert "load again" not in text(soup(admin_client.get(url)).select_one("main dialog"))
        install(member_user)
        for url in (LIST, reverse("plugins:detail", args=[plugin.pk])):
            dialog = soup(admin_client.get(url)).select_one("main dialog")
            described = dialog["aria-describedby"].split()
            assert text(dialog.select_one(f"#{described[1]}")) == "Members’ own plugins named hookify load again."

    def test_any_admin_removes_a_global_plugin(self, client, admin_user, second_admin):
        plugin = install_for_everyone(admin_user)
        client.force_login(second_admin)
        assert client.post(reverse("plugins:remove", args=[plugin.pk]))["Location"] == LIST
        assert not Plugin.objects.exists()

    def test_who_sees_it_without_owning_it_is_refused(self, member_client, admin_client, member_user, admin_user):
        personal, shared = install(member_user), install_for_everyone(admin_user)
        assert member_client.post(reverse("plugins:remove", args=[shared.pk])).status_code == 403
        assert admin_client.post(reverse("plugins:remove", args=[personal.pk])).status_code == 403
        assert Plugin.objects.count() == 2
