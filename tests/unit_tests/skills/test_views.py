from __future__ import annotations

import io
import logging
import zipfile
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.urls import reverse

import pytest
from bs4 import BeautifulSoup
from skills.models import Skill, SkillScope
from skills.storage import SkillArchive

from accounts.models import User
from core.models import SiteConfiguration
from tests.unit_tests.conftest import write_skill

pytestmark = pytest.mark.django_db

LIST_URL = reverse("skills:list")
UPLOAD_URL = reverse("skills:upload")
CHECK_URL = reverse("skills:upload_check")
UPLOADED_PAGES = ("detail", "files", "models", "usage", "download", "delete")


def _post_zip(client, url: str, content: bytes, version=None, *, scope: str = "global"):
    data = {"zip": SimpleUploadedFile("demo.zip", content, content_type="application/zip"), "scope": scope}
    if version is not None:
        data |= {"replaces_skill": version.skill_id, "replaces_digest": version.archive_digest}
    return client.post(url, data)


def _answer(response, scope: str = "global") -> dict:
    """What the form shows for ``scope``, with why nothing was stored."""
    body = response.json()
    return body["answers"][scope] | {"failure": body["failure"]}


def _soup(html: str | bytes) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def _text(html: str | bytes) -> str:
    return " ".join(_soup(html).get_text().split())


def _rows(client) -> list[str]:
    return [_text(str(row)) for row in _soup(client.get(LIST_URL).content).select(".skill-row")]


@pytest.fixture
def personal(upload, member_user) -> Skill:
    member_user.name = "Marta Silva"
    member_user.save()
    return upload("private", owner=member_user)


@pytest.fixture
def other_client(client, other_user):
    client.force_login(other_user)
    return client


class TestList:
    def test_members_and_admins_see_the_same_skills_and_only_admins_the_actions(
        self, admin_client, member_client, skill_roots, upload
    ):
        write_skill(skill_roots[0], "plan", "Plans a change")
        skill = upload("demo", description="Deploys the app")
        actions = {
            f"{UPLOAD_URL}?scope=global",
            reverse("skills:download", kwargs={"pk": skill.pk}),
            reverse("skills:delete", kwargs={"pk": skill.pk}),
        }
        for client, expected in ((admin_client, actions), (member_client, set())):
            soup = _soup(client.get(LIST_URL).content)
            rows = soup.select(".skill-row")
            assert [row.select_one(".schedule-row__link")["href"] for row in rows] == [
                reverse("skills:detail", kwargs={"pk": skill.pk}),
                reverse("skills:detail", kwargs={"name": "plan"}),
            ]
            assert [row.select_one(".skill-row__owner").get_text(strip=True) for row in rows] == [
                "Everyone",
                "DBuilt in",
            ]
            assert {link["href"] for link in soup.select("main a")} & actions == expected
            assert bool(soup.select("main form")) is bool(expected)

    def test_a_shadowed_skill_is_counted_and_says_so(self, admin_client, member_client, skill_roots, upload):
        write_skill(skill_roots[0], "plan", "built-in")
        upload("plan", description="Our plan")

        for client in (admin_client, member_client):
            ours, builtin = _rows(client)
            assert ("Replaces DAIV’s built-in plan." in ours) is (client is admin_client)
            assert "Shadowed" not in ours
            assert "Shadowed" in builtin
            assert "Doesn’t load: an admin’s skill replaces it." in builtin
            assert "1 shadowed" in _text(client.get(LIST_URL).content)

    def test_an_upload_without_its_files_gives_its_reason_and_no_download(
        self, admin_client, skill_roots, upload, lose_files
    ):
        write_skill(skill_roots[0], "plan", "built-in")
        skill = upload("plan")
        lose_files(skill)

        ours, builtin = _rows(admin_client)

        assert "Doesn’t load: its files are missing." in ours
        assert "Replaces" not in ours
        assert "Shadowed" not in ours + builtin
        assert "Doesn’t load" not in builtin
        download = reverse("skills:download", kwargs={"pk": skill.pk})
        assert download not in admin_client.get(LIST_URL).content.decode()
        assert admin_client.get(download).status_code == 404

    def test_the_model_shows_to_admins_only(self, admin_client, member_client, skill_roots):
        write_skill(skill_roots[0], "init", "Sets up")
        config = SiteConfiguration.objects.get_instance()
        config.agent_skill_models = {"init": "openrouter:anthropic/claude-opus-5-5"}
        config.save()

        assert "claude-opus-5-5" in _rows(admin_client)[0]
        assert "claude-opus-5-5" not in _rows(member_client)[0]

    def test_a_page_holds_twenty_skills(self, member_client, skill_roots):
        for number in range(21):
            write_skill(skill_roots[0], f"skill-{number:02}", "x")

        assert len(_rows(member_client)) == 20
        assert "21 skills" in _text(member_client.get(LIST_URL).content)


