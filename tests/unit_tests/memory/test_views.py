from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import has_vary_header

import pytest
from bs4 import BeautifulSoup
from memory.models import MemoryObservation, ObservationCategory, ObservationStatus, RepositoryMemory

from codebase.authorization import can_view, viewable_repo_ids
from codebase.models import RepositoryCatalog, ServiceAccountRepository
from core.models import SiteConfiguration


def _ss(memory_enabled=True):
    """Stub of the site-settings singleton for the memory views."""
    ss = MagicMock()
    ss.memory_enabled = memory_enabled
    ss.is_env_locked.return_value = False
    return ss


@pytest.mark.django_db
def test_list_redirects_anonymous(client):
    resp = client.get(reverse("memory:list"))
    assert resp.status_code == 302
    assert "/accounts/login" in resp.url or "/login" in resp.url


@pytest.mark.django_db
def test_list_allows_member(client, member_user):
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"))
    assert resp.status_code == 200


@pytest.mark.django_db
def test_list_varies_on_the_htmx_header(client, member_user):
    client.force_login(member_user)

    assert has_vary_header(client.get(reverse("memory:list")), "HX-Request")


@pytest.mark.django_db
def test_list_search_input_has_aria_label(client, member_user):
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"))
    assert resp.status_code == 200
    assert 'aria-label="Search by repository"' in resp.content.decode()


def _view_tabs(response) -> list[tuple[str, str, bool]]:
    soup = BeautifulSoup(response.content, "html.parser")
    links = soup.select('main nav[aria-label="Memory"] a')
    return [(link.get_text(strip=True), link["href"], link.has_attr("aria-current")) for link in links]


@pytest.mark.django_db
@pytest.mark.parametrize(("view", "current"), [("memory:list", "Repositories"), ("memory:settings", "Settings")])
def test_admins_get_the_two_views_with_the_open_one_current(admin_client, view, current):
    assert _view_tabs(admin_client.get(reverse(view))) == [
        ("Repositories", reverse("memory:list"), current == "Repositories"),
        ("Settings", reverse("memory:settings"), current == "Settings"),
    ]


@pytest.mark.django_db
def test_members_get_no_view_tabs(member_client):
    assert _view_tabs(member_client.get(reverse("memory:list"))) == []


def _store_switch(enabled: bool | None) -> None:
    SiteConfiguration.objects.update_or_create(pk=1, defaults={"memory_enabled": enabled})


def _switch_row(client):
    page = BeautifulSoup(client.get(reverse("memory:list")).content, "html.parser")
    return page.select_one('[data-testid="memory-switch"]')


@pytest.mark.django_db
def test_an_admin_turns_memory_off_after_a_question(admin_client):
    row = _switch_row(admin_client)

    switch = row.select_one('button[role="switch"]')
    assert (switch["aria-checked"], switch["type"]) == ("true", "button")
    assert "Memory is on" in row.get_text()
    assert "notice--found" not in row["class"]
    question = row.select_one("dialog form")
    assert (question["method"], question["action"]) == ("post", reverse("memory:turn_off"))


@pytest.mark.django_db
def test_an_admin_turns_memory_on_at_once(admin_client):
    _store_switch(False)

    row = _switch_row(admin_client)

    switch = row.select_one('button[role="switch"]')
    assert (switch["aria-checked"], switch["type"]) == ("false", "submit")
    assert switch.find_parent("form")["action"] == reverse("memory:turn_on")
    assert "Memory is off" in row.get_text()
    assert "notice--found" in row["class"]
    assert row.select_one("dialog") is None


@pytest.mark.django_db
def test_a_member_gets_no_row_while_memory_is_on(member_client):
    assert _switch_row(member_client) is None


