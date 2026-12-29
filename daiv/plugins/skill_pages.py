"""The page of one skill or command of an installed plugin, and where the other pages link to it.

Its views are in ``dashboard``, which may import the model picker and the runs; they build on ``PluginSkillPageMixin``.
"""

from __future__ import annotations

import tarfile
from dataclasses import dataclass
from functools import cached_property
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

from django.http import Http404
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.timezone import localtime
from django.utils.translation import gettext, ngettext, pgettext
from django.utils.translation import gettext_lazy as _

from skills.models import SkillInvocation
from skills.pages import SkillTabsMixin
from skills.wording import SkillWording

from core.file_viewer import FileSet, UnreadableFilesError
from core.mixins import Breadcrumb
from core.model_choice import EMPTY_CHOICE
from core.models import LoadStatus
from core.utils import short_model_name
from plugins.manifest import MANIFEST_PATH, ManifestReader, PartKind
from plugins.models import Plugin, PluginSkillModel
from plugins.storage import PluginArchive

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping
    from datetime import datetime

    from django.utils.safestring import SafeString

    from skills.models import SkillInvocationQuerySet

    from accounts.models import User
    from core.model_choice import ModelChoice
    from plugins.manifest import Part


@dataclass(frozen=True)
class PluginSkillAddress:
    """Where the page of skill or command ``part`` of plugin ``pk`` is. It never names the version."""

    pk: int
    part: Part

    @property
    def kwargs(self) -> dict[str, Any]:
        return {"pk": self.pk, "name": self.part.short_name}

    @cached_property
    def page(self) -> str:
        return reverse("plugins:skill", kwargs=self.kwargs)

    @property
    def back(self) -> str:
        """The plugin's page, on this part's tab with its row in view."""
        query = {"parts": self.part.kind.value, "at": self.part.short_name}
        return reverse("plugins:detail", args=[self.pk], query=query)


class PluginSkillFiles(FileSet):
    """The files under a skill's folder, or a command's one file, from the archive ``digest`` names, read once.

    A command whose text is in a manifest has that text alone, and reads no archive.
    """

    max_shown_size = 1024 * 1024
    max_open_count = 50

    def __init__(self, address: PluginSkillAddress, digest: str) -> None:
        self._address = address
        self._part = address.part
        self._digest = digest
        self.is_single = self._part.kind == PartKind.COMMAND
        path = PurePosixPath(self._part.file)
        self._folder = "" if self.is_single or path.parent == PurePosixPath() else f"{path.parent}/"
        self.main_file = (
            self._part.file.removeprefix(self._folder) or PurePosixPath(self._part.path or MANIFEST_PATH).name
        )

    @cached_property
    def sizes(self) -> Mapping[str, int]:
        return {path: len(content) for path, content in self._contents.items()}

    def read(self, path: str) -> bytes:
        return self._contents[path]

    def content_type(self, path: str) -> str:
        return super().content_type(path) if self._part.file else "text/markdown"

    def markdown_body(self, text: str) -> str:
        """What a run reads as the text, so the page hides nothing that the agent gets."""
        return ManifestReader.body(text)

    @property
    def page_address(self) -> str:
        return self._address.page

    def _raw_address(self, path: str) -> str:
        return reverse("plugins:skill_raw", kwargs={**self._address.kwargs, "path": path})

    @cached_property
    def _contents(self) -> dict[str, bytes]:
        if not self._part.file:
            return {self.main_file: self._part.content.encode()}
        try:
            files = PluginArchive.load(self._digest).files(self._part.path if self.is_single else self._folder)
        except (OSError, ValueError, tarfile.TarError) as err:
            raise UnreadableFilesError(f"plugin skill {self._part.name!r}") from err
        if self.is_single:
            files = {path: file for path, file in files.items() if path == self._part.path}
        return {path.removeprefix(self._folder): file.content for path, file in files.items()}


class PluginSkillNotice(NamedTuple):
    text: str
    icon: str = "lock-closed"
    tone: str = ""
    link_url: str = ""
    link_label: str = ""