class TestMember:
    def test_reads_a_skill_s_page_without_the_count_the_actions_or_the_admin_tabs(self, member_client, upload):
        skill = upload(extra_files={"scripts/foo.py": b"x"})

        response = member_client.get(reverse("skills:detail", kwargs={"pk": skill.pk}))

        assert "invocation" not in _text(response.content)
        assert [tab["url"] for tab in response.context["skill_tabs"]] == [
            reverse(f"skills:{page}", kwargs={"pk": skill.pk}) for page in ("detail", "files")
        ]
        for page in ("download", "delete"):
            assert reverse(f"skills:{page}", kwargs={"pk": skill.pk}) not in response.content.decode()
        assert member_client.get(reverse("skills:files", kwargs={"pk": skill.pk})).status_code == 200

    def test_may_change_no_shared_skill(self, member_client, upload, build_skill_zip):
        skill = upload(description="v1")
        content = build_skill_zip(description="v2")

        refused = [
            _post_zip(member_client, UPLOAD_URL, content, skill.version),
            _post_zip(member_client, UPLOAD_URL, content, skill.version, scope="user"),
            _post_zip(member_client, UPLOAD_URL, b"not a zip"),
            _post_zip(member_client, CHECK_URL, content),
            *(
                member_client.get(reverse(f"skills:{page}", kwargs={"pk": skill.pk}))
                for page in ("models", "usage", "download", "delete")
            ),
            member_client.post(reverse("skills:delete", kwargs={"pk": skill.pk})),
        ]

        assert [response.status_code for response in refused] == [403] * len(refused)
        assert all("demo" not in _text(response.content) for response in refused)
        assert Skill.objects.get().description == "v1"

    @pytest.mark.parametrize("page", ["models", "usage"])
    def test_is_refused_the_admin_tabs_of_a_built_in_skill(self, member_client, page):
        assert member_client.get(reverse(f"skills:{page}", kwargs={"name": "plan"})).status_code == 403

    def test_a_skill_page_needs_a_session(self, client):
        for url in (
            LIST_URL,
            UPLOAD_URL,
            "/dashboard/skills/plan/",
            *(reverse(f"skills:{page}", kwargs={"name": "plan"}) for page in ("detail", "files", "models", "usage")),
            *(reverse(f"skills:{page}", kwargs={"pk": 1}) for page in UPLOADED_PAGES),
        ):
            assert client.get(url).status_code == 302


