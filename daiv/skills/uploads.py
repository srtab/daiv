"""What the upload form says about a chosen ZIP. The server words and renders it; the form's script swaps it in."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self

from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.translation import gettext

from skills.catalog import SkillCatalog, SkillOrigin
from skills.models import Skill

if TYPE_CHECKING:
    from django.utils.safestring import SafeString

    from accounts.models import User
    from skills.forms import SkillUploadForm
    from skills.models import SkillVersion


@dataclass(frozen=True)
class Replacement:
    """The skill that an upload for everyone loads in place of."""

    title: SafeString
    body: str
    version: SkillVersion | None = None
    """The uploaded skill's, which the upload must name; ``None`` when it replaces no upload."""

    @classmethod
    def of(cls, name: str, viewer: User) -> Self | None:
        """The first that applies: the uploaded skill of ``name``, the mounted one, the built-in one."""
        title = gettext("This replaces {name} for everyone")
        upload = Skill.objects.shared().select_related("uploaded_by").filter(name=name).first()
        if upload is not None:
            return cls(cls.naming(title, name), cls._current_version(upload), upload.version)
        replaced = SkillCatalog.for_page(viewer).without_upload(name)
        if replaced is None:
            return None
        if replaced.origin == SkillOrigin.MOUNTED:
            body = gettext("The current one is installed on the server. It loads again if you disable or delete yours.")
        else:
            title = gettext("This replaces DAIV’s own {name} for everyone")
            body = gettext("The built-in one loads again if you disable or delete yours.")
        return cls(cls.naming(title, name), body)

    @staticmethod
    def naming(text: str, name: str) -> SafeString:
        """``text`` with ``name`` in place of its ``{name}``, set as code."""
        return format_html(text, name=format_html("<code>{}</code>", name))

    @staticmethod
    def _current_version(upload: Skill) -> str:
        date = date_format(timezone.localtime(upload.uploaded_at), "DATE_FORMAT")
        if upload.uploaded_by is None:
            return gettext("The current version is from %(date)s.") % {"date": date}
        text = gettext(
            "%(admin)s uploaded the current version on %(date)s. The new one keeps its status and its model."
        )
        return text % {"admin": upload.uploaded_by.name or upload.uploaded_by.email, "date": date}


class UploadAnswer:
    """The answer to a check, and to an upload that stored nothing.

    Args:
        viewer: The admin who chose the ZIP.
        form: The form it came in.
        failure: Why an upload that passed its check stored nothing.
    """

    def __init__(self, viewer: User, form: SkillUploadForm, *, failure: str = "") -> None:
        self._form = form
        self._failure = failure
        self._package = form.cleaned_data["zip"] if form.is_valid() else None
        self._replacement = Replacement.of(self._package.name, viewer) if self._package else None

    @staticmethod
    def changed(name: str) -> SafeString:
        text = gettext(
            "Someone changed {name} while you were here. Check what this upload replaces, then upload again."
        )
        return Replacement.naming(text, name)

    @staticmethod
    def not_saved() -> str:
        return gettext("Couldn’t save the skill. Try again.")

    def as_dict(self) -> dict[str, Any]:
        """What the script reads: whether the ZIP passed, and the HTML of each part of the form."""
        passed = self._package is not None
        notices = ""
        if self._replacement:
            notices = render_to_string("skills/_upload_notices.html", {"replacement": self._replacement})
        return {
            "passed": passed,
            "result": render_to_string("skills/_upload_result.html", self._result()),
            "notices": notices,
            "button": gettext("Replace for everyone") if self._replacement else gettext("Upload"),
            "failure": self._failure,
        }

    def _result(self) -> dict[str, Any]:
        file = self._form.files.get("zip")
        refusal = None if self._package else self._form.errors.as_data()["zip"][0]
        return {
            "file": file,
            "package": self._package,
            "refusal": refusal and refusal.message,
            # The script sends no more of a ZIP over the limit than shows that it is.
            "shows_size": file is not None and (refusal is None or refusal.code != "zip_too_large"),
        }
