import json
from datetime import time

from django.urls import reverse

import pytest
from bs4 import BeautifulSoup

from schedules.models import Frequency, ScheduledJob, ScheduleTemplate
from tests.unit_tests.chat.chat_pages import create_session


def _soup(response) -> BeautifulSoup:
    return BeautifulSoup(response.content, "html.parser")


@pytest.fixture
def template(admin_user):
    return ScheduleTemplate.objects.create(
        name="Nightly scan",
        description="Runs a security audit every night.",
        prompt="Scan the repo for vulnerabilities.",
        repos=[{"repo_id": "owner/repo", "ref": ""}],
        frequency=Frequency.DAILY,
        time=time(2, 0),
        created_by=admin_user,
    )


@pytest.mark.django_db
class TestTemplateAdminGating:
    @pytest.mark.parametrize(
        "url_name,needs_pk",
        [
            ("schedule_template_list", False),
            ("schedule_template_create", False),
            ("schedule_template_update", True),
            ("schedule_template_delete", True),
        ],
    )
    def test_member_forbidden(self, member_client, template, url_name, needs_pk):
        kwargs = {"pk": template.pk} if needs_pk else {}
        response = member_client.get(reverse(url_name, kwargs=kwargs))
        assert response.status_code == 403

    def test_admin_can_list(self, admin_client, template):
        response = admin_client.get(reverse("schedule_template_list"))
        assert response.status_code == 200
        assert template.name in response.content.decode()

    def test_admin_can_create(self, admin_client):
        response = admin_client.post(
            reverse("schedule_template_create"),
            data={
                "name": "Weekly audit",
                "description": "",
                "prompt": "Audit deps.",
                "repos": "[]",
                "frequency": Frequency.WEEKLY,
                "cron_expression": "",
                "time": "09:00",
                "days_of_week": ["1"],
                "intent": "watch-find",
            },
        )
        assert response.status_code == 302
        assert ScheduleTemplate.objects.filter(name="Weekly audit").exists()

    def test_admin_create_records_created_by(self, admin_client, admin_user):
        admin_client.post(
            reverse("schedule_template_create"),
            data={
                "name": "T",
                "description": "",
                "prompt": "p",
                "repos": "[]",
                "frequency": Frequency.DAILY,
                "cron_expression": "",
                "time": "09:00",
                "intent": "watch-find",
            },
        )
        tpl = ScheduleTemplate.objects.get(name="T")
        assert tpl.created_by == admin_user


@pytest.mark.django_db
class TestTemplateDeleteSafety:
    def test_deleting_template_does_not_affect_existing_schedule(self, admin_client, template, member_user):
        schedule = ScheduledJob.objects.create(
            user=member_user,
            name=template.name,
            prompt=template.prompt,
            repos=template.repos,
            frequency=template.frequency,
            time=template.time,
        )
        admin_client.post(reverse("schedule_template_delete", args=[template.pk]))
        assert not ScheduleTemplate.objects.filter(pk=template.pk).exists()
        assert ScheduledJob.objects.filter(pk=schedule.pk).exists()


