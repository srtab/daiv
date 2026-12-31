"""Open every page DAIV serves, as each kind of visitor, and read the HTML it answers with.

``routes()`` walks the URLconf, so a new page is crawled without being listed. A page whose URL takes an object needs
one in ``PageObjects``; ``test_pages.py`` fails until it has one, or a reason in ``NOT_PAGES``.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from datetime import time
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.contrib.staticfiles import finders
from django.urls import URLPattern, get_resolver
from django.utils import timezone

from bs4 import BeautifulSoup

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.http import HttpResponse
    from django.test import Client

    from sessions.models import SessionOrigin

    from accounts.models import User

#: Past 1000, where a number printed for a reader gets a separator that breaks an id.
FIRST_PK = 12345
LONG = "a-name-with-no-break-in-it-" * 4
LONG_LINE = "A summary that a list keeps on one line. " * 6

#: Routes of other packages, and those that answer with something else than a page.
NOT_PAGES = {
    "accounts/gitlab/login/": "redirects to the platform",
    "accounts/gitlab/login/callback/": "called by the platform",
    "accounts/github/login/": "redirects to the platform",
    "accounts/github/login/callback/": "called by the platform",
    "accounts/logout/": "would sign the visitor out",
    "accounts/users/<int:pk>/passkeys/<int:authenticator_pk>/remove/": "POST only",
    "accounts/mfa/webauthn/keys/<int:pk>/remove/": "allauth's, for a passkey",
    "accounts/mfa/webauthn/keys/<int:pk>/edit/": "allauth's, for a passkey",
    "dashboard/insights/impact/accounts/<int:pk>/": "POST only",
    "dashboard/sessions/stream/": "a stream that never ends",
    "dashboard/sessions/<slug:thread_id>/tool-media/<uuid:pk>/": "a file",
    "dashboard/plugins/install/<str:fetch_id>/": "needs a fetch under way",
    "dashboard/plugins/install/<str:fetch_id>/done/": "needs a fetch under way",
    "dashboard/plugins/fetches/<str:fetch_id>/": "JSON of a fetch under way",
    "dashboard/plugins/fetches/<str:fetch_id>/cancel/": "POST only",
    "dashboard/plugins/marketplaces/fetches/<str:fetch_id>/": "JSON of a fetch under way",
    "dashboard/plugins/marketplaces/fetches/<str:fetch_id>/done/": "needs a fetch under way",
    "jsi18n/<slug:lang>/<slug:version>.js": "a script",
}


@dataclass(frozen=True)
class Page:
    route: str
    url: str


@dataclass
class PageObjects:
    """One of each object a page is about, owned by ``owner``, with ids past 1000 and names that do not wrap."""

    owner: User
    service_account: User

    def samples(self) -> dict[str, dict[str, Any] | list[dict[str, Any]]]:
        """The URL parameters of each route that takes some, or a list of them for a route of several pages."""
        account = {"pk": self.service_account.pk}
        session = {"thread_id": self.run.session_id}
        artifact = session | {"pk": self.artifact.pk}
        schedule, template, env = ({"pk": row.pk} for row in (self.schedule, self.template, self.env))
        repo, server = {"repo_id": self.run.repo_id}, {"pk": self.server.pk}
        old_tabs = ("", "files/", "models/", "usage/")
        skill_paths = (*old_tabs, "status/", "model/")
        skill_md = {"path": "SKILL.md"}
        uploaded, builtin, old_address = {"pk": self.skill.pk}, {"name": "code-review"}, {"name": self.skill.name}
        plugin_skill = {"pk": self.plugin.pk, "name": "s0"}
        return {
            "compare/<slug:slug>/": {"slug": "claude-code"},
            "blog/<slug:slug>/": {"slug": self.post_slug},
            "accounts/api-keys/<int:pk>/revoke/": {"pk": self.api_key.pk},
            "accounts/users/service-accounts/<int:pk>/subscribers/picker/": account,
            "accounts/users/<int:pk>/api-keys/create/": account,
            "accounts/users/<int:pk>/api-keys/<int:key_pk>/revoke/": account | {"key_pk": self.api_key.pk},
            "accounts/users/<int:pk>/edit/": {"pk": self.owner.pk},
            "accounts/users/<int:pk>/delete/": {"pk": self.owner.pk},
            "accounts/users/<int:pk>/passkeys/reset/": {"pk": self.owner.pk},
            "dashboard/schedules/<int:pk>/": schedule,
            "dashboard/service-accounts/<int:pk>/": account,
            "dashboard/configuration/<slug:group_key>/": self.settings_groups,
            "dashboard/sessions/spend-choices/<str:key>/": {"key": "spend_model"},
            "dashboard/sessions/<slug:thread_id>/": session,
            "dashboard/sessions/<slug:thread_id>/merge-request/": session,
            "dashboard/sessions/<slug:thread_id>/runs/<uuid:pk>/download/md/": session | {"pk": self.run.pk},
            "dashboard/sessions/<slug:thread_id>/artifacts/<uuid:pk>/": artifact,
            "dashboard/sessions/<slug:thread_id>/artifacts/<uuid:pk>/raw/": artifact,
            "dashboard/notifications/<uuid:notification_id>/read/": {"notification_id": self.notification.pk},
            "dashboard/notifications/<uuid:notification_id>/unread/": {"notification_id": self.notification.pk},
            "dashboard/sandbox-envs/<uuid:pk>/edit/": env,
            "dashboard/sandbox-envs/<uuid:pk>/delete/": env,
            "dashboard/sandbox-envs/<uuid:pk>/set-default/": env,
            "dashboard/schedules/mcp-usage/<int:server_pk>/": {"server_pk": self.server.pk},
            "dashboard/schedules/templates/<int:pk>/edit/": template,
            "dashboard/schedules/templates/<int:pk>/delete/": template,
            "dashboard/schedules/<int:pk>/edit/": schedule,
            "dashboard/schedules/<int:pk>/delete/": schedule,
            "dashboard/schedules/<int:pk>/toggle/": schedule,
            "dashboard/schedules/<int:pk>/run/": schedule,
            "dashboard/schedules/<int:pk>/unsubscribe/": schedule,
            "dashboard/schedules/<int:pk>/duplicate/": schedule,
            "dashboard/memory/consolidate/<path:repo_id>/": repo,
            "dashboard/memory/<path:repo_id>/": repo,
            **{f"dashboard/skills/uploaded/<int:pk>/{tab}": uploaded for tab in (*skill_paths, "delete/", "download/")},
            **{f"dashboard/skills/built-in/<slug:name>/{tab}": builtin for tab in skill_paths},
            "dashboard/skills/uploaded/<int:pk>/raw/<path:path>": uploaded | skill_md,
            "dashboard/skills/built-in/<slug:name>/raw/<path:path>": builtin | skill_md,
            **{f"dashboard/skills/<slug:name>/{tab}": old_address for tab in old_tabs},
            "dashboard/plugins/<int:pk>/": {"pk": self.plugin.pk},
            "dashboard/plugins/<int:pk>/status/": {"pk": self.plugin.pk},
            "dashboard/plugins/<int:pk>/refresh/": {"pk": self.plugin.pk},
            "dashboard/plugins/<int:pk>/refreshed/": {"pk": self.plugin.pk},
            "dashboard/plugins/<int:pk>/remove/": {"pk": self.plugin.pk},
            **{f"dashboard/plugins/<int:pk>/skills/<str:name>/{tab}": plugin_skill for tab in ("", "model/", "usage/")},
            "dashboard/plugins/<int:pk>/skills/<str:name>/raw/<path:path>": plugin_skill | {"path": "logo.png"},
            **{
                f"dashboard/plugins/marketplaces/<int:pk>/{action}": {"pk": self.marketplace.pk}
                for action in ("", "review/", "refresh/", "refreshed/", "remove/")
            },
            "dashboard/plugins/marketplaces/refused/<str:fetch_id>/": {"fetch_id": "gone"},
            "dashboard/mcp-servers/<int:pk>/": server,
            "dashboard/mcp-servers/<int:pk>/edit/": server,
            "dashboard/mcp-servers/<int:pk>/delete/": server,
            "dashboard/mcp-servers/<int:pk>/status/": server,
            "dashboard/mcp-servers/<int:pk>/refresh-tools/": server,
            "codebase/pickers/repositories/<path:slug>/branches/": {"slug": self.run.repo_id},
        }

    @cached_property
    def run(self):
        from sessions.models import SessionOrigin

        return self._run("crawled-session", SessionOrigin.CHAT, merge_request_iid=FIRST_PK)

    def _run(self, thread_id: str, origin: SessionOrigin, **session_fields):
        from sessions.models import Run, RunStatus, Session

        session = Session.objects.create(
            thread_id=thread_id,
            origin=origin,
            repo_id=f"acme/{LONG}",
            ref=f"feature/{LONG}",
            title=LONG,
            user=self.owner,
            **session_fields,
        )
        return Run.objects.create(
            session=session,
            trigger_type=origin,
            repo_id=session.repo_id,
            status=RunStatus.SUCCESSFUL,
            prompt=LONG,
            result_summary=LONG_LINE,
            user=self.owner,
            finished_at=timezone.now(),
        )

    @cached_property
    def settings_groups(self) -> list[dict[str, str]]:
        from configuration.views import MOVED_GROUPS

        from core.models import Provider, ProviderType, SiteConfiguration, WebFetchAuthHeader

        SiteConfiguration.objects.get_or_create(pk=1)
        Provider.objects.create(
            slug="crawled", display_name=LONG, provider_type=ProviderType.OPENAI, base_url=f"https://example.com/{LONG}"
        )
        WebFetchAuthHeader.objects.create(domain=f"{LONG}example.com", header_name="X-Key")
        return [{"group_key": group.key} for group in SiteConfiguration.FIELD_GROUPS if group.key not in MOVED_GROUPS]

    @cached_property
    def artifact(self):
        from tests.unit_tests.sessions.conftest import make_artifact

        return make_artifact(self.run, filename=f"{LONG}.md", content=f"# {LONG}".encode())

    @cached_property
    def notification(self):
        from notifications.models import Notification

        return Notification.objects.create(
            recipient=self.owner, event_type="schedule.finished", subject=LONG, body=LONG, link_url="/"
        )

    @cached_property
    def schedule(self):
        from sessions.models import SessionOrigin

        from schedules.models import Frequency, ScheduledJob

        repos = [{"repo_id": self.run.repo_id, "ref": ""}]
        schedule = ScheduledJob.objects.create(
            pk=FIRST_PK, user=self.owner, name=LONG, prompt=LONG, repos=repos, frequency=Frequency.DAILY, time=time(9)
        )
        self._run("crawled-schedule", SessionOrigin.SCHEDULE, scheduled_job=schedule)
        return schedule

    @cached_property
    def template(self):
        from schedules.models import Frequency, ScheduleTemplate

        return ScheduleTemplate.objects.create(
            pk=FIRST_PK, name=LONG, prompt=LONG, frequency=Frequency.DAILY, time=time(9)
        )

    @cached_property
    def env(self):
        from sandbox_envs.models import SandboxEnvironment, Visibility

        return SandboxEnvironment.objects.create(
            scope=Visibility.USER, user=self.owner, name=LONG[:60], base_image=f"registry.example.com/{LONG}:1"
        )

    @cached_property
    def server(self):
        from mcp_connectors.models import MCPServer

        return MCPServer.objects.create(
            pk=FIRST_PK,
            name="crawled-server",
            scope=MCPServer.Visibility.USER,
            user=self.owner,
            transport=MCPServer.Transport.HTTP,
            url=f"https://mcp.example.com/{LONG}",
        )

    @cached_property
    def plugin(self):
        from tests.unit_tests.plugins.helpers import FULL_PLUGIN, install

        return install(self.owner, FULL_PLUGIN | {"skills/s0/logo.png": b"\x89PNG\r\n\x1a\n"}, has_files=True)

    @cached_property
    def marketplace(self):
        from tests.unit_tests.plugins.helpers import entry, store_marketplace

        listed = entry(LONG[:-1], description=LONG_LINE, category=LONG, version=LONG, author={"name": LONG})
        unusable = {"name": "unusable", "source": {"source": "npm", "package": "x"}}
        return store_marketplace(
            listed,
            unusable,
            *(entry(f"p{number}") for number in range(60)),
            document={"name": LONG[:-1], "description": LONG_LINE},
            pk=FIRST_PK,
            url=f"https://gitlab.example.com/{LONG}",
            ref=LONG,
            refresh_state="failed",
            refresh_reason={"code": "marketplace_renamed", "params": {"name": LONG}},
        )

    @cached_property
    def skill(self):
        from skills.models import Skill
        from skills.storage import SkillArchive

        name, buffer = "crawled-skill", io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as files:
            files.writestr(f"{name}/SKILL.md", f"---\nname: {name}\ndescription: {LONG_LINE}\n---\n\n# {LONG}\n")
            files.writestr(f"{name}/references/{LONG}.md", f"# {LONG}\n\n    {LONG_LINE}\n")
        archive = SkillArchive(buffer.getvalue())
        archive.store()
        return Skill.objects.create(
            pk=FIRST_PK,
            name=name,
            description=LONG_LINE.strip(),
            archive_digest=archive.digest,
            size_bytes=len(archive.content),
            file_count=2,
        )

    @cached_property
    def memory(self):
        from memory.models import RepositoryMemory

        return RepositoryMemory.objects.create(repo_id=self.run.repo_id, content=f"## Pitfalls\n- {LONG}")

    @cached_property
    def api_key(self):
        from accounts.models import APIKey

        return APIKey.objects.create(
            pk=FIRST_PK, user=self.owner, name=LONG[:50], prefix="crawled", hashed_key="crawled.hash"
        )

    @cached_property
    def post_slug(self) -> str:
        from blog.posts import visible_posts

        return visible_posts()[0].slug


def routes() -> Iterator[tuple[str, URLPattern]]:
    """Each route of the site and its pattern, but the API's, which ``test_api_authentication`` covers."""

    def walk(resolver, prefix: str) -> Iterator[tuple[str, URLPattern]]:
        for pattern in resolver.url_patterns:
            route = prefix + str(pattern.pattern)
            if isinstance(pattern, URLPattern):
                yield route, pattern
            else:
                yield from walk(pattern, route)

    seen = set()
    for route, pattern in walk(get_resolver(), ""):
        if not route.startswith("api/") and route not in seen:
            seen.add(route)
            yield route, pattern


