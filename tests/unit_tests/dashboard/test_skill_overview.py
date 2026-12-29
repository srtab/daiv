from __future__ import annotations

import uuid
from datetime import timedelta

from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import has_vary_header

import pytest
from bs4 import BeautifulSoup
from skills.models import DisabledBuiltinSkill, Skill, SkillInvocation
from skills.storage import SkillArchive

from core.models import LoadStatus
from tests.unit_tests.conftest import write_skill

pytestmark = pytest.mark.django_db

MODEL_FACT = "The run’s model"


def _url(skill: Skill | str, **query) -> str:
    address = {"name": skill} if isinstance(skill, str) else {"pk": skill.pk}
    return reverse("skills:detail", kwargs=address, query=query or None)


def _words(element) -> str:
    return " ".join(element.get_text(" ", strip=True).split())


def _page(client, skill: Skill | str, **query) -> BeautifulSoup:
    response = client.get(_url(skill, **query))
    assert response.status_code == 200
    return BeautifulSoup(response.content, "html.parser")


def _pane(client, skill: Skill | str, path: str):
    response = client.get(_url(skill, file=path), headers={"HX-Request": "true"})
    return BeautifulSoup(response.content, "html.parser").select_one("#open-file")


class TestFacts:
    @staticmethod
    def _facts(client, skill: Skill | str) -> dict[str, str]:
        facts = {}
        for fact in _page(client, skill).select("dl.key-facts > div"):
            name = _words(fact.dt)
            facts[name] = _words(fact.dd.select_one("code, .agent-pill__name") or fact.dd)
        return facts

    def test_of_an_own_skill(self, member_client, personal):
        today = timezone.localdate()
        facts = self._facts(member_client, personal)

        assert facts.pop("Added by").startswith("You, ")
        assert str(today.year) in _words(_page(member_client, personal).select_one("dl.key-facts"))
        assert facts == {"Run it": "/private", "Loads in": "Your runs", "Model": MODEL_FACT, "Used": "Never"}

    def test_of_another_person_s_the_owner_is_named_and_the_command_is_not_offered(self, admin_client, personal):
        facts = self._facts(admin_client, personal)

        assert facts.pop("Added by").startswith("Marta Silva, ")
        assert facts == {"Loads in": "Marta Silva’s runs", "Model": MODEL_FACT}

    def test_of_an_admin_s_own_one_leave_the_uses_to_the_usage_tab(self, admin_client, admin_user, upload):
        facts = self._facts(admin_client, upload("notes", owner=admin_user))

        assert facts["Loads in"] == "Your runs"
        assert "Used" not in facts

    def test_of_a_shared_one_only_an_admin_reads_the_model(self, admin_client, member_client, upload):
        skill = upload("demo")

        admin, member = self._facts(admin_client, skill), self._facts(member_client, skill)

        assert admin.pop("Added by").startswith("You, ")
        assert not member.pop("Added by").startswith("You")
        assert member == {"Run it": "/demo", "Loads in": "Everyone’s runs"}
        assert admin == member | {"Model": MODEL_FACT}

    def test_of_a_built_in_one_and_of_one_whose_admin_left(self, member_client, skill_roots, upload):
        write_skill(skill_roots[0], "init", "x")
        skill = upload("demo")
        Skill.objects.update(uploaded_by=None)

        assert self._facts(member_client, "init")["Added by"] == "DAIV, built in"
        assert self._facts(member_client, skill)["Added by"].startswith("An admin, ")

    def test_of_a_disabled_one_offer_the_command_to_whoever_can_turn_it_on(
        self, admin_client, member_client, skill_roots, personal
    ):
        write_skill(skill_roots[0], "init", "x")
        DisabledBuiltinSkill.objects.create(name="init")
        Skill.objects.update(status=LoadStatus.DISABLED)

        assert self._facts(admin_client, "init")["Run it"] == "/init"
        assert "Run it" not in self._facts(member_client, "init")
        assert self._facts(member_client, personal)["Run it"] == "/private"
        for skill in ("init", personal):
            assert self._facts(member_client, skill)["Loads in"] == "No runs"

    def test_of_one_that_can_t_load_offer_no_command(
        self, admin_client, member_client, member_user, skill_roots, upload, lose_files, personal
    ):
        write_skill(skill_roots[0], "init", "x")
        shadowed = upload("init", owner=member_user)
        lose_files(personal)
        upload("init")

        for client, skill in ((member_client, shadowed), (member_client, personal), (admin_client, "init")):
            facts = self._facts(client, skill)
            assert facts["Loads in"] == "No runs"
            assert "Run it" not in facts

    def test_of_one_named_like_a_command_of_daiv_s_offer_no_command(self, member_client, member_user, upload):
        assert "Run it" not in self._facts(member_client, upload("help", owner=member_user))

    def test_count_the_owner_s_uses_of_30_days(self, member_client, member_user, other_user, personal, upload):
        def use(skill: Skill, *, days_ago: int = 0) -> None:
            source = SkillInvocation.Source.PERSONAL
            row = SkillInvocation.objects.create(
                name=skill.name, source=source, repo_slug="r", thread_id=uuid.uuid4(), skill=skill
            )
            SkillInvocation.objects.filter(pk=row.pk).update(created=timezone.now() - timedelta(days=days_ago))

        use(upload("private", owner=other_user))
        use(personal, days_ago=40)
        assert self._facts(member_client, personal)["Used"] == "Not in 30 days"

        use(personal)
        assert self._facts(member_client, personal)["Used"] == "1 time in 30 days"