@pytest.mark.django_db
class TestScheduleCreatePrefill:
    def test_unknown_template_pk_is_ignored(self, member_client):
        response = member_client.get(reverse("schedule_create") + "?template=99999")
        assert response.status_code == 200

    def test_non_integer_template_pk_is_ignored(self, member_client):
        response = member_client.get(reverse("schedule_create") + "?template=abc")
        assert response.status_code == 200

    def test_valid_template_prefills_form(self, member_client, template):
        response = member_client.get(reverse("schedule_create") + f"?template={template.pk}")
        assert response.status_code == 200
        body = response.content.decode()
        assert template.name in body
        assert template.prompt in body
        # The repo picker's hidden input must carry the JSON-serialized template repos
        # so Alpine seeds with the right chips — asserting on the repo_id substring
        # alone would pass even if the prefill wiring were lost (the id also appears
        # in the gallery's JSON payload).
        assert json.dumps(template.repos) in body

    @pytest.mark.parametrize(
        ("cadence", "shown"),
        [
            ({"frequency": Frequency.DAILY, "time": time(7, 30)}, "07:30"),
            ({"frequency": Frequency.HOURLY, "time": None}, "09:00"),
        ],
    )
    def test_a_template_s_time_wins_over_the_default(self, member_client, template, cadence, shown):
        ScheduleTemplate.objects.filter(pk=template.pk).update(**cadence)
        page = _soup(member_client.get(reverse("schedule_create") + f"?template={template.pk}"))
        assert page.select_one("#id_time")["value"] == shown

    def test_picker_hidden_when_no_templates(self, member_client):
        ScheduleTemplate.objects.all().delete()
        response = member_client.get(reverse("schedule_create"))
        assert "Start from template" not in response.content.decode()

    def test_picker_shown_when_templates_exist(self, member_client, template):
        response = member_client.get(reverse("schedule_create"))
        assert "Start from template" in response.content.decode()

    def test_picker_hidden_on_edit(self, member_client, member_user, template):
        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="X",
            prompt="p",
            repos=[{"repo_id": "a/b", "ref": ""}],
            frequency=Frequency.DAILY,
            time=time(9, 0),
        )
        response = member_client.get(reverse("schedule_detail", args=[schedule.pk]))
        assert "Start from template" not in response.content.decode()

    def test_custom_frequency_template_prefills_cron(self, member_client, admin_user):
        tpl = ScheduleTemplate.objects.create(
            name="Every six hours",
            prompt="Rollup.",
            repos=[{"repo_id": "a/b", "ref": ""}],
            frequency=Frequency.CUSTOM,
            cron_expression="0 */6 * * *",
            created_by=admin_user,
        )
        response = member_client.get(reverse("schedule_create") + f"?template={tpl.pk}")
        body = response.content.decode()
        assert "0 */6 * * *" in body

    def test_post_does_not_apply_template_prefill(self, member_client, template):
        response = member_client.post(
            reverse("schedule_create") + f"?template={template.pk}",
            data={
                "name": "User-chosen name",
                "prompt": "User-chosen prompt",
                "repos": json.dumps([{"repo_id": "user/repo", "ref": ""}]),
                "frequency": Frequency.DAILY,
                "cron_expression": "",
                "time": "10:00",
                "intent": "watch-find",
            },
        )
        assert response.status_code == 302
        job = ScheduledJob.objects.get(name="User-chosen name")
        assert job.prompt == "User-chosen prompt"
        assert job.repos == [{"repo_id": "user/repo", "ref": ""}]

    def test_malicious_template_param_does_not_leak_into_picker(self, member_client, template):
        response = member_client.get(reverse("schedule_create") + "?template=';alert(1)//")
        body = response.content.decode()
        assert "alert(1)" not in body


@pytest.mark.django_db
class TestScheduleTemplateFormConditionalClean:
    def test_non_custom_frequency_clears_cron_expression(self, admin_client):
        response = admin_client.post(
            reverse("schedule_template_create"),
            data={
                "name": "Switched",
                "description": "",
                "prompt": "p",
                "repos": "[]",
                "frequency": Frequency.DAILY,
                "cron_expression": "0 */6 * * *",
                "time": "09:00",
                "intent": "watch-find",
            },
        )
        assert response.status_code == 302
        tpl = ScheduleTemplate.objects.get(name="Switched")
        assert tpl.cron_expression == ""

    def test_hourly_frequency_clears_time(self, admin_client):
        response = admin_client.post(
            reverse("schedule_template_create"),
            data={
                "name": "Hourly tpl",
                "description": "",
                "prompt": "p",
                "repos": "[]",
                "frequency": Frequency.HOURLY,
                "cron_expression": "",
                "time": "09:00",
                "intent": "watch-find",
            },
        )
        assert response.status_code == 302
        tpl = ScheduleTemplate.objects.get(name="Hourly tpl")
        assert tpl.time is None


@pytest.mark.django_db
class TestTemplateFormDayChips:
    def test_template_form_has_day_chips(self, admin_client, admin_user):
        tpl = ScheduleTemplate.objects.create(
            name="Twice a week",
            prompt="p",
            frequency=Frequency.WEEKLY,
            time=time(2, 0),
            days_of_week=[2, 5],
            created_by=admin_user,
        )
        response = admin_client.get(reverse("schedule_template_update", kwargs={"pk": tpl.pk}))
        page = BeautifulSoup(response.content, "html.parser")

        chips = page.select("label.segmented-nav__item > input[name=days_of_week]")
        assert len(chips) == 7
        assert [chip["value"] for chip in chips if chip.has_attr("checked")] == ["2", "5"]
        assert page.select_one("input[name=run_at]") is None


