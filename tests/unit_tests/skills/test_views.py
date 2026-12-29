from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.timesince import timesince

import pytest
from bs4 import BeautifulSoup
from skills.models import Skill, SkillInvocation
from skills.storage import SkillArchive

from tests.unit_tests.conftest import write_skill


@pytest.mark.django_db
def test_list_renders_with_uploaded_skill(client, admin_user, upload):
    upload(description="A demo skill")
    client.force_login(admin_user)

    resp = client.get(reverse("skills:list"))

    assert resp.status_code == 200
    assert b"demo" in resp.content
    assert b"A demo skill" in resp.content


@pytest.mark.django_db
def test_list_denies_member(client, member_user):
    client.force_login(member_user)
    resp = client.get(reverse("skills:list"))
    assert resp.status_code == 403


@pytest.mark.django_db
def test_upload_get_renders_full_page(client, admin_user):
    client.force_login(admin_user)
    resp = client.get(reverse("skills:upload"))
    assert resp.status_code == 200
    # Full-page render via base_app.html includes the breadcrumb nav and a form.
    assert b"app-breadcrumb" in resp.content
    assert b"<form" in resp.content
    # No modal overlay scaffolding remains.
    assert b"close-skills-modal" not in resp.content


@pytest.mark.django_db
def test_upload_post_happy_path(client, admin_user, skill_roots, build_skill_zip):
    client.force_login(admin_user)
    data = build_skill_zip(skill_name="demo")
    uploaded = SimpleUploadedFile("demo.zip", data, content_type="application/zip")
    resp = client.post(reverse("skills:upload"), data={"zip": uploaded})
    assert resp.status_code == 302
    assert resp.url == reverse("skills:list")
    assert Skill.objects.filter(name="demo").exists()
    msgs = [str(m) for m in get_messages(resp.wsgi_request)]
    assert any("demo" in m for m in msgs)


@pytest.mark.django_db
def test_upload_post_validation_error_re_renders_full_page(client, admin_user, skill_roots):
    client.force_login(admin_user)
    uploaded = SimpleUploadedFile("bad.zip", b"not a zip", content_type="application/zip")
    resp = client.post(reverse("skills:upload"), data={"zip": uploaded})
    assert resp.status_code == 200
    assert b"app-breadcrumb" in resp.content
    assert b"<form" in resp.content


@pytest.mark.django_db
def test_upload_collision_re_renders_with_conflict_banner(client, admin_user, upload, build_skill_zip):
    client.force_login(admin_user)
    upload(description="v1")

    data_v2 = build_skill_zip(skill_name="demo", description="v2")
    uploaded = SimpleUploadedFile("demo.zip", data_v2, content_type="application/zip")
    resp = client.post(reverse("skills:upload"), data={"zip": uploaded, "force": ""})

    assert resp.status_code == 200
    assert b"already exists" in resp.content.lower() or b"replace" in resp.content.lower()
    # The hidden force input flips to true so the resubmit overwrites.
    assert b'name="force" value="true"' in resp.content
    # The existing skill is not yet replaced.
    assert Skill.objects.get(name="demo").description == "v1"


@pytest.mark.django_db
def test_no_page_promises_to_keep_a_deleted_or_replaced_skill(client, admin_user, upload, build_skill_zip):
    upload()
    client.force_login(admin_user)
    zip_file = SimpleUploadedFile("demo.zip", build_skill_zip(), content_type="application/zip")

    pages = [
        client.get(reverse("skills:list")),
        client.get(reverse("skills:detail", args=["demo"])),
        client.get(reverse("skills:delete", args=["demo"])),
        client.post(reverse("skills:upload"), data={"zip": zip_file, "force": ""}),
    ]

    for page in pages:
        text = page.content.decode().lower()
        assert "demo" in text
        assert "recycle" not in text
        assert "24 hours" not in text


@pytest.mark.django_db
def test_upload_with_force_overwrites(client, admin_user, upload, build_skill_zip):
    client.force_login(admin_user)
    upload(description="v1")

    data_v2 = build_skill_zip(skill_name="demo", description="v2")
    uploaded = SimpleUploadedFile("demo.zip", data_v2, content_type="application/zip")
    resp = client.post(reverse("skills:upload"), data={"zip": uploaded, "force": "true"})

    assert resp.status_code == 302
    assert resp.url == reverse("skills:list")
    assert Skill.objects.get(name="demo").description == "v2"