def fill(route: str, values: dict[str, Any]) -> str:
    return "/" + re.sub(r"<(?:\w+:)?(\w+)>", lambda match: str(values[match[1]]), route)


def pages(objects: PageObjects) -> Iterator[Page]:
    samples = objects.samples()
    for route, _pattern in routes():
        if route not in NOT_PAGES and ("<" not in route or route in samples):
            sample = samples.get(route, {})
            yield from (
                Page(route, fill(route, values)) for values in (sample if isinstance(sample, list) else [sample])
            )


def visit(client: Client, url: str) -> list[HttpResponse]:
    """The page as the address bar opens it and as htmx asks for it, which may be a part of the page or a drawer."""
    return [client.get(url), client.get(url, headers={"HX-Request": "true"})]


class PageReader:
    """What is wrong with the HTML of one response."""

    #: ``x-data`` names a component a script registers with ``Alpine.data``, or puts on ``window``.
    _REGISTERED = re.compile(r"""Alpine\.data\(\s*["'](\w+)["']|window\.(\w+) =""")
    _COMPONENT = re.compile(r"\s*([A-Za-z_]\w*)\s*(?:\(|$)")
    _GROUPED_ID = re.compile(rf"\b{FIRST_PK // 1000}[,.\u00a0\u202f ]{FIRST_PK % 1000:03}\b")
    #: Named by a dialog whose body htmx fetches when it opens.
    _FETCHED_IDS = frozenset({"env-delete-title", "env-delete-body"})
    _REFERENCES = ("for", "aria-labelledby", "aria-describedby", "aria-controls", "form", "list")

    def __init__(self, response: HttpResponse):
        self.source = response.content.decode()
        self.html = BeautifulSoup(self.source, "html.parser")
        #: htmx asks for a part of a page, whose references may lead outside it.
        self.whole = self.html.find("html") is not None

    def problems(self) -> Iterator[str]:
        yield from self._repeated_ids()
        yield from self._grouped_ids()
        if self.whole:
            yield from self._dangling_references()
            yield from self._unregistered_components()

    def _repeated_ids(self) -> Iterator[str]:
        ids = [str(tag["id"]) for tag in self.html.find_all(id=True) if not tag.find_parent("template")]
        yield from (f"id {name!r} is used {ids.count(name)} times" for name in sorted({*ids}) if ids.count(name) > 1)

    def _grouped_ids(self) -> Iterator[str]:
        yield from (f"the id {FIRST_PK} is printed as {text!r}" for text in {*self._GROUPED_ID.findall(self.source)})

    def _dangling_references(self) -> Iterator[str]:
        ids = {str(tag["id"]) for tag in self.html.find_all(id=True)} | self._FETCHED_IDS
        # A component may build its elements, and bind their ids, once it runs.
        bound = any(tag.has_attr(name) for tag in self.html.find_all(True) for name in (":id", "x-bind:id"))
        for name in self._REFERENCES:
            for tag in self.html.find_all(attrs={name: True}):
                missing = {*str(tag[name]).split()} - ids
                if missing and not (bound and name == "aria-controls"):
                    yield f"<{tag.name} {name}={tag[name]!r}> names an id that is not on the page"
        for link in self.html.find_all("a", href=re.compile(r"^#.")):
            if str(link["href"])[1:] not in ids:
                yield f"<a href={link['href']!r}> leads nowhere on the page"

    def _unregistered_components(self) -> Iterator[str]:
        used = {
            match[1]
            for tag in self.html.find_all(attrs={"x-data": True})
            if (match := self._COMPONENT.match(str(tag["x-data"])))
        }
        yield from (
            f'x-data="{name}" is registered by no script on the page' for name in sorted(used - self._registered)
        )

    @cached_property
    def _registered(self) -> set[str]:
        inline = " ".join(tag.string or "" for tag in self.html.find_all("script"))
        return self._names_in(inline).union(
            *(self._registered_by(str(tag["src"])) for tag in self.html.find_all("script", src=True))
        )

    @classmethod
    def _registered_by(cls, src: str) -> set[str]:
        path = finders.find(src.removeprefix("/static/").split("?")[0]) if src.startswith("/static/") else None
        return cls._names_in(Path(path).read_text(encoding="utf-8")) if path else set()

    @classmethod
    def _names_in(cls, script: str) -> set[str]:
        return {match[1] or match[2] for match in cls._REGISTERED.finditer(script)}
