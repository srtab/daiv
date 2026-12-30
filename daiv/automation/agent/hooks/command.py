"""The shell script that runs one event's hooks in the sandbox, and what it prints.

It starts the hooks in parallel and prints one line, a frame, as each of them ends, so the answers of those that ended
are kept when the script is stopped.
"""

from __future__ import annotations

import base64
import binascii
import secrets
import shlex
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from automation.agent.constants import REPO_PATH, WORKSPACE_PATH
from automation.agent.hooks.answers import HookAnswer

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from plugins.hooks import PluginHook
    from plugins.runs import RunPlugin

HOOK_FILES_PATH = f"{WORKSPACE_PATH}/.plugins"
HOOK_DATA_PATH = f"{HOOK_FILES_PATH}/data"

_OUTPUT_MAX_BYTES = 64 * 1024

_START = """\
rm -f "$d/run.sh"
mkfifo "$d/done" && exec 3<>"$d/done" && rm -f "$d/done" || exit 1
folder() {
  if [ -L "$1" ] || [ ! -d "$1" ]; then rm -rf "$1"; mkdir -p "$1"; fi
}
hook() {
  i=$1; limit=$2; variables=$3; shift 3
  {
    "$variables"
    read -r s _ </proc/uptime
    setsid "$@" <"$d/event.json" >"$d/$i.out" 2>"$d/$i.err" 3>&- &
    p=$!
    setsid sh -c 'sleep "$1"; : >"$3"; kill -TERM "-$2"; sleep 1; kill -KILL "-$2"' - "$limit" "$p" "$d/$i.late" \
      >/dev/null 2>&1 </dev/null 3>&- &
    w=$!
    wait "$p"; c=$?
    [ -e "$d/$i.late" ] && kill -KILL "-$p"
    kill -KILL "-$w" "$w"
    read -r e _ </proc/uptime
    echo "$i $c $s $e" >&3
  } 2>/dev/null &
}
"""

_FINISH = """\
n=0
while [ "$n" -lt "$count" ] && read -r i c s e <&3; do
  n=$((n + 1)); l=0; [ -e "$d/$i.late" ] && l=1
  printf '\\n%s %s %s %s %s %s ' "$f" "$i" "$c" "$l" "$s" "$e"
  head -c "$bytes" "$d/$i.out" | base64 | tr -d '\\n'; printf ' .'
  head -c "$bytes" "$d/$i.err" | base64 | tr -d '\\n'; printf ' %s\\n' "$f"
done
rm -rf "$d"
"""


@dataclass(frozen=True)
class HookCall:
    """One hook of a run's plugin, about to run.

    Args:
        plugin: The plugin.
        hook: The hook.
        position: Its place among the plugin's hooks, from 1.
        limit: How many seconds it may take.
    """

    plugin: RunPlugin
    hook: PluginHook
    position: int
    limit: int

    @property
    def data_path(self) -> str:
        return f"{HOOK_DATA_PATH}/{self.plugin.plugin_id}"

    @property
    def variables(self) -> dict[str, str]:
        """The environment variables the hook gets. A sensitive option's value is never one of them."""
        config = self.plugin.config
        options = {
            f"CLAUDE_PLUGIN_OPTION_{key.upper()}": config.text(key) or ""
            for key in config.options
            if config.has_value(key) and not config.is_sensitive(key)
        }
        return options | self._places | {"CLAUDE_CODE_REMOTE": "true"}

    @property
    def argv(self) -> list[str]:
        """The program to start. A shell command stays as its author wrote it: the shell expands its variables."""
        if self.hook.args is None:
            return ["sh", "-c", self.hook.command]
        return [self._filled(text) for text in (self.hook.command, *self.hook.args)]

    @property
    def _places(self) -> dict[str, str]:
        return {
            "CLAUDE_PLUGIN_ROOT": self.plugin.root,
            "CLAUDE_PLUGIN_DATA": self.data_path,
            "CLAUDE_PROJECT_DIR": REPO_PATH,
        }

    def _filled(self, text: str) -> str:
        # The options go last: a value that names a variable stays as it is.
        for name, path in self._places.items():
            text = text.replace(f"${{{name}}}", path)
        return self.plugin.fill(text)


@dataclass(frozen=True)
class HookCommand:
    """The one command that runs ``calls``.

    Its files are in a folder of the event's own, and a frame starts and ends with a random value, so what a hook prints
    is never read as another's answer.
    """

    calls: Sequence[HookCall]
    _nonce: str = field(default_factory=lambda: secrets.token_hex(16))
    _name: str = field(default_factory=lambda: secrets.token_hex(8))

    @property
    def folder(self) -> str:
        return f"{HOOK_FILES_PATH}/event-{self._name}"

    @property
    def event_path(self) -> str:
        return f"{self.folder}/event.json"

    @property
    def script_path(self) -> str:
        return f"{self.folder}/run.sh"

    @property
    def line(self) -> str:
        """What the sandbox runs once both files are there. The script is a file because one argument holds at most
        128 KiB, less than fifty hooks can declare."""
        return f"sh {self.script_path}"

    @property
    def timeout(self) -> int:
        return max(call.limit for call in self.calls) + 5

    @property
    def script(self) -> str:
        plugins: dict[int | None, HookCall] = {call.plugin.plugin_id: call for call in self.calls}
        return "\n".join([
            f"d={self.folder}; f={self._nonce}; count={len(self.calls)}; bytes={_OUTPUT_MAX_BYTES}",
            _START,
            f"folder {HOOK_DATA_PATH}",
            *(f"folder {call.data_path}" for call in plugins.values()),
            *(self._exports(f"variables_{plugin_id}", call.variables) for plugin_id, call in plugins.items()),
            f"cd {REPO_PATH} || exit 1",
            *(
                f"hook {number} {call.limit} variables_{call.plugin.plugin_id} {shlex.join(call.argv)}"
                for number, call in enumerate(self.calls)
            ),
            _FINISH,
        ])

    @staticmethod
    def _exports(name: str, variables: Mapping[str, str]) -> str:
        return "\n".join([
            f"{name}() {{",
            *(f"export {key}={shlex.quote(value)}" for key, value in variables.items()),
            "}",
        ])

    def answers(self, output: str, *, seconds: float) -> dict[int, HookAnswer]:
        """Each complete answer in ``output``, what the script printed, by the hook's place in ``calls``. No hook ran
        longer than the ``seconds`` the script took: under gVisor, the sandbox's clock can jump."""
        found: dict[int, HookAnswer] = {}
        for line in output.split("\n"):
            frame = line.split(" ")
            if len(frame) != 9 or frame[0] != self._nonce or frame[-1] != self._nonce:
                continue
            _, number, exit_code, late, started, ended, stdout, stderr, _ = frame
            try:
                found[int(number)] = HookAnswer(
                    exit_code=int(exit_code),
                    timed_out=late == "1",
                    seconds=min(max(float(ended) - float(started), 0), seconds),
                    stdout=base64.b64decode(stdout, validate=True),
                    stderr=base64.b64decode(stderr.removeprefix("."), validate=True),
                )
            except ValueError, binascii.Error:
                continue
        return found