@pytest.mark.django_db
def test_replaced_skill_shows_last_upload_date(client, admin_user, upload, build_skill_zip):
    upload()
    Skill.objects.update(uploaded_at=timezone.now() - timedelta(days=400))
    skill = upload()
    Skill.objects.update(modified=timezone.now() + timedelta(days=400))
    last_upload = date_format(timezone.localtime(skill.uploaded_at), "DATETIME_FORMAT")
    client.force_login(admin_user)

    listing = client.get(reverse("skills:list")).content.decode()
    detail = client.get(reverse("skills:detail", args=["demo"])).content.decode()
    uploaded = SimpleUploadedFile("demo.zip", build_skill_zip(), content_type="application/zip")
    conflict = client.post(reverse("skills:upload"), data={"zip": uploaded}).content.decode()

    assert f"Uploaded {timesince(skill.uploaded_at)} ago" in listing
    assert last_upload in detail
    assert f"on {last_upload}." in conflict


@pytest.mark.django_db
def test_delete_get_renders_full_page(client, admin_user, upload):
    upload()
    client.force_login(admin_user)

    resp = client.get(reverse("skills:delete", args=["demo"]))
    assert resp.status_code == 200
    assert b"app-breadcrumb" in resp.content
    assert b"demo" in resp.content
    assert b"<form" in resp.content


@pytest.mark.django_db
@pytest.mark.parametrize("page", ["list", "detail"])
def test_delete_asks_in_a_dialog_that_posts_to_the_delete_endpoint(client, admin_user, upload, page):
    for name in ("demo", "other"):
        upload(name)
    client.force_login(admin_user)

    url = reverse("skills:list") if page == "list" else reverse("skills:detail", args=["demo"])
    soup = BeautifulSoup(client.get(url).content, "html.parser")

    delete_url = reverse("skills:delete", args=["demo"])
    link = soup.select_one(f'a[href="{delete_url}"]')
    assert "$refs.confirmDialog.showModal()" in link["@click.prevent"]
    dialog = link.find_parent(attrs={"x-data": True}).select_one('dialog[x-ref="confirmDialog"]')
    assert "Runs that start from now on" in dialog.select_one(".confirm-dialog__body").get_text()
    assert dialog.select_one("[autofocus]").get_text(strip=True) == "Cancel"
    form = dialog.select_one('form[method="post"]')
    assert form["action"] == delete_url
    assert form.select_one(".confirm-dialog__button--danger").get("formmethod") is None


@pytest.mark.django_db
def test_delete_post_removes_skill(client, admin_user, upload):
    upload()
    client.force_login(admin_user)

    resp = client.post(reverse("skills:delete", args=["demo"]))
    assert resp.status_code == 302
    assert resp.url == reverse("skills:list")
    assert not Skill.objects.filter(name="demo").exists()
    msgs = [str(m) for m in get_messages(resp.wsgi_request)]
    assert any("demo" in m for m in msgs)


@pytest.mark.django_db
def test_delete_post_unknown_name_returns_404(client, admin_user, skill_roots):
    client.force_login(admin_user)
    resp = client.post(reverse("skills:delete", args=["does-not-exist"]))
    assert resp.status_code == 404


@pytest.mark.django_db
def test_delete_post_member_denied(client, member_user, upload):
    upload()
    client.force_login(member_user)
    resp = client.post(reverse("skills:delete", args=["demo"]))
    assert resp.status_code == 403


@pytest.mark.django_db
def test_upload_get_denies_member(client, member_user, skill_roots):
    client.force_login(member_user)
    resp = client.get(reverse("skills:upload"))
    assert resp.status_code == 403


@pytest.mark.django_db
def test_download_denies_member(client, member_user, upload):
    upload()
    client.force_login(member_user)
    resp = client.get(reverse("skills:download", args=["demo"]))
    assert resp.status_code == 403


@pytest.mark.django_db
def test_detail_shows_skill_body_and_tree(client, admin_user, upload):
    upload(
        skill_name="demo",
        description="A demo skill",
        skill_md_extra_body="Hello body.",
        extra_files={"scripts/foo.py": b"print('hi')\n"},
    )
    client.force_login(admin_user)

    resp = client.get(reverse("skills:detail", args=["demo"]))
    assert resp.status_code == 200
    assert b"demo" in resp.content
    assert b"A demo skill" in resp.content
    assert b"Hello body" in resp.content

    files = client.get(reverse("skills:files", args=["demo"]))
    assert files.status_code == 200
    assert b"scripts/foo.py" in files.content
    assert b"Hello body" not in files.content


