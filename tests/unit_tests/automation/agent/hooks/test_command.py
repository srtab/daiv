import pytest

from automation.agent.hooks.command import HookCall, HookCommand
from tests.unit_tests.automation.agent.hooks.container import hook_plugin


@pytest.mark.parametrize(("started", "ended", "seconds"), [(5.0, 6.5, 1.5), (5.0, 4.4, 0), (5.0, 40.0, 3)])
def test_a_sandbox_clock_that_jumps_gives_no_impossible_duration(started, ended, seconds):
    plugin = hook_plugin("demo", "true")
    command = HookCommand([HookCall(plugin, plugin.manifest.hooks[0], 1, 60)], _nonce="n")

    answers = command.answers(f"\nn 0 0 0 {started} {ended}  . n\n", seconds=3)

    assert answers[0].seconds == seconds
