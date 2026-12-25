import pytest
from pydantic import SecretStr
from sandbox_envs.spec import SandboxEnvOverride, SandboxSpec, merge_sandbox_spec

from core.sandbox.schemas import EgressConfigRequest, EgressPolicy, EgressRule, EgressSecret


def _egress(host: str = "api.example.com", *, secret: str = "sk-1", methods: tuple[str, ...] = ("*",)):  # noqa: S107
    return EgressConfigRequest(
        policy=EgressPolicy(rules=[EgressRule(host=host, methods=list(methods), inject="s")]),
        secrets={"s": EgressSecret(header="Authorization", value=SecretStr(secret))},
    )


def _spec(**changes) -> SandboxSpec:
    fields = {
        "base_image": "python:3.14",
        "memory_bytes": 2 * 2**30,
        "cpus": 2.0,
        "env_vars": {"A": "1", "B": "2"},
        "egress": _egress(),
    }
    return SandboxSpec(**(fields | changes))


class TestFingerprint:
    def test_it_is_the_same_for_an_equal_spec(self):
        assert _spec().fingerprint == _spec(env_vars={"B": "2", "A": "1"}).fingerprint

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param({"base_image": "python:3.12"}, id="base-image"),
            pytest.param({"memory_bytes": 4 * 2**30}, id="memory"),
            pytest.param({"cpus": 1.0}, id="cpus"),
            pytest.param({"env_vars": {"A": "1", "B": "3"}}, id="env-var-value"),
            pytest.param({"egress": None}, id="network-off"),
            pytest.param({"egress": _egress("other.example.com")}, id="egress-host"),
            pytest.param({"egress": _egress(methods=("GET",))}, id="egress-methods"),
        ],
    )
    def test_it_changes_with_what_the_container_is_built_from(self, change):
        assert _spec(**change).fingerprint != _spec().fingerprint

    def test_the_browser_field_does_not_change_it(self):
        """Turning the browser on or off must never replace a sandbox."""
        assert _spec(browser=True).fingerprint == _spec(browser=False).fingerprint

    def test_secret_env_var_names_do_not_change_it(self):
        """Marking an env var secret must never replace a sandbox container."""
        assert _spec(secret_env_var_names=frozenset({"A"})).fingerprint == _spec().fingerprint

    def test_an_egress_secret_value_does_not_change_it(self):
        """A warm session gets current secret values through ``update_egress``, so a rotation is no rebuild."""
        assert _spec(egress=_egress(secret="sk-2")).fingerprint == _spec().fingerprint  # noqa: S106

    def test_it_is_keyed_on_the_secret_key(self, settings):
        """So a checkpoint never holds a plain hash of env var values, which may be secrets."""
        before = _spec().fingerprint
        settings.SECRET_KEY = "another-secret-key"  # noqa: S105

        assert _spec().fingerprint != before


def _ov(**fields) -> SandboxEnvOverride:
    return SandboxEnvOverride(**({"base_image": None, "memory_bytes": None, "cpus": None, "env_vars": {}} | fields))


