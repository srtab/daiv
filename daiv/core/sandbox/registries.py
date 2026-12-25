"""The public package registries an environment can allow with one switch.

Like the git-platform rules in ``core.sandbox.egress``, the rules exist only at runtime: an environment stores the
switch, never the hosts, so a release can change the list without touching a stored policy.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.utils.translation import gettext_lazy as _

from core.sandbox.schemas import EgressConfigRequest, EgressRule

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django_stubs_ext import StrOrPromise


@dataclass(frozen=True)
class RegistryGroup:
    """One ecosystem's download hosts. ``audit_paths`` are the ``(host, path)`` pairs whose security audits post the
    dependency list."""

    name: StrOrPromise
    hosts: tuple[str, ...]
    audit_paths: tuple[tuple[str, str], ...] = ()


class PackageRegistries:
    """The registries and their egress rules: downloads only, on exact hosts.

    Hosts where anyone can own a bucket (``*.amazonaws.com``, ``*.googleapis.com``) stay out: its access log would show
    whatever a request's URL carried.
    """

    READ_ONLY_METHODS = ("GET", "HEAD", "OPTIONS")

    GROUPS = (
        RegistryGroup("Python", ("pypi.org", "files.pythonhosted.org")),
        RegistryGroup(
            "JavaScript",
            ("registry.npmjs.org", "registry.yarnpkg.com", "repo.yarnpkg.com", "jsr.io", "npm.jsr.io", "nodejs.org"),
            audit_paths=(("registry.npmjs.org", "/-/npm/v1/security"), ("registry.yarnpkg.com", "/-/npm/v1/security")),
        ),
        RegistryGroup("Go", ("proxy.golang.org", "sum.golang.org")),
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
    def allow_in(cls, egress: EgressConfigRequest) -> EgressConfigRequest:
        """Return ``egress`` with the registries allowed after its own rules, so the environment's rule for a registry,
        and its credential, win the proxy's first match.

        An allow-default policy comes back as it is: a read-only rule would close the hosts it already opens.
        ``egress`` is never mutated.
        """
        if egress.policy.default == "allow":
            return egress
        policy = egress.policy.model_copy(update={"rules": [*egress.policy.rules, *cls._rules()]})
        return EgressConfigRequest(policy=policy, secrets=egress.secrets)

    @classmethod
    def _rules(cls) -> Iterator[EgressRule]:
        for group in cls.GROUPS:
            for host, path in group.audit_paths:
                yield EgressRule(host=host, path_prefix=path)
            for host in group.hosts:
                yield EgressRule(host=host, methods=list(cls.READ_ONLY_METHODS))