class TestOldAddress:
    @pytest.mark.parametrize("page", ["detail", "files", "models", "usage"])
    @pytest.mark.parametrize("is_uploaded", [True, False])
    def test_leads_to_the_same_tab_of_the_uploaded_skill_else_the_built_in_one(
        self, admin_client, skill_roots, upload, page, is_uploaded
    ):
        write_skill(skill_roots[0], "code-review", "built-in")
        address = {"pk": upload("code-review").pk} if is_uploaded else {"name": "code-review"}
        tab = "" if page == "detail" else f"{page}/"

        response = admin_client.get(f"/dashboard/skills/code-review/{tab}")

        assert (response.status_code, response.url) == (302, reverse(f"skills:{page}", kwargs=address))

    @pytest.mark.parametrize("name", ["nope", "house-style", "private"])
    def test_leads_nowhere_for_a_skill_without_a_page(self, admin_client, member_client, skill_roots, personal, name):
        write_skill(skill_roots[1], "house-style", "mounted")

        for client in (admin_client, member_client):
            assert client.get(f"/dashboard/skills/{name}/").status_code == 404

    def test_takes_no_post(self, admin_client, upload):
        upload()

        assert admin_client.post("/dashboard/skills/demo/delete/").status_code in (404, 405)
        assert admin_client.post("/dashboard/skills/demo/").status_code == 405
        assert Skill.objects.exists()


class TestPage:
    def test_shows_the_skill_body_and_its_files(self, admin_client, upload):
        skill = upload(skill_md_extra_body="Hello body.", extra_files={"scripts/foo.py": b"print('hi')\n"})

        body = _text(admin_client.get(reverse("skills:detail", kwargs={"pk": skill.pk})).content)
        files = _text(admin_client.get(reverse("skills:files", kwargs={"pk": skill.pk})).content)

        assert "Hello body" in body
        assert "scripts/foo.py" in files
        assert "Hello body" not in files

    def test_of_a_shadowed_built_in_skill_and_of_the_upload_are_two(self, member_client, skill_roots, upload):
        write_skill(skill_roots[0], "plan", "built-in text")
        skill = upload("plan", description="our text")

        ours = _text(member_client.get(reverse("skills:detail", kwargs={"pk": skill.pk})).content)
        builtin = _text(member_client.get(reverse("skills:detail", kwargs={"name": "plan"})).content)

        assert "our text" in ours
        assert "replaces this one" not in ours
        assert "built-in text" in builtin
        assert "An admin’s skill named plan replaces this one." in builtin

    def test_of_an_upload_without_its_files_says_who_can_bring_them_back(
        self, admin_client, member_client, upload, lose_files
    ):
        skill = upload()
        lose_files(skill)
        url = reverse("skills:detail", kwargs={"pk": skill.pk})

        admin, member = (client.get(url) for client in (admin_client, member_client))

        for response in (admin, member):
            assert "This skill’s files are missing, so no run loads it." in _text(response.content)
            assert reverse("skills:files", kwargs={"pk": skill.pk}) not in response.content.decode()
        assert _soup(admin.content).select_one(".notice a")["href"] == f"{UPLOAD_URL}?scope=global"
        assert _soup(member.content).select_one(".notice a") is None
        assert "An admin can upload it again." in _text(member.content)
        assert reverse("skills:download", kwargs={"pk": skill.pk}) not in admin.content.decode()

    @pytest.mark.parametrize("page", ["detail", "files", "models"])
    def test_of_a_damaged_zip_is_missing_and_logged(self, admin_client, upload, media, caplog, page):
        skill = upload()
        key = SkillArchive.key(skill.archive_digest)
        media.delete(key)
        media.save(key, ContentFile(b"damaged"))

        with caplog.at_level(logging.ERROR, logger="daiv.skills"):
            assert admin_client.get(reverse(f"skills:{page}", kwargs={"pk": skill.pk})).status_code == 404

        assert "The files of skill 'demo' can't be read for its page" in caplog.text

    def test_every_tab_links_the_others_and_marks_the_current_one(self, admin_client, upload):
        address = {"pk": upload().pk}

        response = admin_client.get(reverse("skills:files", kwargs=address))

        tabs = response.context["skill_tabs"]
        assert [tab["url"] for tab in tabs] == [
            reverse(f"skills:{page}", kwargs=address) for page in ("detail", "files", "models", "usage")
        ]
        assert [tab["current"] for tab in tabs] == [False, True, False, False]