class PluginSkillStart(NamedTuple):
    """Who can start a skill that not everything offers."""

    pills: list[str]
    text: SafeString


@dataclass(frozen=True)
class PluginSkillPage:
    """Skill or command ``part`` of ``plugin``'s active version, as its page shows it to ``viewer``."""

    plugin: Plugin
    part: Part
    viewer: User

    @classmethod
    def of(cls, viewer: User, pk: int, name: str) -> PluginSkillPage:
        """The page of plugin ``pk``'s skill ``name``, without the plugin's; ``Http404`` when ``viewer`` can't open the
        plugin, or its active version has no such skill."""
        plugin = Plugin.objects.visible_get(viewer, pk)
        part = plugin.active_version.manifest.prompt(name) if plugin.active_version is not None else None
        if part is None:
            raise Http404("the plugin has no such skill")
        return cls(plugin, part, viewer)

    @property
    def name(self) -> str:
        return self.part.name

    @property
    def short_name(self) -> str:
        return self.part.short_name

    @property
    def is_command(self) -> bool:
        return self.part.kind == PartKind.COMMAND

    @property
    def icon(self) -> str:
        return "command-line" if self.is_command else "puzzle-piece"

    @cached_property
    def address(self) -> PluginSkillAddress:
        return PluginSkillAddress(self.plugin.pk, self.part)

    @property
    def version(self) -> str:
        return str(self.plugin.active_version)

    @property
    def description(self) -> str:
        if self.part.description:
            return self.part.description
        return (
            gettext("This command has no description.")
            if self.is_command
            else gettext("This skill has no description.")
        )

    @property
    def status_label(self) -> str:
        return pgettext("plugin", "Shadowed") if self.plugin.is_shadowed else self.plugin.get_status_display()

    @property
    def status_tone(self) -> str:
        return "waiting" if self.plugin.is_shadowed else self.plugin.tone

    @property
    def is_personal(self) -> bool:
        return self.plugin.user is not None

    @property
    def is_owned(self) -> bool:
        return self.plugin.is_owned_by(self.viewer)

    @property
    def other_owner(self) -> str:
        """The name of the person whose plugin it is; empty when it is the viewer's own, or global."""
        return SkillWording.other_owner(self.plugin.user, self.viewer)

    @property
    def lets_set_model(self) -> bool:
        return self.plugin.lets_set_models(self.viewer)

    @cached_property
    def choice(self) -> ModelChoice:
        """The model and thinking level set on this page."""
        row = PluginSkillModel.objects.filter(plugin=self.plugin, name=self.short_name).first()
        return EMPTY_CHOICE if row is None else row.choice

    @cached_property
    def has_files(self) -> bool:
        return not PluginArchive.is_missing(self.plugin.active_version.archive_digest)

    @cached_property
    def files(self) -> PluginSkillFiles:
        return PluginSkillFiles(self.address, self.plugin.active_version.archive_digest)

    @property
    def loads(self) -> bool:
        """Whether some run may load it."""
        return self.has_files and self.plugin.loads

    @property
    def is_run_by_viewer(self) -> bool:
        """Whether typing its name runs it for the viewer: their runs load it, and the ``/`` list offers it."""
        return self.loads and not self.other_owner and not self.part.hidden_from_people

    @property
    def loads_in(self) -> str:
        if not self.loads:
            return pgettext("whose runs load it", "No runs")
        if self.plugin.status == LoadStatus.ON_DEMAND:
            return gettext("Chats that switch it on")
        if not self.is_personal:
            return gettext("Everyone’s runs")
        if self.other_owner:
            return gettext("%(owner)s’s runs") % {"owner": self.other_owner}
        return gettext("Your runs")

    @property
    def who_starts_it(self) -> PluginSkillStart | None:
        """``None`` when both the agent and the ``/`` list offer it."""
        pills = []
        if self.part.hidden_from_model:
            pills.append(gettext("Hidden from the model"))
        if self.part.hidden_from_people:
            pills.append(gettext("Not in the / list"))
        if not pills:
            return None
        if len(pills) == 2:
            text = gettext(
                "Neither the agent nor the / list offers it. "
                "It runs only when something names it, such as another skill."
            )
        elif self.part.hidden_from_model:
            text = gettext("The agent learns about it only when someone types {name}.")
        else:
            text = gettext("The agent starts it on its own when a task calls for it.")
        return PluginSkillStart(pills, SkillWording.with_name(f"/{self.name}", text))

    @property
    def notices(self) -> list[PluginSkillNotice]:
        """Whose plugin it is, for an admin on a member's, then the first thing that keeps it from loading."""
        notices = []
        if owner := self.other_owner:
            if self.is_command:
                text = gettext(
                    "From %(owner)s’s personal plugin. You can change this command’s model, and nothing else."
                )
            else:
                text = gettext("From %(owner)s’s personal plugin. You can change this skill’s model, and nothing else.")
            notices.append(PluginSkillNotice(text % {"owner": owner}))
        if not self.has_files:
            notices.append(PluginSkillNotice(self._missing_text, "exclamation-triangle", "found"))
        elif self.plugin.is_shadowed:
            notices.append(PluginSkillNotice(self._shadowed_text, "exclamation-triangle", "found"))
        elif self.plugin.status == LoadStatus.DISABLED:
            link = (self.address.back, gettext("Change when it loads")) if self.is_owned else ()
            notices.append(PluginSkillNotice(self._disabled_text, "lock-closed", "", *link))
        return notices

    @property
    def _names(self) -> dict[str, str]:
        return {"plugin": self.plugin.name, "owner": self.other_owner}

    @property
    def _missing_text(self) -> str:
        if self.is_command:
            text = gettext("%(plugin)s’s files are missing, so no run loads this command.")
        else:
            text = gettext("%(plugin)s’s files are missing, so no run loads this skill.")
        if self.is_owned:
            remedy = gettext("Remove the plugin and install it again.")
        elif self.other_owner:
            remedy = gettext("%(owner)s can install it again.")
        else:
            remedy = gettext("An admin can install it again.")
        return f"{text % self._names} {remedy % self._names}"

    @property
    def _shadowed_text(self) -> str:
        if self.other_owner:
            text = gettext(
                "A global plugin named %(plugin)s is installed, so %(owner)s’s doesn’t load. "
                "It loads again if an admin removes the global one."
            )
        else:
            text = gettext(
                "A global plugin named %(plugin)s is installed, so yours doesn’t load. "
                "It loads again if an admin removes it."
            )
        return text % self._names

    @property
    def _disabled_text(self) -> str:
        if self.is_owned:
            if self.is_command:
                text = gettext("%(plugin)s is disabled, so no run loads this command.")
            else:
                text = gettext("%(plugin)s is disabled, so no run loads this skill.")
        elif self.other_owner:
            if self.is_command:
                text = gettext("%(owner)s disabled %(plugin)s, so no run loads this command.")
            else:
                text = gettext("%(owner)s disabled %(plugin)s, so no run loads this skill.")
        elif self.is_command:
            text = gettext("An admin disabled %(plugin)s, so no run loads this command.")
        else:
            text = gettext("An admin disabled %(plugin)s, so no run loads this skill.")
        return text % self._names

    @property
    def uses(self) -> SkillInvocationQuerySet:
        return SkillInvocation.objects.of_plugin(self.plugin.pk, self.name)

    @cached_property
    def last_unrecorded_use(self) -> datetime | None:
        """When a skill of its full name was last used, since the install, without a record of whose plugin it was."""
        return SkillInvocation.objects.last_without_plugin(self.name, self.plugin.created)

    @cached_property
    def used(self) -> str:
        """How often the owner of a personal plugin used it; empty for anyone else, and for an admin, who has the Usage
        tab."""
        if self.viewer.is_admin or not self.is_owned:
            return ""
        count = SkillInvocation.recent().of_plugin(self.plugin.pk, self.name).count()
        has_older = not count and (self.last_unrecorded_use is not None or self.uses.exists())
        return SkillWording.times_used(count, has_older=has_older)

    def since_label(self, count: int) -> str:
        """What ``count``, all its uses, is counted from."""
        if self.last_unrecorded_use is None:
            return ngettext("use since it was added", "uses since it was added", count)
        text = ngettext("use since %(date)s", "uses since %(date)s", count)
        return text % {"date": date_format(localtime(self.last_unrecorded_use), "DATE_FORMAT")}