class TestMergeSandboxSpec:
    def test_per_run_env_supplies_fields_when_set(self):
        per_run = _ov(
            base_image="python:3.14",
            memory_bytes=2 * 2**30,
            cpus=2.0,
            env_vars={"K": "v"},
            egress=_egress("per-run.example"),
        )
        global_default = _ov(base_image="python:3.12", memory_bytes=1 * 2**30, cpus=1.0, env_vars={"G": "g"})
        spec = merge_sandbox_spec(per_run=per_run, global_default=global_default)
        assert spec.base_image == "python:3.14"
        assert spec.egress is not None
        assert spec.egress.policy.rules[0].host == "per-run.example"
        assert spec.memory_bytes == 2 * 2**30
        assert spec.cpus == 2.0
        assert spec.env_vars == {"G": "g", "K": "v"}

    def test_per_run_off_blocks_global_egress_inheritance(self):
        per_run = _ov(env_vars={"K": "v"})
        global_default = _ov(
            base_image="python:3.12",
            memory_bytes=1 * 2**30,
            cpus=1.0,
            env_vars={"G": "g"},
            egress=_egress("global.example"),
        )
        spec = merge_sandbox_spec(per_run=per_run, global_default=global_default)
        assert spec.base_image == "python:3.12"
        assert spec.egress is None
        assert spec.memory_bytes == 1 * 2**30
        assert spec.cpus == 1.0
        assert spec.env_vars == {"G": "g", "K": "v"}

    def test_per_run_env_vars_shadow_global_on_key_collision(self):
        per_run = _ov(env_vars={"SHARED": "from-per-run", "PER_RUN_ONLY": "x"})
        global_default = _ov(base_image="python:3.12", env_vars={"SHARED": "from-global", "GLOBAL_ONLY": "g"})
        spec = merge_sandbox_spec(per_run=per_run, global_default=global_default)
        assert spec.env_vars == {"SHARED": "from-per-run", "PER_RUN_ONLY": "x", "GLOBAL_ONLY": "g"}

    def test_per_run_egress_wins_over_global_egress(self):
        spec = merge_sandbox_spec(
            per_run=_ov(egress=_egress("per-run.example")), global_default=_ov(egress=_egress("global.example"))
        )
        assert spec.egress.policy.rules[0].host == "per-run.example"

    def test_egress_is_none_when_neither_side_has_it(self):
        spec = merge_sandbox_spec(per_run=_ov(), global_default=_ov())
        assert spec.egress is None

    def test_falls_back_to_global_egress_when_no_per_run(self):
        egress = _egress("global.example")
        spec = merge_sandbox_spec(per_run=None, global_default=_ov(egress=egress))
        assert spec.egress is egress

    def test_secret_env_var_names_follow_winning_entry_on_shadowing(self):
        global_default = _ov(
            base_image="python:3.14",
            env_vars={
                "GLOBAL_SECRET": "global-secret-value",
                "SHADOWED_BY_PLAIN": "old-secret-value",
                "SHADOWED_BY_SECRET": "old-plain-value",
            },
            secret_env_var_names=frozenset({"GLOBAL_SECRET", "SHADOWED_BY_PLAIN"}),
        )
        per_run = _ov(
            env_vars={
                "SHADOWED_BY_PLAIN": "new-plain-value",
                "SHADOWED_BY_SECRET": "new-secret-value",
                "PER_RUN_SECRET": "per-run-secret-value",
            },
            secret_env_var_names=frozenset({"SHADOWED_BY_SECRET", "PER_RUN_SECRET"}),
        )
        spec = merge_sandbox_spec(per_run=per_run, global_default=global_default)
        assert spec.secret_env_var_names == frozenset({"GLOBAL_SECRET", "SHADOWED_BY_SECRET", "PER_RUN_SECRET"})


class TestMergeBrowser:
    def test_the_per_run_env_decides_the_browser(self):
        merged = merge_sandbox_spec(per_run=_ov(browser=True), global_default=_ov(browser=False))
        assert merged.browser is True

    def test_a_per_run_env_with_the_browser_off_does_not_inherit_the_default_on(self):
        merged = merge_sandbox_spec(per_run=_ov(browser=False), global_default=_ov(browser=True))
        assert merged.browser is False

    def test_without_a_per_run_env_the_global_default_decides(self):
        assert merge_sandbox_spec(per_run=None, global_default=_ov(browser=True)).browser is True

    @pytest.mark.parametrize(
        ("per_run", "global_default"), [(None, None), (_ov(), None), (None, _ov())], ids=["none", "per-run", "global"]
    )
    def test_an_unset_browser_reads_as_off(self, per_run, global_default):
        assert merge_sandbox_spec(per_run=per_run, global_default=global_default).browser is False