class TestPersonal:
    def test_its_owner_reads_and_changes_it(self, member_client, personal):
        response = member_client.get(reverse("skills:detail", kwargs={"pk": personal.pk}))

        assert [tab["url"] for tab in response.context["skill_tabs"]] == [
            reverse(f"skills:{page}", kwargs={"pk": personal.pk}) for page in ("detail", "files")
        ]
        links = {link["href"] for link in _soup(response.content).select("main a")}
        assert {reverse(f"skills:{page}", kwargs={"pk": personal.pk}) for page in ("download", "delete")} <= links
        assert "own skill" not in _text(response.content)
        assert "(unknown)" not in _text(response.content)
        download = member_client.get(reverse("skills:download", kwargs={"pk": personal.pk}))
        assert b"".join(download.streaming_content) == SkillArchive.load(personal.archive_digest).content

    def test_an_admin_reads_whose_it_is_and_gets_no_control_and_no_models_tab(self, admin_client, personal):
        response = admin_client.get(reverse("skills:detail", kwargs={"pk": personal.pk}))

        assert "Marta Silva’s own skill. Only Marta Silva can change it." in _text(response.content)
        assert [tab["url"] for tab in response.context["skill_tabs"]] == [
            reverse(f"skills:{page}", kwargs={"pk": personal.pk}) for page in ("detail", "files", "usage")
        ]
        for page in ("download", "delete", "models"):
            assert reverse(f"skills:{page}", kwargs={"pk": personal.pk}) not in response.content.decode()

    def test_an_admin_is_refused_every_change(self, admin_client, personal, build_skill_zip):
        content = build_skill_zip(skill_name="private", description="v2")
        delete = reverse("skills:delete", kwargs={"pk": personal.pk})

        refused = [
            admin_client.get(reverse("skills:download", kwargs={"pk": personal.pk})),
            admin_client.get(delete),
            admin_client.post(delete),
            _post_zip(admin_client, UPLOAD_URL, content, personal.version, scope="user"),
            _post_zip(admin_client, UPLOAD_URL, content, personal.version),
        ]

        assert [response.status_code for response in refused] == [403] * len(refused)
        assert [skill.description for skill in Skill.objects.all()] == [personal.description]

    def test_nobody_opens_or_posts_to_its_models(self, admin_client, member_client, other_client, personal):
        url = reverse("skills:models", kwargs={"pk": personal.pk})

        for client in (admin_client, member_client, other_client):
            assert (client.get(url).status_code, client.post(url).status_code) == (404, 404)

    def test_its_owner_is_refused_its_usage(self, member_client, personal):
        assert member_client.get(reverse("skills:usage", kwargs={"pk": personal.pk})).status_code == 403

    def test_another_member_finds_nothing_at_any_address(self, other_client, personal):
        answers = [other_client.get(reverse(f"skills:{page}", kwargs={"pk": personal.pk})) for page in UPLOADED_PAGES]
        answers.append(other_client.post(reverse("skills:delete", kwargs={"pk": personal.pk})))

        assert [answer.status_code for answer in answers] == [404] * len(answers)
        assert Skill.objects.filter(pk=personal.pk).exists()
        assert "private" not in _text(other_client.get(LIST_URL).content)

    def test_without_its_files_says_who_can_bring_them_back(self, admin_client, member_client, personal, lose_files):
        lose_files(personal)
        url = reverse("skills:detail", kwargs={"pk": personal.pk})

        admin, member = (_soup(client.get(url).content) for client in (admin_client, member_client))

        assert "Marta Silva can upload it again." in admin.get_text()
        assert admin.select_one("main .notice a") is None
        assert member.select_one("main .notice a")["href"] == UPLOAD_URL

    def test_a_shadowed_one_says_why_in_its_row_and_on_its_page(
        self, admin_client, member_client, member_user, skill_roots, upload
    ):
        write_skill(skill_roots[0], "plan", "built-in")
        mine = upload("plan", owner=member_user)

        row = _rows(member_client)[0]
        page = _text(member_client.get(reverse("skills:detail", kwargs={"pk": mine.pk})).content)

        assert "Shadowed" in row
        assert "Doesn’t load: DAIV has a built-in skill with this name." in row
        assert "so yours doesn’t load. To use yours, rename it and upload it again." in page
        assert "To use yours" not in _text(admin_client.get(reverse("skills:detail", kwargs={"pk": mine.pk})).content)

    def test_the_list_names_each_owner_and_gives_only_the_owner_a_menu(self, admin_client, member_client, personal):
        [admins] = _rows(admin_client)
        [members] = _rows(member_client)

        assert "Marta Silva" in admins
        assert "Delete" not in admins
        assert "You" in members
        soup = _soup(member_client.get(LIST_URL).content)
        replace = next(link for link in soup.select(".card__menu-item") if "Replace…" in link.get_text())
        assert replace["href"] == UPLOAD_URL

    def test_two_skills_of_one_name_have_a_dialog_each(self, admin_client, admin_user, upload):
        upload("notes")
        upload("notes", owner=admin_user)

        dialogs = _soup(admin_client.get(LIST_URL).content).select("dialog.confirm-dialog[id^=delete-skill]")

        assert len({dialog["id"] for dialog in dialogs}) == 2

    def test_the_list_invites_a_person_without_one(self, member_client, skill_roots, upload, member_user):
        invitation = "You haven’t added a skill of your own."
        soup = _soup(member_client.get(LIST_URL).content)
        assert invitation in soup.get_text()
        assert soup.select_one(".skill-invite a")["href"].endswith("/customization/agent-skills/")

        upload("mine", owner=member_user)
        assert invitation not in _text(member_client.get(LIST_URL).content)

    def test_the_list_says_when_the_person_has_the_most(self, member_client, member_user, fill_skills):
        fill_skills(member_user)

        assert "Delete one to upload another." in _text(member_client.get(LIST_URL).content)

    def test_its_owner_deletes_it(self, member_client, personal):
        response = member_client.post(reverse("skills:delete", kwargs={"pk": personal.pk}), follow=True)

        assert "Deleted private." in _text(response.content)
        assert not Skill.objects.exists()