class TestWhatItDoes:
    @staticmethod
    def _section(client, skill: Skill | str):
        return _page(client, skill).select_one("[aria-labelledby=skill-does-title]")

    def test_with_a_summary_shows_it_then_the_description_and_the_phrases(self, member_client, upload):
        quoted = ", ".join(f'\\"ask {n}\\"' for n in range(6))
        skill = upload("demo", description=f'"Use for {quoted}."', metadata={"summary": "Deploys the app."})

        section = self._section(member_client, skill)

        assert _words(section.select_one(".skill-overview__text")) == "Deploys the app."
        assert "ask 0" in _words(section.select_one("details"))
        phrases = section.select(".skill-ask__phrases > li")
        assert [_words(phrase) for phrase in phrases] == [*(f"“ask {n}”" for n in range(6)), "+2 more"]
        assert [phrase.has_attr("x-cloak") for phrase in phrases[:6]] == [False] * 4 + [True] * 2

    def test_without_one_shows_the_description_alone(self, member_client, upload):
        skill = upload("demo", description="Use when asked to 'do it'")

        section = self._section(member_client, skill)

        assert _words(section.select_one(".line-clamp-3")) == "Use when asked to 'do it'"
        assert not section.select("details, .skill-ask")

    @pytest.mark.parametrize(
        ("description", "phrases"),
        [
            ("Says “curly one”, \"straight\" and 'single'.", ["curly one", "straight"]),
            ("Says 'plan it', 'don't rush' or the skill's own.", ["plan it", "don't rush"]),
            ("The user's team's words.", []),
            ('Twice "same" and "same,".', ["same"]),
            ('Asks "..." then "go on".', ["go on"]),
            ('Asks "x" or "run it".', ["run it"]),
            ("Asks 'x' or 'run it'.", ["run it"]),
        ],
        ids=["double-win", "single", "apostrophes", "once-each", "punctuation", "short", "short-single"],
    )
    def test_the_phrases_are_what_the_description_quotes(self, member_client, skill_roots, description, phrases):
        folder = skill_roots[0] / "init"
        folder.mkdir()
        text = f"---\nname: init\ndescription: >-\n  {description}\nmetadata:\n  summary: Sets up\n---\n\nBody\n"
        (folder / "SKILL.md").write_text(text)

        section = self._section(member_client, "init")

        assert [_words(phrase) for phrase in section.select(".skill-ask__phrases > li")] == [f"“{p}”" for p in phrases]
        assert bool(section.select(".skill-ask")) is bool(phrases)