@dataclass(frozen=True)
class PluginSkillRow:
    """A skill or command in the list of its plugin's page. ``model`` and ``uses`` are empty for who may not change its
    model, and ``is_at`` is whether the reader comes back from its page."""

    name: str
    description: str
    hidden_from_model: bool
    hidden_from_people: bool
    address: PluginSkillAddress
    model: str
    uses: str
    is_at: bool


class PluginSkillRows:
    """The rows of ``parts``, one tab of ``plugin``'s page, for ``viewer``, who comes back from the page of ``at``."""

    FIRST_SHOWN: ClassVar[int] = 8

    def __init__(self, plugin: Plugin, parts: Collection[Part], viewer: User, at: str = "") -> None:
        models: dict[str, str] = {}
        counts: dict[str, int] | None = None
        if plugin.lets_set_models(viewer):
            models = {row.name: self._model_name(row) for row in PluginSkillModel.objects.filter(plugin=plugin)}
            counts = SkillInvocation.recent().plugin_counts(plugin.pk)
        self.parts = [
            PluginSkillRow(
                name=part.name,
                description=part.description,
                hidden_from_model=part.hidden_from_model,
                hidden_from_people=part.hidden_from_people,
                address=PluginSkillAddress(plugin.pk, part),
                model=models.get(part.short_name, ""),
                uses="" if counts is None else SkillWording.uses_in_30_days(counts.get(part.name, 0)),
                is_at=part.short_name == at,
            )
            for part in parts
        ]

    @property
    def shows_all(self) -> bool:
        """Whether every row shows from the start: the one the reader comes back to would be hidden."""
        return any(row.is_at for row in self.parts[self.FIRST_SHOWN :])

    @staticmethod
    def _model_name(row: PluginSkillModel) -> str:
        level = row.get_thinking_level_display() if row.thinking_level else ""
        return " · ".join(filter(None, (short_model_name(row.model), str(level))))


