"""The sandbox a run asks for, resolved from its environment and the GLOBAL default.

A :class:`SandboxSpec` holds only what the environments configure. A run's ``SandboxSession`` adds the git-platform
rule and credential when it starts or reuses a container, and never stores them here, so
:attr:`SandboxSpec.fingerprint` changes only when the environment does.
"""

import json
from dataclasses import dataclass

from django.utils.crypto import salted_hmac

from core.sandbox.schemas import EgressConfigRequest  # noqa: TC001


@dataclass(frozen=True)
class SandboxEnvOverride:
    """A resolved sandbox-env view with secrets decrypted: the input of :func:`merge_sandbox_spec`,
    built by :func:`sandbox_envs.services.row_to_override`."""

    base_image: str | None
    memory_bytes: int | None
    cpus: float | None
    env_vars: dict[str, str]
    secret_env_var_names: frozenset[str] = frozenset()
    egress: EgressConfigRequest | None = None
    browser: bool | None = None


@dataclass(frozen=True)
class SandboxSpec:
    """Effective sandbox configuration for a run: the per-run env merged over the GLOBAL default."""

    base_image: str | None
    memory_bytes: int | None
    cpus: float | None
    env_vars: dict[str, str]
    secret_env_var_names: frozenset[str] = frozenset()
    egress: EgressConfigRequest | None = None
    browser: bool = False

    @property
    def enabled(self) -> bool:
        return self.base_image is not None

    @property
    def fingerprint(self) -> str:
        """A stable digest of what a sandbox container is built from.

        Covers the base image, memory, CPUs, env vars and the egress policy. Egress secrets are left
        out: a warm session gets their current values through ``update_egress``. ``browser`` is left out too,
        because turning the browser on or off must never replace a sandbox. Keyed on
        ``SECRET_KEY`` so a checkpoint never holds a plain hash of env var values, which may be secrets.
        """
        payload = json.dumps(
            {
                "base_image": self.base_image,
                "memory_bytes": self.memory_bytes,
                "cpus": self.cpus,
                "env_vars": self.env_vars,
                "egress": self.egress.policy.model_dump(mode="json") if self.egress is not None else None,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return salted_hmac("sandbox_envs.spec.SandboxSpec.fingerprint", payload, algorithm="sha256").hexdigest()


def merge_sandbox_spec(*, per_run: SandboxEnvOverride | None, global_default: SandboxEnvOverride | None) -> SandboxSpec:
    """Resolve the effective sandbox spec from a per-run env + GLOBAL default.

    For each resource field (``base_image``, ``memory_bytes``, ``cpus``): the
    per-run env wins when its value is non-None; otherwise the GLOBAL default
    wins; otherwise the field's runtime default applies.

    ``env_vars`` are unioned with per-run keys shadowing GLOBAL keys.
    ``egress`` and ``browser`` are taken from the effective env as-is (see inline comment).
    """

    def pick(field: str, runtime_default):
        if per_run is not None:
            v = getattr(per_run, field)
            if v is not None:
                return v
        if global_default is not None:
            v = getattr(global_default, field)
            if v is not None:
                return v
        return runtime_default

    merged_env_vars = {**(global_default.env_vars if global_default else {}), **(per_run.env_vars if per_run else {})}
    global_secrets = global_default.secret_env_var_names if global_default else frozenset()
    per_run_keys = set(per_run.env_vars) if per_run else set()
    per_run_secrets = per_run.secret_env_var_names if per_run else frozenset()
    secret_env_var_names = frozenset(((global_secrets - per_run_keys) | per_run_secrets) & merged_env_vars.keys())

    return SandboxSpec(
        base_image=pick("base_image", None),
        memory_bytes=pick("memory_bytes", None),
        cpus=pick("cpus", None),
        env_vars=merged_env_vars,
        secret_env_var_names=secret_env_var_names,
        # Network and browser are explicit per env (no inherit): a per-run env with either Off must NOT inherit
        # the global default's, so these are not pick().
        egress=(
            per_run.egress if per_run is not None else (global_default.egress if global_default is not None else None)
        ),
        browser=bool(
            per_run.browser if per_run is not None else (global_default.browser if global_default is not None else None)
        ),
    )
