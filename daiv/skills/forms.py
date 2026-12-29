from __future__ import annotations

from django import forms
from django.utils.functional import cached_property

from skills.models import SkillScope, SkillVersion
from skills.services import SkillPackage, SkillValidationError


class SkillUploadForm(forms.Form):
    """A skill's ZIP, which cleans to its ``SkillPackage``, whom it is for, and the version of the skill it was said to
    replace."""

    zip = forms.FileField(allow_empty_file=True)
    replaces_skill = forms.CharField(required=False)
    replaces_digest = forms.CharField(required=False)

    def clean_zip(self) -> SkillPackage:
        try:
            return SkillPackage.inspect(self.cleaned_data["zip"])
        except SkillValidationError as err:
            raise forms.ValidationError(err.reason, code=err.code) from err

    @property
    def scope(self) -> SkillScope:
        """Read before the form is checked. Anything but a clear "for everyone" is for the person alone."""
        return self.scope_of(self.data.get("scope"))

    @staticmethod
    def scope_of(value: str | None) -> SkillScope:
        return SkillScope.GLOBAL if value == SkillScope.GLOBAL else SkillScope.USER

    @cached_property
    def version(self) -> SkillVersion | None:
        """``None`` when the form named no version."""
        skill_id = self.cleaned_data["replaces_skill"]
        return SkillVersion(int(skill_id), self.cleaned_data["replaces_digest"]) if skill_id.isdecimal() else None
