"""``env-vars-editor.js``, the sandbox environment's variables and their paste overlay, driven under node."""

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

ENV_VARS_EDITOR_JS = DAIV_DIR / "sandbox_envs" / "static" / "sandbox_envs" / "js" / "env-vars-editor.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const components = {};
const sandbox = {
  document: { addEventListener: (name, cb) => cb() },
  Alpine: { data: (name, factory) => (components[name] = factory) },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
const overlay = components.envPasteOverlay();
overlay.text = payload.text;
overlay.onInput();
process.stdout.write(JSON.stringify(overlay.importButtonText));
"""


def test_the_import_button_counts_the_vars_in_the_pages_number_format():
    text = "\n".join(f"VAR_{i}=x" for i in range(1500))

    assert run_node(HARNESS, {"source": str(ENV_VARS_EDITOR_JS), "text": text}) == "Import 1,500 vars"