@pytest.mark.django_db
def test_detail_404_for_unknown_name(client, admin_user, skill_roots):
    client.force_login(admin_user)
    resp = client.get(reverse("skills:detail", args=["nope"]))
    assert resp.status_code == 404


@pytest.mark.django_db
def test_download_serves_original_zip(client, admin_user, upload, build_skill_zip):
    upload()
    client.force_login(admin_user)

    resp = client.get(reverse("skills:download", args=["demo"]))
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("application/zip")
    assert "attachment" in resp["Content-Disposition"]
    assert "demo.zip" in resp["Content-Disposition"]
    body = b"".join(resp.streaming_content)
    assert body == build_skill_zip()


@pytest.mark.django_db
def test_upload_allows_overriding_builtin(client, admin_user, skill_roots, build_skill_zip):
    write_skill(skill_roots[0], "demo", "built-in")
    client.force_login(admin_user)
    data = build_skill_zip(description="my override")
    uploaded = SimpleUploadedFile("demo.zip", data, content_type="application/zip")
    resp = client.post(reverse("skills:upload"), data={"zip": uploaded})
    assert resp.status_code == 302
    assert Skill.objects.get(name="demo").description == "my override"


@pytest.mark.django_db
@pytest.mark.parametrize(("root", "instead"), [(0, "DAIV’s built-in"), (1, "installed on the server"), (None, None)])
def test_an_upload_whose_files_are_missing_keeps_a_page_that_says_so(
    admin_client, skill_roots, upload, media, root, instead
):
    if root is not None:
        write_skill(skill_roots[root], "security-audit", "x")
    media.delete(SkillArchive.key(upload("security-audit").archive_digest))

    resp = admin_client.get(reverse("skills:detail", args=["security-audit"]))

    text = " ".join(BeautifulSoup(resp.content, "html.parser").get_text().split())
    assert "files are missing" in text
    for phrase in ("DAIV’s built-in", "installed on the server"):
        assert (phrase in text) is (phrase == instead)
    assert reverse("skills:files", args=["security-audit"]) not in [tab["url"] for tab in resp.context["skill_tabs"]]
    assert reverse("skills:download", args=["security-audit"]) not in resp.content.decode()
    assert admin_client.get(reverse("skills:download", args=["security-audit"])).status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize("tab", ["detail", "files", "models"])
def test_a_damaged_zip_has_no_page_and_is_logged(admin_client, upload, media, caplog, tab):
    key = SkillArchive.key(upload().archive_digest)
    media.delete(key)
    media.save(key, ContentFile(b"damaged"))

    with caplog.at_level(logging.ERROR, logger="daiv.skills"):
        assert admin_client.get(reverse(f"skills:{tab}", args=["demo"])).status_code == 404

    assert "The files of skill 'demo' can't be read for its page" in caplog.text


@pytest.mark.django_db
def test_an_upload_over_a_skill_changed_meanwhile_asks_again(client, admin_user, upload, build_skill_zip):
    seen = upload(description="v1")
    client.force_login(admin_user)
    uploaded = SimpleUploadedFile("demo.zip", build_skill_zip(description="v3"), content_type="application/zip")

    with patch("skills.views.SkillUploadView._existing", side_effect=[seen, upload(description="v2")]):
        resp = client.post(reverse("skills:upload"), data={"zip": uploaded, "force": "true"})

    assert resp.status_code == 200
    assert b"Someone changed demo while you were here" in resp.content
    assert b'name="force" value="true"' in resp.content
    assert Skill.objects.get().description == "v2"


@pytest.mark.django_db
def test_a_personal_skill_has_no_shared_page_row_or_count(admin_client, upload, member_user):
    own = upload("private")
    Skill.objects.filter(pk=own.pk).update(scope="user", user=member_user)

    assert admin_client.get(reverse("skills:list")).context["custom_skills"] == []
    for page in ("detail", "files", "models", "download", "delete"):
        assert admin_client.get(reverse(f"skills:{page}", args=["private"])).status_code == 404
    assert admin_client.post(reverse("skills:delete", args=["private"])).status_code == 404
    assert Skill.objects.filter(pk=own.pk).exists()