class TestCheck:
    def test_describes_the_zip_and_stores_nothing(self, admin_client, skill_roots, build_skill_zip):
        content = build_skill_zip(description="Deploys the app", extra_files={"a.md": b"x"})

        answer = _answer(_post_zip(admin_client, CHECK_URL, content))

        result = _text(answer["result"])
        assert answer["passed"]
        for part in ("demo.zip", "2 files", f"{len(content)} bytes", "Deploys the app"):
            assert part in result
        assert (answer["notices"], answer["button"], answer["failure"]) == ("", "Upload", "")
        assert not Skill.objects.exists()

    def test_answers_an_admin_for_each_scope_and_a_member_for_theirs(
        self, admin_client, member_client, skill_roots, upload, build_skill_zip
    ):
        write_skill(skill_roots[0], "demo", "built-in")
        shared = upload()

        admin = _post_zip(admin_client, CHECK_URL, build_skill_zip()).json()["answers"]
        member = _post_zip(member_client, CHECK_URL, build_skill_zip(), scope="user").json()["answers"]

        assert (admin["user"]["button"], admin["global"]["button"]) == ("Upload anyway", "Replace for everyone")
        assert str(shared.pk) in admin["global"]["notices"]
        assert "replaces_skill" not in admin["user"]["notices"]
        assert member == {"user": admin["user"]}

    def test_a_limit_refuses_the_person_s_own_and_not_the_one_for_everyone(
        self, admin_client, admin_user, skill_roots, build_skill_zip, fill_skills
    ):
        fill_skills(admin_user, size_bytes=1024**2)

        answers = _post_zip(admin_client, CHECK_URL, build_skill_zip()).json()["answers"]

        assert not answers["user"]["passed"]
        assert not answers["user"]["zip_at_fault"]
        alert = _soup(answers["user"]["result"]).select_one('[role="alert"]')
        assert "You have 50 skills, the most one person can have." in alert.get_text()
        assert (answers["user"]["notices"], answers["global"]["passed"]) == ("", True)

        Skill.objects.filter(name="own-2").update(size_bytes=2 * 1024**2)
        replacing = _post_zip(admin_client, CHECK_URL, build_skill_zip(skill_name="own-1")).json()["answers"]
        assert "over 50 MB in total" in _text(replacing["user"]["result"])

    def test_a_refusal_is_an_alert_that_escapes_the_zip_s_names(self, admin_client, skill_roots):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("demo/<img src=x onerror=alert(1)>.exe", b"x")

        answer = _answer(_post_zip(admin_client, CHECK_URL, buffer.getvalue()))

        alert = _soup(answer["result"]).select_one('[role="alert"]')
        assert not answer["passed"]
        assert alert.select_one("img") is None
        assert alert.select_one("code").get_text() == "demo/<img src=x onerror=alert(1)>.exe"

    @pytest.mark.parametrize("content", [b"", b"not a zip"])
    def test_refuses_what_is_no_zip(self, admin_client, content):
        answer = _answer(_post_zip(admin_client, CHECK_URL, content))

        assert "This isn’t a ZIP file, or it’s damaged." in _text(answer["result"])

    def test_answers_a_post_without_a_file(self, admin_client):
        response = admin_client.post(CHECK_URL)

        assert response.status_code == 200
        assert not _answer(response)["passed"]


