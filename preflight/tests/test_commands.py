"""Every command preflight may run, on a reviewed list.

Preflight is read-only. Some commands change the host though they look like a
question: Ubuntu's ``lxd --version`` installs LXD, and ``lxc list`` starts a
daemon. A new command needs an entry here with what makes it safe.
"""

from __future__ import annotations

import ast
import os
import unittest

from helpers import PREFLIGHT_DIR

READS = "only reads"
PROCESS_CALLS = ("subprocess", "os.system", "os.popen", "os.exec", "os.spawn", "os.posix_spawn")
# The command line as the source spells it ("..." for a part that is computed).
REVIEWED = {
    "blockdev --getsize64 ...": READS,
    "chronyc -n tracking": READS,
    "df --output=target,fstype,size,avail -B1 ...": READS,
    "dkms status": READS,
    "docker --version": "the client alone",
    "docker buildx version": "the client alone",
    "docker compose version": "the client alone",
    "docker context ls --format {{.Name}}": "the client alone",
    "docker image inspect --format {{.Size}} ...": "asked only when docker.service runs",
    "docker info --format {{json .CDISpecDirs}}": "asked only when docker.service runs",
    "dockerd --version": READS,
    "getenforce": READS,
    "git -C ... rev-parse HEAD": READS,
    "incus --version": "the client alone",
    "incus network list --format json": "asked only when incus.service runs",
    "incus query /1.0/projects": "asked only when incus.service runs",
    "ip -j addr": READS,
    "ip -j route": READS,
    "ldd --version": READS,
    "lsattr -d ...": READS,
    "lvs --noheadings --units b --nosuffix -o lv_size ...": READS,
    "lxc network list --format json": "asked only when LXD is installed and its daemon runs",
    "lxc storage list --format json": "asked only when LXD is installed and its daemon runs",
    "lxd --version": "run only when a distribution's own LXD package is installed",
    "modinfo nvidia": READS,
    "modprobe -n ...": "-n loads nothing",
    "mokutil --sb-state": READS,
    "podman --version": READS,
    "snap list docker": "may start snapd, which ends by itself",
    "snap list lxd": "may start snapd, which ends by itself",
    "ss -H -uane": "only reads; the kernel may load its module for the answer (udp_diag)",
    "stat --format=%s %b %B ...": READS,
    "stat -f -c %T /sys/fs/cgroup": READS,
    "systemctl is-active ...": READS,
    "systemctl is-enabled ufw": READS,
    "systemctl is-system-running": READS,
    "systemctl list-sockets --all --no-legend --full": READS,
    "systemd-detect-virt ...": READS,
    "tailscale debug prefs": READS,
    "tailscale serve status --json": READS,
    "tailscale status --json": READS,
    "tailscale version": READS,
    "timedatectl show": "may start systemd's clock service, which ends by itself",
    "timedatectl timesync-status": "may start systemd's clock service, which ends by itself",
    "ufw status": READS,
    "vgs --noheadings -o vg_name ...": READS,
    "gpu.py: ... ...": "nvidia-smi, which only reads",
}


def spelled(node: ast.AST) -> str:
    """A list literal as a command line, with ... for what is computed."""
    assert isinstance(node, ast.List), ast.dump(node)
    return " ".join(
        e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else "..."
        for e in node.elts
    )


def commands() -> dict[str, list[str]]:
    """Every command line in preflight's code, with the places that run it."""
    found: dict[str, list[str]] = {}
    for folder, _, files in os.walk(os.path.join(PREFLIGHT_DIR, "pinka_preflight")):
        for name in sorted(f for f in files if f.endswith(".py")):
            path = os.path.join(folder, name)
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            helpers = {
                id(call)
                for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef) and node.name == "_json"
                for call in ast.walk(node)
            }
            for call in ast.walk(tree):
                if not isinstance(call, ast.Call) or not (call.args or call.keywords):
                    continue
                asked = None
                if isinstance(call.func, ast.Attribute) and call.func.attr == "run":
                    owner = call.func.value
                    if name != "runner.py" and "runner" in ast.dump(owner).lower():
                        asked = (*call.args, *(k.value for k in call.keywords))[0]
                elif isinstance(call.func, ast.Name) and call.func.id == "_json":
                    asked = call.args[1]
                if asked is None or (id(call) in helpers and isinstance(asked, ast.Name)):
                    continue  # another function's call, or _json's own
                line = spelled(asked)
                if line.startswith("... "):  # a computed program is reviewed per file
                    line = f"{name}: {line}"
                found.setdefault(line, []).append(f"{name}:{call.lineno}")
    return found


class CommandsTest(unittest.TestCase):
    def test_only_the_runner_starts_processes(self) -> None:
        others = []
        for folder, _, files in os.walk(os.path.join(PREFLIGHT_DIR, "pinka_preflight")):
            for name in (f for f in files if f.endswith(".py") and f != "runner.py"):
                with open(os.path.join(folder, name), encoding="utf-8") as handle:
                    text = handle.read()
                others += [name for word in PROCESS_CALLS if word in text]
        self.assertEqual(others, [])

    def test_every_command_is_reviewed(self) -> None:
        found = commands()
        new = {c: places for c, places in found.items() if c not in REVIEWED}
        self.assertEqual(new, {}, "commands without a review")
        self.assertEqual(sorted(set(REVIEWED) - set(found)), [], "reviewed, but run nowhere")


if __name__ == "__main__":
    unittest.main()
