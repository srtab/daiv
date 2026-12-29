from __future__ import annotations

from django.core.files.uploadedfile import SimpleUploadedFile

import pytest
from skills.forms import SkillUploadForm
from skills.models import SkillScope, SkillVersion
from skills.services import SkillPackage


def _form(content: bytes, **data: str) -> SkillUploadForm:
    return SkillUploadForm(data=data, files={"zip": SimpleUploadedFile("demo.zip", content)})


def test_the_zip_cleans_to_its_package(build_skill_zip):
    form = _form(build_skill_zip())

    assert form.is_valid(), form.errors
    assert isinstance(form.cleaned_data["zip"], SkillPackage)
    assert form.cleaned_data["zip"].name == "demo"


@pytest.mark.parametrize("content", [b"", b"not a zip"])
def test_a_refused_zip_keeps_its_reason_and_code(content):
    [error] = _form(content).errors.as_data()["zip"]

    assert (error.code, error.message) == ("bad_zip", "This isn’t a ZIP file, or it’s damaged.")


@pytest.mark.parametrize(
    ("data", "version"),
    [
        ({"replaces_skill": "7", "replaces_digest": "abc"}, SkillVersion(7, "abc")),
        ({"replaces_skill": "7"}, SkillVersion(7, "")),
        ({"replaces_skill": "x", "replaces_digest": "abc"}, None),
        ({}, None),
    ],
)
def test_the_version_is_the_pair_the_check_wrote(build_skill_zip, data, version):
    form = _form(build_skill_zip(), **data)

    assert form.is_valid()
    assert form.version == version


@pytest.mark.parametrize(
    ("data", "scope"),
    [({"scope": "global"}, SkillScope.GLOBAL), ({"scope": "user"}, SkillScope.USER), ({"scope": "x"}, SkillScope.USER)]
    + [({}, SkillScope.USER)],
)
def test_a_skill_is_for_everyone_only_when_the_form_says_so(data, scope):
    assert _form(b"", **data).scope == scope