@pytest.mark.django_db
class TestTemplateFormAgentPicker:
    def test_a_new_template_starts_on_each_repository_s_default(self, admin_client, admin_user):
        create_session(admin_user, agent_model="openrouter:z-ai/glm-5.4")

        picker = admin_client.get(reverse("schedule_template_create")).context["agent_picker"]

        assert picker.name == "Per repository"
        assert picker.recent_models == ["openrouter:z-ai/glm-5.4"]

    def test_update_reflects_saved_model_in_initial_display(self, admin_client, admin_user):
        tpl = ScheduleTemplate.objects.create(
            name="Audit",
            prompt="p",
            frequency=Frequency.DAILY,
            time=time(2, 0),
            agent_model="openrouter:anthropic/claude-opus-4.6",
            agent_thinking_level="high",
            created_by=admin_user,
        )
        response = admin_client.get(reverse("schedule_template_update", kwargs={"pk": tpl.pk}))
        assert response.status_code == 200
        picker = response.context["agent_picker"]
        assert (picker.name, picker.level_name) == ("claude-opus-4.6", "High")


@pytest.mark.django_db
def test_the_template_picker_names_and_caps_at_the_hand_off_limit(admin_client, monkeypatch):
    monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "3")

    page = " ".join(admin_client.get(reverse("schedule_template_create")).content.decode().split())

    assert "maxRepos: 3," in page and 'x-text="maxRepos">3<' in page
    assert "one run per repository · up to 3" in page


def _fields(page) -> list[str]:
    """The named fields of the page's main form, in document order, each once."""
    form = page.select_one("form[x-ref=form]")
    controls = page.select(f"[form={form['id']}][name], form[x-ref=form] [name]")
    return list(dict.fromkeys(control["name"] for control in controls))


@pytest.mark.django_db
class TestTemplateForm:
    def test_a_new_template_starts_without_a_time(self, admin_client):
        page = _soup(admin_client.get(reverse("schedule_template_create")))
        assert not page.select_one("#id_time").get("value")

    def test_it_shows_the_schedule_pages_fields_in_the_same_order(self, admin_client, template):
        edit = _soup(admin_client.get(reverse("schedule_template_update", args=[template.pk])))
        schedule = _soup(admin_client.get(reverse("schedule_create")))

        saved = [name for name in _fields(edit) if name in ScheduleTemplate.SCHEDULE_FIELDS]
        assert saved == [name for name in _fields(schedule) if name in ScheduleTemplate.SCHEDULE_FIELDS]
        assert set(saved) == set(ScheduleTemplate.SCHEDULE_FIELDS)
        assert {"sandbox_environment", "mcp_servers", "subscribers", "run_at", "__repo_required_guard"}.isdisjoint(
            _fields(edit)
        )

    def test_a_rejected_save_keeps_the_stored_name_around_the_form(self, admin_client, template):
        response = admin_client.post(
            reverse("schedule_template_update", args=[template.pk]), data={"name": "Renamed", "frequency": "daily"}
        )
        page = _soup(response)

        assert page.select_one("#id_name")["value"] == "Renamed"
        assert page.select_one(f"#delete-template-{template.pk} h2").get_text() == "Delete Nightly scan?"