@pytest.mark.django_db
def test_an_upload_over_a_members_personal_skill_makes_a_shared_one_beside_it(
    client, admin_user, member_user, skill_roots, build_skill_zip
):
    own = Skill.objects.create(
        name="demo", description="mine", scope="user", user=member_user, size_bytes=1, file_count=1
    )
    before = Skill.objects.filter(pk=own.pk).values().get()
    client.force_login(admin_user)
    uploaded = SimpleUploadedFile("demo.zip", build_skill_zip(), content_type="application/zip")

    resp = client.post(reverse("skills:upload"), data={"zip": uploaded})

    assert resp.status_code == 302
    assert Skill.objects.shared().get(name="demo").pk != own.pk
    assert Skill.objects.filter(pk=own.pk).values().get() == before


@pytest.mark.django_db
def test_a_member_cannot_replace_a_shared_skill(client, member_user, upload, build_skill_zip):
    upload(description="v1")
    client.force_login(member_user)
    uploaded = SimpleUploadedFile("demo.zip", build_skill_zip(description="v2"), content_type="application/zip")

    resp = client.post(reverse("skills:upload"), data={"zip": uploaded, "force": "true"})

    assert resp.status_code == 403
    assert Skill.objects.get().description == "v1"


class _SqlCounter:
    def __init__(self, table: str):
        self.table = table
        self.matched = 0

    def __call__(self, execute, sql, params, many, context):
        if self.table in sql:
            self.matched += 1
        return execute(sql, params, many, context)


@pytest.mark.django_db
def test_list_view_annotates_invocations_count(admin_client):
    from skills.models import SkillInvocation

    custom = Skill.objects.create(name="custom-one", description="x", size_bytes=10, file_count=1)
    # 2 invocations for the custom skill, 3 for a built-in named "plan".
    for _ in range(2):
        SkillInvocation.objects.create(
            name=custom.name, source=SkillInvocation.Source.GLOBAL, repo_slug="r", thread_id=uuid.uuid4()
        )
    for _ in range(3):
        SkillInvocation.objects.create(
            name="plan", source=SkillInvocation.Source.BUILTIN, repo_slug="r", thread_id=uuid.uuid4()
        )

    response = admin_client.get(reverse("skills:list"))
    assert response.status_code == 200

    custom_rows = response.context["custom_skills"]
    builtin_rows = response.context["builtin_skills"]

    assert next(s for s in custom_rows if s.name == "custom-one").invocations_count == 2
    assert next(s for s in builtin_rows if s["name"] == "plan")["invocations_count"] == 3


@pytest.mark.django_db
def test_list_view_aggregate_runs_once(admin_client):
    from django.db import connection

    Skill.objects.create(name="a", description="x", size_bytes=1, file_count=1)
    Skill.objects.create(name="b", description="x", size_bytes=1, file_count=1)

    # One aggregate query for invocations, on top of the existing list queries.
    _count_invocation_queries = _SqlCounter("skills_skillinvocation")
    with connection.execute_wrapper(_count_invocation_queries):
        admin_client.get(reverse("skills:list"))
    assert _count_invocation_queries.matched == 1


@pytest.mark.django_db
def test_upload_post_surfaces_storage_oserror(client, admin_user, skill_roots, build_skill_zip):
    """A storage failure must re-render the form with an inline error, not 500."""
    client.force_login(admin_user)
    data = build_skill_zip(skill_name="demo")
    uploaded = SimpleUploadedFile("demo.zip", data, content_type="application/zip")
    with patch("skills.services.SkillArchive.store", side_effect=OSError("disk full")):
        resp = client.post(reverse("skills:upload"), data={"zip": uploaded})
    assert resp.status_code == 200
    assert b"<form" in resp.content
    assert b"Could not save the skill" in resp.content


@pytest.mark.django_db
def test_full_admin_journey(client, admin_user, skill_roots, build_skill_zip):
    """Upload → list → detail → download → delete."""
    client.force_login(admin_user)

    data = build_skill_zip(skill_name="journey", description="end to end", extra_files={"scripts/foo.py": b"x"})
    uploaded = SimpleUploadedFile("journey.zip", data, content_type="application/zip")
    resp = client.post(reverse("skills:upload"), data={"zip": uploaded})
    assert resp.status_code == 302
    assert resp.url == reverse("skills:list")

    resp = client.get(reverse("skills:list"))
    assert resp.status_code == 200
    assert b"journey" in resp.content
    assert b"end to end" in resp.content

    resp = client.get(reverse("skills:detail", args=["journey"]))
    assert resp.status_code == 200

    resp = client.get(reverse("skills:download", args=["journey"]))
    assert resp.status_code == 200

    resp = client.post(reverse("skills:delete", args=["journey"]))
    assert resp.status_code == 302
    assert resp.url == reverse("skills:list")
    assert not Skill.objects.filter(name="journey").exists()