class PluginSkillLinks:
    """The pages of plugins' skills that ``viewer`` may open, for the transcript of a session.

    Args:
        viewer: Who reads it.
        plugin_ids: The plugins whose skills it names.
    """

    def __init__(self, viewer: User, plugin_ids: Collection[int]) -> None:
        visible = Plugin.objects.visible_to(viewer).filter(pk__in=plugin_ids, active_version__isnull=False)
        self._addresses = {
            (plugin.pk, part.name): PluginSkillAddress(plugin.pk, part)
            for plugin in visible.select_related("active_version")
            for part in plugin.active_version.manifest.prompts
        }

    def url(self, plugin_id: int, name: str) -> str | None:
        """The page of the skill of full name ``name``; ``None`` when the plugin, or its skill, is gone or hidden."""
        address = self._addresses.get((plugin_id, name))
        return None if address is None else address.page


class PluginSkillPageMixin(SkillTabsMixin):
    """A tab of a plugin skill's page, from the URL's ``pk`` and ``name``."""

    TABS = (
        ("overview", _("Overview"), "plugins:skill", "document-text"),
        ("usage", _("Usage"), "plugins:skill_usage", "chart-bar"),
    )

    @cached_property
    def skill_page(self) -> PluginSkillPage:
        return PluginSkillPage.of(self.viewer, **self.kwargs)

    @property
    def tab_kwargs(self) -> dict[str, Any]:
        return self.skill_page.address.kwargs

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            Breadcrumb(label=gettext("Plugins"), url=reverse("plugins:list")),
            Breadcrumb(label=self.skill_page.plugin.name, url=self.skill_page.address.back),
            Breadcrumb(label=self.skill_page.short_name, url=None),
        ]
