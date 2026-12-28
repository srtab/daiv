from __future__ import annotations

from django import forms
from django.utils.functional import cached_property

from skills.models import SkillVersion
from skills.services import SkillPackage, SkillValidationError


class SkillUploadForm(forms.Form):
    """A skill's ZIP, which cleans to its ``SkillPackage``, and the version of the skill it was said to replace."""

    zip = forms.FileField(allow_empty_file=True)
    replaces_skill = forms.CharField(required=False)
    replaces_digest = forms.CharField(required=False)

    def clean_zip(self) -> SkillPackage:
        try:
            return SkillPackage.inspect(self.cleaned_data["zip"])
        except SkillValidationError as err:
            raise forms.ValidationError(err.reason, code=err.code) from err

    @cached_property
    def version(self) -> SkillVersion | None:
        """``None`` when the form named no version."""
        skill_id = self.cleaned_data["replaces_skill"]
        return SkillVersion(int(skill_id), self.cleaned_data["replaces_digest"]) if skill_id.isdecimal() else None
