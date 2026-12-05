"""Behavioral tests for ``cssTime`` in ``core/js/motion.js``, which scripts use to wait out a transition."""

from __future__ import annotations

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

MOTION_JS = DAIV_DIR / "core" / "static" / "core" / "js" / "motion.js"

pytestmark = requires_node

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { src, value } = JSON.parse(readFileSync(0, "utf8"));
const sandbox = {
  document: { documentElement: {} },
  getComputedStyle: () => ({ getPropertyValue: () => value }),
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(readFileSync(src, "utf8"), sandbox);
process.stdout.write(JSON.stringify(sandbox.cssTime("--motion-slow")));
"""


@pytest.mark.parametrize(
    ("value", "ms"),
    [(" 240ms", 240), (".24s", 240), ("0.5s", 500), ("", 0), ("auto", 0)],
    ids=["as-written", "as-minified", "seconds", "undefined", "unreadable"],
)
def test_reads_a_time_token_in_milliseconds(value, ms):
    assert run_node(HARNESS, {"src": str(MOTION_JS), "value": value}) == pytest.approx(ms)