class TestUpload:
    def test_the_form_opens_with_nothing_to_upload(self, admin_client):
        soup = _soup(admin_client.get(UPLOAD_URL).content)

        assert soup.select_one("form.zip-form button[type=submit]").has_attr("disabled")

    @pytest.mark.parametrize(("query", "scope"), [("", "user"), ("?scope=global", "global"), ("?scope=x", "user")])
    def test_the_form_asks_an_admin_whom_it_is_for(self, admin_client, query, scope):
        soup = _soup(admin_client.get(UPLOAD_URL + query).content)

        assert [radio["value"] for radio in soup.select('input[name="scope"]')] == ["user", "global"]
        assert [radio["value"] for radio in soup.select('input[name="scope"][checked]')] == [scope]
        assert f"'{scope}')" in soup.select_one("form.zip-form")["x-data"]

    def test_the_form_tells_a_member_whose_runs_load_it(self, member_client):
        soup = _soup(member_client.get(f"{UPLOAD_URL}?scope=global").content)

        assert not soup.select('input[name="scope"]')
        assert "'user')" in soup.select_one("form.zip-form")["x-data"]
        assert "Only your runs load the ones you upload." in soup.get_text()

    @pytest.mark.parametrize("scope", [{}, {"scope": "user"}])
    def test_a_member_s_is_their_own(self, member_client, member_user, skill_roots, build_skill_zip, scope):
        response = member_client.post(UPLOAD_URL, {"zip": SimpleUploadedFile("demo.zip", build_skill_zip()), **scope})

        skill = Skill.objects.get()
        assert (skill.scope, skill.user) == (SkillScope.USER, member_user)
        assert response.json() == {"url": reverse("skills:detail", kwargs={"pk": skill.pk})}
        assert [str(message) for message in get_messages(response.wsgi_request)] == [
            "Uploaded demo. Runs that start from now on load it."
        ]

    def test_one_whose_name_is_taken_is_stored_and_says_it_does_not_load(
        self, member_client, skill_roots, build_skill_zip
    ):
        write_skill(skill_roots[0], "demo", "built-in")

        response = _post_zip(member_client, UPLOAD_URL, build_skill_zip(), scope="user")

        assert "url" in response.json()
        assert [str(message) for message in get_messages(response.wsgi_request)] == [
            "Uploaded demo. It doesn’t load, because its name is taken."
        ]

    def test_a_person_s_own_is_replaced_as_the_check_showed_and_the_namesake_stays(
        self, member_client, member_user, admin_user, upload, build_skill_zip
    ):
        mine, theirs = upload(owner=member_user), upload(owner=admin_user)
        content = build_skill_zip(description="v2")

        answer = _answer(_post_zip(member_client, CHECK_URL, content, scope="user"), "user")
        shown = {field["name"]: field["value"] for field in _soup(answer["notices"]).select("input[type=hidden]")}
        unseen = _answer(_post_zip(member_client, UPLOAD_URL, content, scope="user"), "user")
        member_client.post(UPLOAD_URL, {"zip": SimpleUploadedFile("demo.zip", content), "scope": "user", **shown})

        assert answer["button"] == "Replace demo"
        assert "Someone changed demo" in _text(unseen["failure"])
        assert Skill.objects.get(pk=mine.pk).description == "v2"
        assert Skill.objects.get(pk=theirs.pk).description == theirs.description

    def test_over_a_limit_reached_since_the_check_stores_nothing_and_says_so(
        self, member_client, member_user, skill_roots, build_skill_zip, fill_skills
    ):
        fill_skills(member_user)

        answer = _answer(_post_zip(member_client, UPLOAD_URL, build_skill_zip(), scope="user"), "user")

        assert not answer["passed"]
        assert "You have 50 skills" in answer["result"]
        assert Skill.objects.count() == 50

    @pytest.mark.parametrize("scope", ["user", "global"])
    def test_a_link_in_the_zip_is_refused_for_either_scope(self, admin_client, skill_roots, scope):
        link = zipfile.ZipInfo("demo/link.md")
        link.external_attr = 0o120777 << 16
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(link, "/etc/passwd")

        answer = _answer(_post_zip(admin_client, UPLOAD_URL, buffer.getvalue(), scope=scope), scope)

        assert answer["zip_at_fault"]
        assert "demo/link.md is a link or points outside the folder." in _text(answer["result"])
        assert not Skill.objects.exists()

    def test_stores_the_skill_and_leads_to_its_page(self, admin_client, skill_roots, build_skill_zip):
        response = _post_zip(admin_client, UPLOAD_URL, build_skill_zip())

        skill = Skill.objects.get(name="demo")
        assert response.json() == {"url": reverse("skills:detail", kwargs={"pk": skill.pk})}
        assert [str(message) for message in get_messages(response.wsgi_request)] == [
            "Uploaded demo. Runs that start from now on load it."
        ]

    def test_replaces_the_version_the_check_showed(self, admin_client, upload, build_skill_zip):
        upload(description="v1")
        Skill.objects.update(uploaded_by=User.objects.create_user("ana", "ana@x.test", "x", name="Ana Reis"))
        content = build_skill_zip(description="v2")

        answer = _answer(_post_zip(admin_client, CHECK_URL, content))
        shown = {field["name"]: field["value"] for field in _soup(answer["notices"]).select("input[type=hidden]")}
        response = admin_client.post(
            UPLOAD_URL, {"zip": SimpleUploadedFile("demo.zip", content), "scope": "global", **shown}
        )

        assert answer["button"] == "Replace for everyone"
        assert "Ana Reis uploaded the current version on" in _text(answer["notices"])
        assert "url" in response.json()
        assert Skill.objects.get().description == "v2"

    @pytest.mark.parametrize("change", ["replaced", "deleted", "unnamed"])
    def test_over_a_skill_changed_since_the_check_stores_nothing_and_shows_what_is_there_now(
        self, admin_client, upload, build_skill_zip, change
    ):
        seen = upload(description="v1").version
        if change == "replaced":
            upload(description="v2")
        elif change == "deleted":
            Skill.objects.all().delete()
        before = list(Skill.objects.values())

        answer = _answer(
            _post_zip(
                admin_client, UPLOAD_URL, build_skill_zip(description="v3"), None if change == "unnamed" else seen
            )
        )

        assert answer["passed"]
        assert "Someone changed demo while you were here." in _text(answer["failure"])
        assert list(Skill.objects.values()) == before
        digests = [field["value"] for field in _soup(answer["notices"]).select('[name="replaces_digest"]')]
        assert digests == [skill["archive_digest"] for skill in before]

    @pytest.mark.parametrize("error", [OSError("disk full"), DatabaseError("gone")])
    def test_that_can_t_be_stored_says_so_and_is_logged(
        self, admin_client, skill_roots, build_skill_zip, caplog, error
    ):
        with patch("skills.services.SkillArchive.store", side_effect=error):
            answer = _answer(_post_zip(admin_client, UPLOAD_URL, build_skill_zip()))

        assert answer["passed"]
        assert answer["failure"] == "Couldn’t save the skill. Try again."
        assert [record.levelname for record in caplog.records if record.name == "daiv.skills"] == ["ERROR"]

    def test_of_a_refused_zip_answers_like_the_check(self, admin_client):
        answer = _answer(_post_zip(admin_client, UPLOAD_URL, b"not a zip"))

        assert not answer["passed"]
        assert "damaged" in answer["result"]

    def test_over_a_members_personal_skill_makes_a_shared_one_beside_it(self, admin_client, personal, build_skill_zip):
        before = Skill.objects.filter(pk=personal.pk).values().get()

        check = _answer(_post_zip(admin_client, CHECK_URL, build_skill_zip(skill_name="private")))
        _post_zip(admin_client, UPLOAD_URL, build_skill_zip(skill_name="private"))

        assert check["button"] == "Upload"
        assert "1 member has their own private" in _text(check["notices"])
        assert Skill.objects.shared().get(name="private").pk != personal.pk
        assert Skill.objects.filter(pk=personal.pk).values().get() == before