class TestFiles:
    @pytest.fixture
    def skill(self, upload) -> Skill:
        files = {
            "references/a.md": b"# A\n\n<script>alert(1)</script>\n",
            "scripts/run.py": b"print('<b>')\n",
            "data.txt": b"\0\1\2",
            "logo.svg": b"<svg/>",
        }
        return upload("demo", skill_md_extra_body="Hello **body**.", extra_files=files)

    def test_skill_md_is_open_and_every_file_is_listed(self, member_client, skill):
        page = _page(member_client, skill)

        files = page.select("[data-file]")
        assert [file["data-file"] for file in files] == [
            "SKILL.md",
            "data.txt",
            "logo.svg",
            "references/a.md",
            "scripts/run.py",
        ]
        assert [file["data-file"] for file in files if file.get("aria-current") == "true"] == ["SKILL.md"]
        assert page.select_one("#open-file strong").get_text() == "body"
        assert "name: demo" not in page.select_one("#open-file").get_text()

    def test_the_page_loads_the_scripts_it_calls(self, member_client, skill):
        scripts = {script["src"].rpartition("/")[2] for script in _page(member_client, skill).select("script[src]")}

        assert scripts >= {
            "agent-picker.js",
            "fetch-html.js",
            "file-viewer.js",
            "session-actions.js",
            "skill-overview.js",
            "skill-switch.js",
        }

    def test_the_address_opens_a_file(self, member_client, skill):
        page = _page(member_client, skill, file="scripts/run.py")

        assert page.select_one("#open-file code").get_text() == "print('<b>')\n"
        assert page.select_one("[aria-current=true][data-file]")["data-file"] == "scripts/run.py"

    def test_a_script_gets_the_open_file_alone(self, member_client, skill):
        response = member_client.get(_url(skill, file="references/a.md"), headers={"HX-Request": "true"})

        assert "<html" not in response.content.decode()
        assert has_vary_header(response, "HX-Request")
        pane = _pane(member_client, skill, "references/a.md")
        assert pane["data-path"] == "references/a.md"
        assert "<script>alert(1)</script>" in pane.get_text()
        assert not pane.select("script")

    def test_an_image_shows_through_img_and_binary_data_as_its_size(self, member_client, skill):
        image = _pane(member_client, skill, "logo.svg").select_one("img")

        assert image["src"] == reverse("skills:raw", kwargs={"pk": skill.pk, "path": "logo.svg"})
        assert _words(_pane(member_client, skill, "data.txt").select_one(".file-pane__note")) == "3 bytes"

    def test_an_image_whose_name_no_address_can_hold_is_its_size_and_its_alt_text(self, member_client, upload):
        skill = upload("demo", skill_md_extra_body="![Alt text](a%0ab.png)", extra_files={"a\nb.png": b"\x89PNG\0"})

        assert _words(_pane(member_client, skill, "a\nb.png").select_one(".file-pane__note")) == "5 bytes"
        pane = _page(member_client, skill).select_one("#open-file")
        assert "Alt text" in pane.get_text()
        assert not pane.select("img")

    def test_one_that_can_t_be_read_says_so_and_leaves_the_others(self, member_client, skill_roots, tmp_path):
        write_skill(skill_roots[0], "init", "x")
        (skill_roots[0] / "init" / "gone.md").symlink_to(tmp_path / "nowhere.md")

        page = _page(member_client, "init")

        assert [file["data-file"] for file in page.select("[data-file]")] == ["SKILL.md", "gone.md"]
        assert "Couldn’t open this file." not in page.select_one("#open-file").get_text()
        assert "Couldn’t open this file." in _pane(member_client, "init", "gone.md").get_text()

    @pytest.mark.parametrize("path", ["nope.md", "../demo/SKILL.md"])
    def test_an_unknown_path_says_so_in_place(self, member_client, skill, path):
        page = _page(member_client, skill, file=path)

        assert "Couldn’t open this file." in page.select_one("#open-file").get_text()
        assert len(page.select("[data-file]")) == 5

    def test_a_damaged_zip_says_so_in_place_and_keeps_the_page(self, member_client, media, skill):
        key = SkillArchive.key(skill.archive_digest)
        media.delete(key)
        media.save(key, ContentFile(b"damaged"))

        page = _page(member_client, skill)

        assert "Couldn’t open this file." in page.select_one("#open-file").get_text()
        assert "A demo skill" in page.get_text()

    def test_a_long_file_folds_into_its_parts(self, member_client, upload):
        body = "Opening\n\n## One\n\n" + "line\n" * 60 + "\n## Two\n\nend\n"
        skill = upload("demo", skill_md_extra_body=body)

        pane = _page(member_client, skill).select_one("#open-file")

        assert [_words(part.summary) for part in pane.select("details")] == ["One 60 lines", "Two 1 line"]
        assert [_words(heading) for heading in pane.select("summary h2")] == ["One", "Two"]
        assert pane.select_one("[data-open-all]").get_text() == "Open all"

    def test_of_a_lost_zip_are_gone_with_what_reads_them(self, member_client, upload, lose_files):
        skill = upload("demo", metadata={"summary": "Deploys."}, extra_files={"a.md": b"x"})
        lose_files(skill)

        page = _page(member_client, skill, file="a.md")

        assert "Deploys." in page.get_text()
        assert "Show what the agent reads" not in page.get_text()
        assert not page.select(".file-viewer, #open-file")
        assert member_client.get(_url(skill), headers={"HX-Request": "true"}).status_code == 404


def test_another_person_s_skill_is_missing_with_and_without_a_file(client, other_user, personal):
    client.force_login(other_user)

    for url in (_url(personal), _url(personal, file="SKILL.md")):
        assert client.get(url).status_code == 404
        assert client.get(url, headers={"HX-Request": "true"}).status_code == 404
