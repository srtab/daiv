"""The public package registries an environment can allow with one switch.

Like the git-platform rules in ``core.sandbox.egress``, the rules exist only at runtime: an environment stores the
switch, never the hosts, so a release can change the list without touching a stored policy.
"""

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING

from django.utils.translation import gettext_lazy as _

from core.sandbox.schemas import EgressConfigRequest, EgressRule

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from django_stubs_ext import StrOrPromise


@dataclass(frozen=True)
class RegistryGroup:
    """One ecosystem's download hosts. ``audit_paths`` are the ``(host, path)`` pairs whose security audits post the
    dependency list, and ``buckets`` those a registry redirects downloads to on a storage host it shares."""

    name: StrOrPromise
    hosts: tuple[str, ...]
    audit_paths: tuple[tuple[str, str], ...] = ()
    buckets: tuple[tuple[str, str], ...] = ()

    @property
    def addresses(self) -> tuple[str, ...]:
        """Where the group's downloads come from, for people to read: each host, then each bucket with its path."""
        return (*self.hosts, *(f"{host}{path}" for host, path in self.buckets))


class PackageRegistries:
    """The registries and their egress rules: downloads only, on exact hosts.

    A host where anyone can own a bucket (``*.amazonaws.com``, ``*.googleapis.com``) is opened at a registry's own
    bucket and nowhere else: another bucket's access log would show its owner whatever a request's URL carried.
    """

    READ_ONLY_METHODS = ("GET", "HEAD", "OPTIONS")

    GROUPS = (
        RegistryGroup("Python", ("pypi.org", "files.pythonhosted.org")),
        RegistryGroup(
            "JavaScript",
            ("registry.npmjs.org", "registry.yarnpkg.com", "repo.yarnpkg.com", "jsr.io", "npm.jsr.io", "nodejs.org"),
            audit_paths=(("registry.npmjs.org", "/-/npm/v1/security"), ("registry.yarnpkg.com", "/-/npm/v1/security")),
        ),
        RegistryGroup(
            "Go",
            ("proxy.golang.org", "sum.golang.org"),
            buckets=(("storage.googleapis.com", "/proxy-golang-org-prod"),),
        ),
        RegistryGroup("Rust", ("index.crates.io", "static.crates.io", "static.rust-lang.org")),
        RegistryGroup("Ruby", ("rubygems.org", "index.rubygems.org")),
        RegistryGroup(
            "PHP", ("packagist.org", "repo.packagist.org"), audit_paths=(("packagist.org", "/api/security-advisories"),)
        ),
        RegistryGroup(".NET", ("api.nuget.org",)),
        RegistryGroup(
            _("GitHub downloads"),
            ("github.com", "api.github.com", "codeload.github.com", "release-assets.githubusercontent.com"),
        ),
    )

    @classmethod
    def allow_in(cls, egress: EgressConfigRequest, *, by_path: bool) -> EgressConfigRequest:
        """Return ``egress`` with the registries allowed after its own rules.

        A host one of its own rules matches gets nothing from the list: the proxy passes over a rule whose methods
        don't match and tries the next, so an added rule would reopen what a read-only one closes.

        ``by_path`` says the sandbox enforces ``path_prefix``. Without it the audit paths and buckets are left out,
        because a path rule allows every method and would open its whole host.

        An allow-default policy comes back as it is: a read-only rule would close the hosts it already opens.
        ``egress`` is never mutated.
        """
        if egress.policy.default == "allow":
            return egress
        own = egress.policy.rules
        added = [rule for rule in cls._rules(by_path=by_path) if not cls._is_matched(rule.host, own)]
        policy = egress.policy.model_copy(update={"rules": [*own, *added]})
        return EgressConfigRequest(policy=policy, secrets=egress.secrets)

    @staticmethod
    def _is_matched(host: str, rules: Iterable[EgressRule]) -> bool:
        """Whether a rule's host glob matches ``host``, ignoring case as the proxy does."""
        return any(fnmatchcase(host, rule.host.lower()) for rule in rules)

    @classmethod
    def _rules(cls, *, by_path: bool) -> Iterator[EgressRule]:
        for group in cls.GROUPS:
            if by_path:
                for host, path in (*group.audit_paths, *group.buckets):
                    yield EgressRule(host=host, path_prefix=path)
            for host in group.hosts:
                yield EgressRule(host=host, methods=list(cls.READ_ONLY_METHODS))
