"""What the upload form says about a chosen ZIP. The server words and renders it; the form's script swaps it in."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar

from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext, ngettext

from core.models import LoadStatus
from skills.catalog import SkillCatalog, SkillOrigin
from skills.models import Skill, SkillScope
from skills.services import SkillLimitError, SkillService
from skills.wording import SkillWording

if TYPE_CHECKING:
    from django.utils.safestring import SafeString

    from accounts.models import User
    from skills.catalog import CatalogSkill
    from skills.forms import SkillUploadForm
    from skills.services import SkillPackage


@dataclass(frozen=True)
class UploadNotice:
    title: SafeString
    body: SafeString | str
    is_warning: bool = True


class UploadEffect(ABC):
    """What an upload named ``name`` would change for one scope.

    Args:
        name: The name in the chosen ZIP.
        viewer: The person who chose it.
        catalog: The skills ``viewer`` may see.
    """

    scope: ClassVar[SkillScope]

    def __init__(self, name: str, viewer: User, catalog: SkillCatalog) -> None:
        self.name = name
        self.viewer = viewer
        self.catalog = catalog

    @cached_property
    def current(self) -> Skill | None:
        """The stored skill that the upload replaces."""
        owned = Skill.objects.of_owner(self.viewer, self.scope)
        return owned.select_related("uploaded_by").filter(name=self.name).first()

    @property
    @abstractmethod
    def notices(self) -> list[UploadNotice]:
        """Every one that applies, in the order the form shows them."""

    @property
    @abstractmethod
    def button(self) -> str: ...

    def refusal(self, package: SkillPackage) -> str:
        """Why the person has no room for ``package``; empty when they do."""
        return ""

    def _notice(self, title: str, body: str, *, is_warning: bool = True) -> UploadNotice:
        """The notice with the name in place of each ``{name}``."""
        return UploadNotice(
            SkillWording.with_name(self.name, title), SkillWording.with_name(self.name, body), is_warning
        )

    @staticmethod
    def _date(upload: Skill) -> str:
        return date_format(timezone.localtime(upload.uploaded_at), "DATE_FORMAT")


class PersonalUpload(UploadEffect):
    scope = SkillScope.USER

    @cached_property
    def _holder(self) -> CatalogSkill | None:
        return self.catalog.holder(self.name)

    @property
    def notices(self) -> list[UploadNotice]:
        notices = []
        if self._holder is not None:
            if self._holder.origin == SkillOrigin.BUILTIN:
                body = gettext(
                    "DAIV has a built-in skill named {name}, and built-in skills come first. To use yours, rename its "
                    "folder and the name in SKILL.md, then zip it again."
                )
            else:
                body = gettext(
                    "Everyone has a skill named {name}, and skills for everyone come first. To use yours, rename its "
                    "folder and the name in SKILL.md, then zip it again."
                )
            notices.append(self._notice(gettext("Yours won’t load"), body))
        if self.current is not None:
            body = gettext("Uploading replaces the version from %(date)s. It keeps its status and its model.")
            notices.append(
                self._notice(
                    gettext("You already have a skill named {name}"), body % {"date": self._date(self.current)}
                )
            )
        return notices

    @property
    def button(self) -> str:
        if self.current is not None:
            return gettext("Replace %(name)s") % {"name": self.name}
        return gettext("Upload anyway") if self._holder is not None else gettext("Upload")

    def refusal(self, package: SkillPackage) -> str:
        try:
            SkillService(self.viewer).check_limits(package)
        except SkillLimitError as err:
            return err.reason
        return ""


class SharedUpload(UploadEffect):
    scope = SkillScope.GLOBAL

    @cached_property
    def _replacement(self) -> UploadNotice | None:
        """The first that applies: the uploaded skill of the name, the mounted one, the built-in one."""
        title = gettext("This replaces {name} for everyone")
        if self.current is not None:
            return UploadNotice(SkillWording.with_name(self.name, title), self._current_version(self.current))
        replaced = self.catalog.without_upload(self.name) or self.catalog.disabled_builtin(self.name)
        if replaced is None:
            return None
        if replaced.origin == SkillOrigin.MOUNTED:
            body = gettext("The current one is installed on the server. It loads again if you disable or delete yours.")
        else:
            title = gettext("This replaces DAIV’s own {name} for everyone")
            if replaced.status == LoadStatus.DISABLED:
                body = gettext("The built-in one is disabled, and stays so.")
            else:
                body = gettext("The built-in one loads again if you disable or delete yours.")
        return self._notice(title, body)

    @property
    def notices(self) -> list[UploadNotice]:
        return [notice for notice in (self._replacement, self._members) if notice is not None]

    @property
    def _members(self) -> UploadNotice | None:
        """How many people have a skill of their own of the name."""
        count = sum(skill.name == self.name and skill.owner_id is not None for skill in self.catalog.entries)
        if not count:
            return None
        title = ngettext("%(count)s member has their own {name}", "%(count)s members have their own {name}", count) % {
            "count": count
        }
        body = ngettext(
            "Theirs stops loading, and their Skills page says why.",
            "Theirs stop loading, and their Skills page says why.",
            count,
        )
        return self._notice(title, body, is_warning=False)

    @property
    def button(self) -> str:
        return gettext("Upload") if self._replacement is None else gettext("Replace for everyone")

    @classmethod
    def _current_version(cls, upload: Skill) -> str:
        date = cls._date(upload)
        if upload.uploaded_by is None:
            return gettext("The current version is from %(date)s.") % {"date": date}
        text = gettext(
            "%(admin)s uploaded the current version on %(date)s. The new one keeps its status and its model."
        )
        return text % {"admin": upload.uploaded_by.name or upload.uploaded_by.email, "date": date}


class UploadAnswer:
    """The answer to a check, and to an upload that stored nothing: one for each scope ``viewer`` may upload to, so
    that a switch between them asks nothing.

    Args:
        viewer: The person who chose the ZIP.
        form: The form it came in.
        failure: Why an upload that passed its check stored nothing.
    """

    EFFECTS: ClassVar[tuple[type[UploadEffect], ...]] = (PersonalUpload, SharedUpload)

    def __init__(self, viewer: User, form: SkillUploadForm, *, failure: str = "") -> None:
        self._viewer = viewer
        self._form = form
        self._failure = failure
        self._package = form.cleaned_data["zip"] if form.is_valid() else None

    @staticmethod
    def changed(name: str) -> SafeString:
        text = gettext(
            "Someone changed {name} while you were here. Check what this upload replaces, then upload again."
        )
        return SkillWording.with_name(name, text)

    @staticmethod
    def not_saved() -> str:
        return gettext("Couldn’t save the skill. Try again.")

    def as_dict(self) -> dict[str, Any]:
        """What the script reads: for each scope, whether the ZIP passed, whether the ZIP itself is at fault, and the
        HTML of each part of the form."""
        scopes = SkillService(self._viewer).scopes
        effects = [effect for effect in self.EFFECTS if effect.scope in scopes]
        if self._package is None:
            answers = {effect.scope.value: self._refused_zip for effect in effects}
        else:
            catalog = SkillCatalog.for_page(self._viewer, name=self._package.name)
            answers = {
                effect.scope.value: self._answer(effect(self._package.name, self._viewer, catalog), self._package)
                for effect in effects
            }
        return {"answers": answers, "failure": self._failure}

    @cached_property
    def _refused_zip(self) -> dict[str, Any]:
        refusal = self._form.errors.as_data()["zip"][0]
        # The script sends no more of a ZIP over the limit than shows that it is.
        result = self._result(str(refusal.message), shows_size=refusal.code != "zip_too_large")
        return {"passed": False, "result": result, "notices": "", "button": gettext("Upload"), "zip_at_fault": True}

    def _answer(self, effect: UploadEffect, package: SkillPackage) -> dict[str, Any]:
        refusal = effect.refusal(package)
        html = ""
        if not refusal and (notices := effect.notices):
            version = effect.current and effect.current.version
            html = render_to_string("skills/_upload_notices.html", {"notices": notices, "version": version})
        return {
            "passed": not refusal,
            "result": self._result(refusal),
            "notices": html,
            "button": gettext("Upload") if refusal else effect.button,
            "zip_at_fault": False,
        }

    def _result(self, refusal: str, *, shows_size: bool = True) -> str:
        file = self._form.files.get("zip")
        context = {
            "file": file,
            "package": self._package,
            "refusal": refusal,
            "shows_size": file is not None and shows_size,
        }
        return render_to_string("skills/_upload_result.html", context)