class TestDelete:
    @pytest.mark.parametrize("page", ["list", "detail"])
    def test_asks_in_a_dialog_that_posts_to_the_delete_endpoint(self, admin_client, upload, page):
        skill, _ = upload("demo"), upload("other")
        url = LIST_URL if page == "list" else reverse("skills:detail", kwargs={"pk": skill.pk})

        soup = _soup(admin_client.get(url).content)

        delete_url = reverse("skills:delete", kwargs={"pk": skill.pk})
        link = soup.select_one(f'a[href="{delete_url}"]')
        assert "$refs.confirmDialog.showModal()" in link["@click.prevent"]
        dialog = link.find_parent(attrs={"x-data": True}).select_one('dialog[x-ref="confirmDialog"]')
        assert "Runs that start from now on" in dialog.select_one(".confirm-dialog__body").get_text()
        assert dialog.select_one("[autofocus]").get_text(strip=True) == "Cancel"
        assert dialog.select_one('form[method="post"]')["action"] == delete_url

    def test_the_page_without_a_script_asks_first(self, admin_client, upload):
        response = admin_client.get(reverse("skills:delete", kwargs={"pk": upload().pk}))

        assert "Are you sure you want to delete demo?" in _text(response.content)
        assert Skill.objects.exists()

    def test_removes_the_skill(self, admin_client, upload):
        response = admin_client.post(reverse("skills:delete", kwargs={"pk": upload().pk}), follow=True)

        assert response.redirect_chain == [(LIST_URL, 302)]
        assert "Deleted demo." in _text(response.content)
        assert not Skill.objects.exists()

    def test_an_unknown_skill_is_missing(self, admin_client):
        assert admin_client.post(reverse("skills:delete", kwargs={"pk": 404})).status_code == 404


def test_download_serves_the_original_zip(admin_client, upload, build_skill_zip):
    response = admin_client.get(reverse("skills:download", kwargs={"pk": upload().pk}))

    assert response["Content-Type"].startswith("application/zip")
    assert "demo.zip" in response["Content-Disposition"]
    assert b"".join(response.streaming_content) == build_skill_zip()
