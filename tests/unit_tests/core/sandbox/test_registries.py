import pytest
from pydantic import SecretStr

from core.sandbox.registries import PackageRegistries
from core.sandbox.schemas import EgressConfigRequest, EgressPolicy, EgressRule, EgressSecret


def _egress(*rules: EgressRule, default: str = "deny") -> EgressConfigRequest:
    return EgressConfigRequest(
        policy=EgressPolicy(default=default, rules=list(rules)),
        secrets={"s": EgressSecret(header="Authorization", value=SecretStr("sk"))},
    )


def _registry_rules() -> list[EgressRule]:
    return PackageRegistries.allow_in(_egress()).policy.rules


def test_the_registries_come_after_the_environments_rules():
    """The proxy takes the first match, so a registry the environment lists keeps its own methods and credential."""
    own = EgressRule(host="registry.npmjs.org", inject="s")
    egress = _egress(own)

    result = PackageRegistries.allow_in(egress)

    assert result.policy.rules[0] == own
    assert "registry.npmjs.org" in [rule.host for rule in result.policy.rules[1:]]
    assert result.secrets == egress.secrets
    assert egress.policy.rules == [own]


def test_an_allow_default_policy_is_left_alone():
    """A read-only rule would close to ``POST`` a host the policy already opens."""
    egress = _egress(default="allow")

    assert PackageRegistries.allow_in(egress) == egress


def test_only_the_audit_paths_take_a_write():
    writable = [rule for rule in _registry_rules() if rule.methods != ["GET", "HEAD", "OPTIONS"]]

    assert {(rule.host, rule.path_prefix) for rule in writable} == {
        ("registry.npmjs.org", "/-/npm/v1/security"),
        ("registry.yarnpkg.com", "/-/npm/v1/security"),
        ("packagist.org", "/api/security-advisories"),
    }


@pytest.mark.parametrize("group", PackageRegistries.GROUPS, ids=lambda group: str(group.name))
def test_every_host_is_exact(group):
    """A wildcard would open hosts nobody reviewed, such as a bucket whose owner reads its access log."""
    assert not [host for host in group.hosts if set(host) & set("*?[")]
    assert {host for host, _path in group.audit_paths} <= set(group.hosts)
