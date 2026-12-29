from tests.unit_tests.migrated_database import migrate_to


def test_off_env_with_policy_loses_policy(migrate_from_empty):
    """An env that was off keeps no egress policy, so dropping ``network_enabled`` cannot connect it; an env that was
    on keeps its own."""
    before = migrate_from_empty(("sandbox_envs", "0005_sandboxenvironment__egress_secrets_encrypted_and_more"))
    policy = {"default": "allow", "rules": []}
    off, on = (
        before.get_model("sandbox_envs", "SandboxEnvironment").objects.create(
            scope="global", name=name, network_enabled=enabled, egress_policy=policy
        )
        for name, enabled in (("off-with-policy", False), ("on-with-policy", True))
    )

    after = migrate_to(("sandbox_envs", "0006_drop_network_enabled")).get_model("sandbox_envs", "SandboxEnvironment")

    assert after.objects.get(pk=off.pk).egress_policy is None
    assert after.objects.get(pk=on.pk).egress_policy == policy