@pytest.mark.django_db
def test_a_member_sees_that_memory_is_off_without_the_switch(member_client):
    _store_switch(False)

    row = _switch_row(member_client)
    assert "Memory is off" in row.get_text()
    assert row.select("button, form, dialog") == []


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])
def test_an_environment_variable_locks_the_switch_and_says_so(admin_client, member_client, monkeypatch, enabled):
    _store_switch(not enabled)
    monkeypatch.setenv("DAIV_MEMORY_ENABLED", str(enabled).lower())

    row = _switch_row(admin_client)

    switch = row.select_one('button[role="switch"]')
    assert (switch["aria-checked"], switch.has_attr("disabled")) == (str(enabled).lower(), True)
    assert "Set by DAIV_MEMORY_ENABLED" in row.get_text()
    assert row.select("form, dialog") == []
    member_row = _switch_row(member_client)
    assert member_row is None or "DAIV_MEMORY_ENABLED" not in member_row.get_text()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stored", "action", "enabled", "message"),
    [
        (None, "memory:turn_off", False, "Memory turned off."),
        (False, "memory:turn_on", True, "Memory turned on."),
        (False, "memory:turn_off", False, "Memory turned off."),
    ],
    ids=["off", "on", "already-off"],
)
def test_the_switch_saves_at_once_and_only_itself(admin_client, monkeypatch, stored, action, enabled, message):
    _store_switch(stored)
    read = SiteConfiguration.objects.get_instance

    def read_before_another_admins_save():
        config = read()
        SiteConfiguration.objects.update(memory_max_lines=150)
        return config

    monkeypatch.setattr(SiteConfiguration.objects, "get_instance", read_before_another_admins_save)

    response = admin_client.post(reverse(action), follow=True)

    assert response.redirect_chain == [(reverse("memory:list"), 302)]
    assert [str(m) for m in response.context["messages"]] == [message]
    config = SiteConfiguration.objects.get(pk=1)
    assert (config.memory_enabled, config.memory_max_lines) == (enabled, 150)


@pytest.mark.django_db
def test_the_switch_changes_nothing_behind_an_environment_variable(admin_client, monkeypatch):
    _store_switch(True)
    monkeypatch.setenv("DAIV_MEMORY_ENABLED", "true")

    response = admin_client.post(reverse("memory:turn_off"), follow=True)

    assert [m.level_tag for m in response.context["messages"]] == ["error"]
    assert SiteConfiguration.objects.get(pk=1).memory_enabled is True


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["memory:turn_on", "memory:turn_off"])
def test_only_an_admins_post_moves_the_switch(admin_client, member_client, client, action):
    _store_switch(action == "memory:turn_off")
    before = SiteConfiguration.objects.get(pk=1).memory_enabled

    assert member_client.post(reverse(action)).status_code == 403
    assert client.post(reverse(action)).status_code == 302
    assert admin_client.get(reverse(action)).status_code == 405
    assert SiteConfiguration.objects.get(pk=1).memory_enabled is before


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("enabled", "shown"), [(True, "captured automatically"), (False, "while memory is off")], ids=["on", "off"]
)
def test_the_empty_list_promises_memory_only_while_it_is_on(member_client, enabled, shown):
    _store_switch(enabled)

    page = BeautifulSoup(member_client.get(reverse("memory:list")).content, "html.parser")

    assert shown in page.select_one(".empty-state").get_text()


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])
def test_a_repositorys_page_says_when_memory_is_off(member_client, enabled):
    RepositoryMemory.objects.create(repo_id="group/proj", content="x")
    _store_switch(enabled)

    page = BeautifulSoup(member_client.get(reverse("memory:detail", args=["group/proj"])).content, "html.parser")

    titles = [title.get_text() for title in page.select("main .notice__title")]
    assert titles == ([] if enabled else ["Memory is off"])


@pytest.mark.django_db
def test_a_repository_under_a_settings_group_keeps_its_page(admin_client):
    RepositoryMemory.objects.create(repo_id="settings/api", content="# Memory")

    response = admin_client.get("/dashboard/memory/settings/api/")

    assert response.context["repo_id"] == "settings/api"


