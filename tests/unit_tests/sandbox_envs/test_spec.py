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
            pytest.param({"docker": True}, id="docker"),
        ],
    )
    def test_it_changes_with_what_the_container_is_built_from(self, change):
        assert _spec(**change).fingerprint != _spec().fingerprint

    def test_the_browser_field_does_not_change_it(self):
        """Turning the browser on or off must never replace a sandbox."""
        assert _spec(browser=True).fingerprint == _spec(browser=False).fingerprint

    def test_a_spec_without_docker_keeps_the_digest_it_had_before_the_field(self, settings):
        """An upgrade must not replace every session's warm sandbox."""
        settings.SECRET_KEY = "fixed"  # noqa: S105
        assert _spec().fingerprint == "a57c465acc4e9507f9a35c9131078af4141d5e703f6a928dc4c4b462ed9c71e8"

    def test_the_environments_name_does_not_change_it(self):
        """Renaming an environment must never replace a sandbox."""
        assert _spec(name="Python").fingerprint == _spec(name="Node").fingerprint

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
    @pytest.mark.parametrize(
        ("per_run", "global_default", "name"),
        [
            pytest.param(_ov(name="Python"), _ov(name="Default"), "Python", id="per-run"),
            pytest.param(None, _ov(name="Default"), "Default", id="global-default"),
            pytest.param(None, None, "", id="none"),
        ],
    )
    def test_the_spec_is_named_after_the_environment_the_run_uses(self, per_run, global_default, name):
        assert merge_sandbox_spec(per_run=per_run, global_default=global_default).name == name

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


@pytest.mark.parametrize("switch", ["browser", "docker", "package_registries"])
class TestMergeSwitches:
    def test_the_per_run_env_decides(self, switch):
        merged = merge_sandbox_spec(per_run=_ov(**{switch: True}), global_default=_ov(**{switch: False}))
        assert getattr(merged, switch) is True

    def test_a_per_run_env_with_it_off_does_not_inherit_the_default_on(self, switch):
        merged = merge_sandbox_spec(per_run=_ov(**{switch: False}), global_default=_ov(**{switch: True}))
        assert getattr(merged, switch) is False

    def test_without_a_per_run_env_the_global_default_decides(self, switch):
        assert getattr(merge_sandbox_spec(per_run=None, global_default=_ov(**{switch: True})), switch) is True

    @pytest.mark.parametrize(
        ("per_run", "global_default"), [(None, None), (_ov(), None), (None, _ov())], ids=["none", "per-run", "global"]
    )
    def test_unset_reads_as_off(self, switch, per_run, global_default):
        assert getattr(merge_sandbox_spec(per_run=per_run, global_default=global_default), switch) is False