@pytest.mark.django_db
class TestTemplateList:
    def test_a_row_names_its_details_and_owner(self, admin_client, admin_user, template):
        ScheduleTemplate.objects.filter(pk=template.pk).update(agent_model="openrouter:anthropic/claude-opus-4.6")

        row = _soup(admin_client.get(reverse("schedule_template_list"))).select_one(".mcp-row")

        assert row.select_one(".schedule-row__meta").get_text() == "Daily at 02:00 · owner/repo · claude-opus-4.6"
        assert "You" in row.select_one(".mcp-row__owner").get_text()

    def test_a_row_without_an_owner_leaves_the_slot_empty(self, admin_client, template):
        ScheduleTemplate.objects.filter(pk=template.pk).update(created_by=None)

        row = _soup(admin_client.get(reverse("schedule_template_list"))).select_one(".mcp-row")

        assert row.select_one(".mcp-row__owner").get_text(strip=True) == ""

    def test_a_row_uses_edits_and_deletes_the_template(self, admin_client, template):
        row = _soup(admin_client.get(reverse("schedule_template_list"))).select_one(".mcp-row")
        delete_url = reverse("schedule_template_delete", args=[template.pk])

        assert row.select_one(".schedule-row__run")["href"] == f"{reverse('schedule_create')}?template={template.pk}"
        edit, delete = row.select(".card__menu-item")
        assert edit["href"] == reverse("schedule_template_update", args=[template.pk])
        assert delete["href"] == f"{delete_url}?next={reverse('schedule_template_list')}"
        assert row.select_one("dialog form[method=post]")["action"] == delete_url

    def test_the_summary_counts_every_page(self, admin_client, admin_user):
        ScheduleTemplate.objects.bulk_create(
            ScheduleTemplate(name=f"T{i}", prompt="p", time=time(9, 0), created_by=admin_user) for i in range(26)
        )

        page = _soup(admin_client.get(reverse("schedule_template_list")))

        assert page.select_one(".list-summary").get_text(strip=True) == "26 templates"
        assert len(page.select(".mcp-row")) == 25


@pytest.mark.django_db
class TestScheduleCreateViewTemplateContext:
    """`ScheduleCreateView` serializes templates via `to_picker_dict`."""

    @pytest.fixture
    def tpl(self, admin_user):
        return ScheduleTemplate.objects.create(
            name="Weekly audit",
            description="Weekly dependency audit.",
            prompt="Do the thing.",
            repos=[{"repo_id": "owner/repo", "ref": "main"}],
            frequency=Frequency.WEEKLY,
            time=time(9, 0),
            agent_model="openrouter:anthropic/claude-opus-4.6",
            agent_thinking_level="high",
            created_by=admin_user,
        )

    def test_context_uses_full_payload_shape(self, member_client, tpl):
        response = member_client.get(reverse("schedule_create"))
        assert response.status_code == 200
        [row] = response.context["schedule_templates"]
        assert row["id"] == tpl.id
        assert row["frequency_summary"] == "Weekly at 09:00"
        assert row["agent_model"] == "openrouter:anthropic/claude-opus-4.6"
        assert row["agent_thinking_level"] == "high"
        assert row["repos"] == [{"repo_id": "owner/repo", "ref": "main"}]
        assert "prompt" not in row

    def test_context_empty_when_no_templates(self, member_client):
        response = member_client.get(reverse("schedule_create"))
        assert response.status_code == 200
        assert response.context["schedule_templates"] == []


@pytest.mark.django_db
class TestScheduleFormGalleryWiring:
    """The create form offers the gallery, and its trigger, only when templates exist."""

    @pytest.fixture
    def tpl(self, admin_user):
        return ScheduleTemplate.objects.create(
            name="Nightly scan",
            description="Runs nightly.",
            prompt="Scan.",
            frequency=Frequency.DAILY,
            time=time(2, 0),
            created_by=admin_user,
        )

    def test_create_renders_trigger_and_gallery_when_templates_exist(self, member_client, tpl):
        response = member_client.get(reverse("schedule_create"))
        body = response.content.decode()
        assert "schedule-templates-data" in body
        assert "Browse templates" in body
        assert "open-template-gallery" in body

    def test_create_omits_trigger_when_no_templates(self, member_client):
        response = member_client.get(reverse("schedule_create"))
        body = response.content.decode()
        assert "schedule-templates-data" not in body
        assert "Browse templates" not in body

    def test_edit_omits_trigger_and_gallery(self, member_client, member_user, tpl):
        schedule = ScheduledJob(
            user=member_user,
            name="Existing",
            prompt="Hi.",
            repos=[{"repo_id": "o/r", "ref": ""}],
            frequency=Frequency.DAILY,
            time=time(3, 0),
        )
        schedule.compute_next_run()
        schedule.save()
        response = member_client.get(reverse("schedule_detail", kwargs={"pk": schedule.pk}))
        body = response.content.decode()
        assert "schedule-templates-data" not in body
        assert "Browse templates" not in body