@pytest.mark.django_db
def test_list_status_is_a_segmented_nav_with_clear_all(client, member_user):
    client.force_login(member_user)

    soup = BeautifulSoup(client.get(reverse("memory:list"), {"status": "pending"}).content, "html.parser")

    items = soup.select("nav.segmented-nav .segmented-nav__item")
    assert [item.get_text(strip=True) for item in items] == ["All", "Document", "No document", "Pending"]
    assert [item.get_text(strip=True) for item in items if item.has_attr("aria-current")] == ["Pending"]
    assert soup.select_one(".filter-clear").get_text(strip=True) == "Clear all"


@pytest.mark.django_db
def test_list_unions_repos_from_both_tables(client, member_user):
    # Repo A: only observations, never consolidated.
    MemoryObservation.objects.create(repo_id="group/only-obs", category=ObservationCategory.PITFALL, content="x" * 20)
    MemoryObservation.objects.create(
        repo_id="group/only-obs",
        category=ObservationCategory.WORKFLOW,
        content="y" * 20,
        status=ObservationStatus.CONSOLIDATED,
    )
    # Repo B: only a consolidated document, no observation rows.
    RepositoryMemory.objects.create(repo_id="group/only-doc", content="# Memory\nsome content")

    client.force_login(member_user)
    resp = client.get(reverse("memory:list"))
    repos = {r["repo_id"]: r for r in resp.context["page_obj"]}

    assert set(repos) == {"group/only-doc", "group/only-obs"}
    assert list(repos) == sorted(repos)  # ordered by repo_id
    assert repos["group/only-obs"]["total"] == 2
    assert repos["group/only-obs"]["pending"] == 1
    assert repos["group/only-obs"]["has_document"] is False
    assert repos["group/only-doc"]["total"] == 0
    assert repos["group/only-doc"]["has_document"] is True


@pytest.mark.django_db
def test_list_summary_counts_every_filtered_repository_not_the_page(client, member_user, monkeypatch):
    monkeypatch.setattr("memory.views.MEMORY_LIST_PAGE_SIZE", 1)
    for name in ("a", "b"):
        RepositoryMemory.objects.create(repo_id=f"group/{name}", content="# Memory")
    MemoryObservation.objects.create(repo_id="group/c", category=ObservationCategory.PITFALL, content="x" * 20)
    RepositoryMemory.objects.create(repo_id="other/d", content="# Memory")
    client.force_login(member_user)

    soup = BeautifulSoup(client.get(reverse("memory:list"), {"q": "group/"}).content, "html.parser")

    summary = " ".join(soup.select_one(".list-summary").get_text(" ", strip=True).split())
    assert summary == "3 repositories 2 with a document 1 without a document"
    assert len(soup.select(".schedule-row")) == 1


@pytest.mark.django_db
def test_list_row_links_the_repository_and_states_its_memory(client, member_user):
    MemoryObservation.objects.create(repo_id="group/proj", category=ObservationCategory.PITFALL, content="x" * 20)
    client.force_login(member_user)

    row = BeautifulSoup(client.get(reverse("memory:list")).content, "html.parser").select_one(".schedule-row")

    assert row.select_one(".schedule-row__link")["href"] == reverse("memory:detail", args=["group/proj"])
    assert row.select_one(".schedule-row__link")["aria-label"] == "Open group/proj"
    meta = " ".join(row.select_one(".schedule-row__meta").get_text().split())
    assert meta == "1 observation · Never consolidated"
    assert row.select_one(".mcp-row__tools").get_text(strip=True) == "1 pending"
    assert row.select_one(".mcp-row__state").get_text(strip=True) == "No document"


@pytest.mark.django_db
def test_list_empty_state(client, member_user):
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"))
    assert resp.status_code == 200
    assert list(resp.context["page_obj"]) == []
    assert b"No repository memory yet" in resp.content


@pytest.mark.django_db
def test_detail_404_for_unknown_repo(client, member_user):
    client.force_login(member_user)
    resp = client.get(reverse("memory:detail", args=["group/nope"]))
    assert resp.status_code == 404


@pytest.mark.django_db
def test_detail_renders_never_consolidated_repo(client, member_user):
    MemoryObservation.objects.create(repo_id="group/proj", category=ObservationCategory.CODEBASE_FACT, content="z" * 20)
    client.force_login(member_user)
    resp = client.get(reverse("memory:detail", args=["group/proj"]))
    assert resp.status_code == 200
    assert resp.context["memory"] is None
    assert resp.context["total_observations"] == 1