@pytest.mark.django_db
def test_detail_view_renders_builtin_without_a_row(admin_client, skill_roots):
    write_skill(skill_roots[0], "plan", "plan stuff")

    response = admin_client.get(reverse("skills:detail", args=["plan"]))

    page = response.context["skill"]
    assert (page.name, page.description, page.source) == ("plan", "plan stuff", SkillInvocation.Source.BUILTIN)


@pytest.mark.django_db
def test_detail_view_prefers_an_upload_over_the_builtin(admin_client, skill_roots, upload):
    write_skill(skill_roots[0], "plan", "built-in")
    upload("plan", description="my override")

    page = admin_client.get(reverse("skills:detail", args=["plan"])).context["skill"]

    assert (page.source, page.description) == (SkillInvocation.Source.GLOBAL, "my override")


@pytest.mark.django_db
def test_list_hides_shadowed_builtin_and_marks_override(admin_client, skill_roots, upload):
    write_skill(skill_roots[0], "plan", "built-in")
    upload("plan")

    context = admin_client.get(reverse("skills:list")).context

    assert "plan" not in {entry["name"] for entry in context["builtin_skills"]}
    assert [skill.overrides_builtin for skill in context["custom_skills"]] == [True]


@pytest.mark.django_db
def test_every_tab_links_the_others_and_marks_the_current_one(admin_client, upload):
    upload()

    response = admin_client.get(reverse("skills:files", args=["demo"]))

    tabs = response.context["skill_tabs"]
    assert [tab["url"] for tab in tabs] == [
        reverse(f"skills:{name}", args=["demo"]) for name in ("detail", "files", "models", "usage")
    ]
    assert [tab["current"] for tab in tabs] == [False, True, False, False]
    assert 'aria-current="page"' in response.content.decode()


@pytest.mark.django_db
def test_the_models_tab_counts_the_skill_s_entries(admin_client, upload):
    from core.models import SiteConfiguration

    upload()
    config = SiteConfiguration.objects.get_instance()
    config.agent_skill_models = {"demo": "openai:gpt-5.4"}
    config.save()

    response = admin_client.get(reverse("skills:detail", args=["demo"]))

    models_tab = next(tab for tab in response.context["skill_tabs"] if tab["url"].endswith("/models/"))
    assert models_tab["count"] == 1


@pytest.mark.django_db
def test_the_list_shows_a_skill_s_model_entry(admin_client, skill_roots, upload):
    from core.models import SiteConfiguration

    write_skill(skill_roots[0], "code-review", "built-in")
    upload()
    config = SiteConfiguration.objects.get_instance()
    config.agent_skill_models = {"demo": "openrouter:anthropic/claude-opus-5-5"}
    config.agent_subagent_models = {"cr-security": "openai:gpt-5.4"}
    config.save()

    response = admin_client.get(reverse("skills:list"))

    demo = next(skill for skill in response.context["custom_skills"] if skill.name == "demo")
    assert (demo.model, demo.subagent_models) == ("claude-opus-5-5", 0)
    code_review = next(skill for skill in response.context["builtin_skills"] if skill["name"] == "code-review")
    assert (code_review["model"], code_review["subagent_models"]) == ("", 1)


@pytest.mark.django_db
def test_the_list_pill_names_the_model_and_the_level(admin_client, upload):
    from core.models import SiteConfiguration

    upload()
    upload("lone")
    config = SiteConfiguration.objects.get_instance()
    config.agent_skill_models = {
        "demo": {"model": "openrouter:anthropic/claude-opus-5-5", "thinking_level": "high"},
        "lone": {"thinking_level": "xhigh"},
    }
    config.save()

    response = admin_client.get(reverse("skills:list"))

    labels = {skill.name: skill.model for skill in response.context["custom_skills"]}
    assert labels == {"demo": "claude-opus-5-5 · High", "lone": "Extra high"}
