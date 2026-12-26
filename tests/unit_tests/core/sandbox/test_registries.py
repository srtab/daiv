import pytest
from pydantic import SecretStr

from core.sandbox.registries import PackageRegistries
from core.sandbox.schemas import EgressConfigRequest, EgressPolicy, EgressRule, EgressSecret

READ_ONLY = ["GET", "HEAD", "OPTIONS"]


def _egress(*rules: EgressRule, default: str = "deny") -> EgressConfigRequest:
    return EgressConfigRequest(
        policy=EgressPolicy(default=default, rules=list(rules)),
        secrets={"s": EgressSecret(header="Authorization", value=SecretStr("sk"))},
    )


def _added(*own: EgressRule, by_path: bool = True) -> list[EgressRule]:
    """The rules the registries add after an environment's ``own``."""
    return PackageRegistries.allow_in(_egress(*own), by_path=by_path).policy.rules[len(own) :]


def test_the_registries_come_after_the_environments_rules():
    own = EgressRule(host="api.example.com", inject="s")
    egress = _egress(own)

    result = PackageRegistries.allow_in(egress, by_path=True)

    assert result.policy.rules[0] == own
    assert {"registry.npmjs.org"} <= {rule.host for rule in result.policy.rules[1:]}
    assert result.secrets == egress.secrets
    assert egress.policy.rules == [own]


@pytest.mark.parametrize("glob", ["registry.npmjs.org", "Registry.NPMJS.org", "*.npmjs.org", "registry.npmjs.or[g]"])
def test_a_registry_the_environment_lists_gets_no_rule_from_the_list(glob):
    """The proxy skips a rule whose methods don't match, so an added audit rule would let a ``POST`` past the
    environment's read-only one, and without its credential."""
    hosts = {rule.host for rule in _added(EgressRule(host=glob, methods=READ_ONLY, inject="s"))}

    assert not {"registry.npmjs.org"} & hosts
    assert {"registry.yarnpkg.com", "pypi.org"} <= hosts


def test_a_glob_leaves_the_hosts_it_does_not_match_to_the_list():
    hosts = {rule.host for rule in _added(EgressRule(host="*.github.com"))}

    assert {"github.com"} <= hosts
    assert not {"api.github.com", "codeload.github.com"} & hosts


def test_an_allow_default_policy_is_left_alone():
    """A read-only rule would close to ``POST`` a host the policy already opens."""
    egress = _egress(default="allow")

    assert PackageRegistries.allow_in(egress, by_path=True) == egress


def test_only_the_audit_paths_and_the_go_proxys_bucket_take_a_write():
    writable = [rule for rule in _added() if rule.methods != READ_ONLY]

    assert {(rule.host, rule.path_prefix) for rule in writable} == {
        ("registry.npmjs.org", "/-/npm/v1/security"),
        ("registry.yarnpkg.com", "/-/npm/v1/security"),
        ("packagist.org", "/api/security-advisories"),
        ("storage.googleapis.com", "/proxy-golang-org-prod"),
    }


def test_a_sandbox_that_ignores_paths_gets_only_read_only_rules():
    """It applies a path rule, which takes every method, to the whole host, so ``npm publish`` would go through."""
    rules = _added(by_path=False)

    assert all((rule.methods, rule.path_prefix) == (READ_ONLY, None) for rule in rules)
    assert [rule.host for rule in rules] == [host for group in PackageRegistries.GROUPS for host in group.hosts]


@pytest.mark.parametrize("group", PackageRegistries.GROUPS, ids=lambda group: str(group.name))
def test_every_host_is_exact(group):
    """A wildcard would open hosts nobody reviewed, such as a bucket whose owner reads its access log."""
    assert not [host for host in group.hosts if set(host) & set("*?[")]
    assert {host for host, _path in group.audit_paths} <= set(group.hosts)


def test_a_shared_storage_host_is_opened_only_at_a_bucket():
    buckets = {host for group in PackageRegistries.GROUPS for host, _path in group.buckets}

    assert buckets
    assert not buckets & {host for group in PackageRegistries.GROUPS for host in group.hosts}