@pytest.mark.django_db
def test_detail_renders_document_markdown(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/proj", content="# Heading\n\nbody text")
    client.force_login(member_user)
    resp = client.get(reverse("memory:detail", args=["group/proj"]))
    assert resp.status_code == 200
    # render_markdown turns the markdown heading into an <h1>.
    assert b"<h1>Heading</h1>" in resp.content


@pytest.mark.django_db
def test_detail_filters_by_status_and_category(client, member_user):
    MemoryObservation.objects.create(
        repo_id="group/proj", category=ObservationCategory.PITFALL, content="p" * 20, status=ObservationStatus.PENDING
    )
    MemoryObservation.objects.create(
        repo_id="group/proj",
        category=ObservationCategory.WORKFLOW,
        content="w" * 20,
        status=ObservationStatus.CONSOLIDATED,
    )
    client.force_login(member_user)

    resp = client.get(reverse("memory:detail", args=["group/proj"]), {"status": "pending"})
    assert [o.status for o in resp.context["page_obj"]] == ["pending"]
    assert resp.context["current_status"] == "pending"

    resp = client.get(reverse("memory:detail", args=["group/proj"]), {"category": "workflow"})
    assert [o.category for o in resp.context["page_obj"]] == ["workflow"]

    # Invalid filter value is ignored (no crash, no filtering).
    resp = client.get(reverse("memory:detail", args=["group/proj"]), {"status": "bogus"})
    assert resp.context["current_status"] == ""
    assert len(resp.context["page_obj"]) == 2


@pytest.mark.django_db
def test_detail_paginates_observations(client, member_user):
    MemoryObservation.objects.bulk_create([
        MemoryObservation(
            repo_id="group/proj", category=ObservationCategory.CODEBASE_FACT, content=f"obs {i:03d} padding"
        )
        for i in range(51)
    ])
    client.force_login(member_user)
    resp = client.get(reverse("memory:detail", args=["group/proj"]))
    assert resp.context["is_paginated"] is True
    assert len(resp.context["page_obj"]) == 50
    resp2 = client.get(reverse("memory:detail", args=["group/proj"]), {"page": 2})
    assert len(resp2.context["page_obj"]) == 1


@pytest.mark.django_db
def test_detail_resolves_repo_id_with_multiple_slashes(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/sub/proj", content="x")
    client.force_login(member_user)
    resp = client.get(reverse("memory:detail", args=["group/sub/proj"]))
    assert resp.status_code == 200
    assert resp.context["repo_id"] == "group/sub/proj"


@pytest.mark.django_db
def test_detail_reports_document_stats_when_consolidated(client, member_user):
    # document_lines/document_bytes and the "Last consolidated" header only render once
    # last_consolidated_at is set; the multi-byte char pins bytes (not chars) as the unit.
    content = "# Heading\n\nünïcode body\nthird line"
    RepositoryMemory.objects.create(repo_id="group/proj", content=content, last_consolidated_at=timezone.now())
    client.force_login(member_user)
    resp = client.get(reverse("memory:detail", args=["group/proj"]))
    assert resp.status_code == 200
    assert resp.context["document_lines"] == len(content.splitlines())
    assert resp.context["document_bytes"] == len(content.encode("utf-8"))
    assert resp.context["document_bytes"] > len(content)
    assert b"Last consolidated" in resp.content
    assert b"Never consolidated" not in resp.content


@pytest.mark.django_db
def test_detail_shows_consolidate_button_for_admin(client, admin_user):
    RepositoryMemory.objects.create(repo_id="group/proj", content="x")
    client.force_login(admin_user)
    with patch("memory.views.site_settings", _ss(memory_enabled=True)):
        resp = client.get(reverse("memory:detail", args=["group/proj"]))
    assert resp.status_code == 200
    assert reverse("memory:consolidate", args=["group/proj"]).encode() in resp.content


@pytest.mark.django_db
def test_detail_hides_consolidate_button_for_member(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/proj", content="x")
    client.force_login(member_user)
    with patch("memory.views.site_settings", _ss(memory_enabled=True)):
        resp = client.get(reverse("memory:detail", args=["group/proj"]))
    assert reverse("memory:consolidate", args=["group/proj"]).encode() not in resp.content


@pytest.mark.django_db
def test_detail_hides_consolidate_button_when_memory_disabled(client, admin_user):
    RepositoryMemory.objects.create(repo_id="group/proj", content="x")
    client.force_login(admin_user)
    with patch("memory.views.site_settings", _ss(memory_enabled=False)):
        resp = client.get(reverse("memory:detail", args=["group/proj"]))
    assert reverse("memory:consolidate", args=["group/proj"]).encode() not in resp.content


@pytest.mark.django_db
def test_consolidate_admin_enqueues_and_redirects(client, admin_user):
    MemoryObservation.objects.create(repo_id="group/proj", category=ObservationCategory.PITFALL, content="p" * 20)
    client.force_login(admin_user)
    with (
        patch("memory.views.site_settings", _ss(memory_enabled=True)),
        patch("memory.views.consolidate_memory_task") as task_mock,
    ):
        resp = client.post(reverse("memory:consolidate", args=["group/proj"]))
    task_mock.enqueue.assert_called_once_with("group/proj")
    assert resp.status_code == 302
    assert resp.url == reverse("memory:detail", args=["group/proj"])
    msgs = [str(m) for m in get_messages(resp.wsgi_request)]
    assert any("queued" in m.lower() for m in msgs)


@pytest.mark.django_db
def test_consolidate_no_op_when_no_pending_observations(client, admin_user):
    # A repo with a document but zero pending observations: the task would no-op, so the view
    # must neither enqueue nor claim success — it reports there is nothing to do instead.
    RepositoryMemory.objects.create(repo_id="group/proj", content="# Memory")
    MemoryObservation.objects.create(
        repo_id="group/proj",
        category=ObservationCategory.WORKFLOW,
        content="w" * 20,
        status=ObservationStatus.CONSOLIDATED,
    )
    client.force_login(admin_user)
    with (
        patch("memory.views.site_settings", _ss(memory_enabled=True)),
        patch("memory.views.consolidate_memory_task") as task_mock,
    ):
        resp = client.post(reverse("memory:consolidate", args=["group/proj"]))
    task_mock.enqueue.assert_not_called()
    assert resp.status_code == 302
    msgs = [str(m) for m in get_messages(resp.wsgi_request)]
    assert any("nothing to consolidate" in m.lower() for m in msgs)


@pytest.mark.django_db
def test_consolidate_reports_a_document_the_task_would_refuse(client, admin_user):
    # Document but no entries: the task refuses this round, so a green "queued" toast would send
    # the admin away believing it ran. The view must name the repair instead.
    RepositoryMemory.objects.create(repo_id="group/proj", content="## Pitfalls\n- a legacy fact")
    MemoryObservation.objects.create(repo_id="group/proj", category=ObservationCategory.PITFALL, content="p" * 20)
    client.force_login(admin_user)
    with (
        patch("memory.views.site_settings", _ss(memory_enabled=True)),
        patch("memory.views.consolidate_memory_task") as task_mock,
    ):
        resp = client.post(reverse("memory:consolidate", args=["group/proj"]))
    task_mock.enqueue.assert_not_called()
    assert resp.status_code == 302
    msgs = [str(m) for m in get_messages(resp.wsgi_request)]
    assert any("backfill_memory_entries" in m for m in msgs)


@pytest.mark.django_db
def test_consolidate_denies_member(client, member_user):
    client.force_login(member_user)
    with patch("memory.views.consolidate_memory_task") as task_mock:
        resp = client.post(reverse("memory:consolidate", args=["group/proj"]))
    assert resp.status_code == 403
    task_mock.enqueue.assert_not_called()


@pytest.mark.django_db
def test_consolidate_rejects_get(client, admin_user):
    client.force_login(admin_user)
    resp = client.get(reverse("memory:consolidate", args=["group/proj"]))
    assert resp.status_code == 405


@pytest.mark.django_db
def test_consolidate_no_op_when_memory_disabled(client, admin_user):
    client.force_login(admin_user)
    with (
        patch("memory.views.site_settings", _ss(memory_enabled=False)),
        patch("memory.views.consolidate_memory_task") as task_mock,
    ):
        resp = client.post(reverse("memory:consolidate", args=["group/proj"]))
    task_mock.enqueue.assert_not_called()
    assert resp.status_code == 302
    msgs = [str(m) for m in get_messages(resp.wsgi_request)]
    assert any("disabled" in m.lower() for m in msgs)


@pytest.mark.django_db
def test_list_filters_repos_to_viewable(client, member_user):
    MemoryObservation.objects.create(repo_id="ok/repo", category=ObservationCategory.PITFALL, content="c" * 20)
    MemoryObservation.objects.create(repo_id="hidden/repo", category=ObservationCategory.PITFALL, content="c" * 20)
    client.force_login(member_user)

    with patch("memory.views.viewable_repo_ids", new=MagicMock(side_effect=lambda user, ids: {"ok/repo"})):
        resp = client.get(reverse("memory:list"))

    repo_ids = [row["repo_id"] for row in resp.context["page_obj"]]
    assert repo_ids == ["ok/repo"]


@pytest.mark.django_db
def test_detail_hidden_repo_404(client, member_user):
    MemoryObservation.objects.create(repo_id="hidden/repo", category=ObservationCategory.PITFALL, content="c" * 20)
    client.force_login(member_user)

    with patch("memory.views.can_view", new=MagicMock(return_value=False)):
        resp = client.get(reverse("memory:detail", args=["hidden/repo"]))

    assert resp.status_code == 404


@pytest.mark.django_db
def test_list_search_filters_by_repo_id(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/alpha", content="# Memory\nx")
    RepositoryMemory.objects.create(repo_id="group/beta", content="# Memory\nx")
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"), {"q": "alph"})
    assert [r["repo_id"] for r in resp.context["page_obj"]] == ["group/alpha"]


@pytest.mark.django_db
def test_list_whitespace_search_is_ignored(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/alpha", content="# Memory\nx")
    RepositoryMemory.objects.create(repo_id="group/beta", content="# Memory\nx")
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"), {"q": "   "})
    assert {r["repo_id"] for r in resp.context["page_obj"]} == {"group/alpha", "group/beta"}
    assert resp.context["search_query"] == ""
    assert resp.context["has_active_filters"] is False


@pytest.mark.django_db
def test_list_no_search_matches_shows_filtered_empty_state(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/alpha", content="# Memory\nx")
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"), {"q": "nomatchxyz"})
    assert list(resp.context["page_obj"]) == []
    assert resp.context["has_active_filters"] is True
    assert b"No repositories match your search" in resp.content


@pytest.mark.django_db
def test_list_status_document_filter(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/has-doc", content="# Memory\nx")
    MemoryObservation.objects.create(repo_id="group/no-doc", category=ObservationCategory.PITFALL, content="c" * 20)
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"), {"status": "document"})
    assert [r["repo_id"] for r in resp.context["page_obj"]] == ["group/has-doc"]


@pytest.mark.django_db
def test_list_status_no_document_filter(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/has-doc", content="# Memory\nx")
    MemoryObservation.objects.create(repo_id="group/no-doc", category=ObservationCategory.PITFALL, content="c" * 20)
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"), {"status": "no_document"})
    assert [r["repo_id"] for r in resp.context["page_obj"]] == ["group/no-doc"]


@pytest.mark.django_db
def test_list_status_pending_filter(client, member_user):
    MemoryObservation.objects.create(repo_id="group/pending", category=ObservationCategory.PITFALL, content="c" * 20)
    MemoryObservation.objects.create(
        repo_id="group/done",
        category=ObservationCategory.PITFALL,
        content="c" * 20,
        status=ObservationStatus.CONSOLIDATED,
    )
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"), {"status": "pending"})
    assert [r["repo_id"] for r in resp.context["page_obj"]] == ["group/pending"]


@pytest.mark.django_db
def test_list_invalid_status_shows_all(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/a", content="# Memory\nx")
    MemoryObservation.objects.create(repo_id="group/b", category=ObservationCategory.PITFALL, content="c" * 20)
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"), {"status": "bogus"})
    assert {r["repo_id"] for r in resp.context["page_obj"]} == {"group/a", "group/b"}
    assert resp.context["current_status"] == ""


@pytest.mark.django_db
def test_list_paginates_repositories(client, member_user):
    for i in range(26):
        RepositoryMemory.objects.create(repo_id=f"group/repo-{i:02d}", content="# Memory\nx")
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"))
    assert resp.context["is_paginated"] is True
    assert len(resp.context["page_obj"].object_list) == 25
    resp2 = client.get(reverse("memory:list"), {"page": "2"})
    assert len(resp2.context["page_obj"].object_list) == 1


@pytest.mark.django_db
def test_list_search_and_status_combined(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/alpha-doc", content="# Memory\nx")
    MemoryObservation.objects.create(repo_id="group/alpha-obs", category=ObservationCategory.PITFALL, content="c" * 20)
    RepositoryMemory.objects.create(repo_id="group/beta-doc", content="# Memory\nx")
    client.force_login(member_user)
    resp = client.get(reverse("memory:list"), {"q": "alpha", "status": "document"})
    assert [r["repo_id"] for r in resp.context["page_obj"]] == ["group/alpha-doc"]


@pytest.mark.django_db
def test_list_search_respects_viewable(client, member_user):
    MemoryObservation.objects.create(repo_id="ok/match", category=ObservationCategory.PITFALL, content="c" * 20)
    MemoryObservation.objects.create(repo_id="hidden/match", category=ObservationCategory.PITFALL, content="c" * 20)
    client.force_login(member_user)
    with patch("memory.views.viewable_repo_ids", new=MagicMock(side_effect=lambda user, ids: {"ok/match"})):
        resp = client.get(reverse("memory:list"), {"q": "match"})
    assert [r["repo_id"] for r in resp.context["page_obj"]] == ["ok/match"]


@pytest.mark.django_db
def test_list_htmx_returns_results_fragment(client, member_user):
    RepositoryMemory.objects.create(repo_id="group/alpha", content="# Memory\nx")
    client.force_login(member_user)
    full = client.get(reverse("memory:list"))
    assert "memory/list.html" in [t.name for t in full.templates]
    frag = client.get(reverse("memory:list"), HTTP_HX_REQUEST="true")
    names = [t.name for t in frag.templates]
    assert "memory/_list_results.html" in names
    assert "memory/list.html" not in names


@pytest.mark.django_db
def test_a_service_account_sees_only_the_memory_of_repositories_its_list_names(client, service_account):
    for slug in ("acme/listed", "acme/unlisted"):
        RepositoryCatalog.objects.create(
            provider="gitlab",
            slug=slug,
            name=slug.split("/")[-1],
            default_branch="main",
            html_url=f"https://example/{slug}",
            synced_at=timezone.now(),
        )
        MemoryObservation.objects.create(repo_id=slug, category=ObservationCategory.PITFALL, content="c" * 20)
    ServiceAccountRepository.objects.add(service_account, "acme/listed")
    client.force_login(service_account)

    with (
        patch("memory.views.can_view", new=can_view),
        patch("memory.views.viewable_repo_ids", new=viewable_repo_ids),
        patch("codebase.authorization._enqueue_sync"),
    ):
        listing = client.get(reverse("memory:list"))
        listed = client.get(reverse("memory:detail", args=["acme/listed"]))
        unlisted = client.get(reverse("memory:detail", args=["acme/unlisted"]))

    assert [row["repo_id"] for row in listing.context["page_obj"]] == ["acme/listed"]
    assert (listed.status_code, unlisted.status_code) == (200, 404)
