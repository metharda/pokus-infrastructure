"""Inside a test VM: the harness's helpers for the reference platform.

Run by the harness with the Ansible venv's Python, as a script, never
imported by the lab: ``python -I guest.py
<command> ...``; every command prints one JSON line.

The harness enables, replaces and restores the platform through the
installer's answers (``bootstrap.sh --answers``); this helper only waits,
tries the image store and the target sandbox:

* ``wait-report``, ``wait-run`` and ``wait-checkpoint`` wait for the agent's
  probe report, for a training run's end and for a run's checkpoint.
* ``image-store`` trusts a client certificate restricted to some projects,
  as a platform service's, and reports what it could do with the image
  store those projects share (``incus``, root for the rest); it removes
  everything it created again.
* ``sandbox`` launches two targets with the target profile, each on a run
  network the run-network helper creates, and reports what each reaches as
  root (``target_probe.py``); it removes everything it created again.
* ``build-offline`` launches an instance in ``build`` with only the
  build-offline profile and reports its devices and the interfaces it has;
  it removes everything it created again.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import importlib.util
import io
import json
import os
import platform
import secrets
import shutil
import socket
import ssl
import string
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

CLI = "/usr/local/bin/refplat"
JOBS = Path("/srv/pinka/training/jobs")
# The reference platform's final run statuses (refplat.training.FINAL).
FINAL = ("succeeded", "failed", "interrupted", "ended")
INTERVAL = 5.0


def cli(*args: str) -> dict[str, Any] | None:
    """One answer of the reference platform's CLI as root, or None if it gave none."""
    done = subprocess.run([CLI, *args], capture_output=True, text=True, check=False)  # noqa: S603
    try:
        value = json.loads(done.stdout)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def poll(
    probe: Callable[[], dict[str, Any] | None],
    timeout: float,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """Call ``probe`` until it returns something or the time is up."""
    deadline = time.monotonic() + timeout
    while True:
        found = probe()
        if found is not None or time.monotonic() >= deadline:
            return found
        sleep(INTERVAL)


def agent_report() -> dict[str, Any] | None:
    """The agent's latest probe report, once it sent one."""
    answer = cli("probe-report") or {}
    report = answer.get("report") or {}
    return report if report.get("outcomes") else None


def run_end(run: str) -> dict[str, Any] | None:
    """A run's record in the controller once it is final."""
    item = ((cli("runs") or {}).get("runs") or {}).get(run)
    return {"run": run, **item} if item and item.get("status") in FINAL else None


def checkpoint(run: str, step: int, jobs: Path = JOBS) -> dict[str, Any] | None:
    """A run's checkpoint once it reached ``step``."""
    try:
        saved = json.loads((jobs / run / "checkpoints" / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return saved if isinstance(saved, dict) and int(saved.get("step", 0)) >= step else None


# The image store check: its trusted certificate's name, its directory and the
# alias prefix of the images it creates (none of a blueprint's form).
STORE_NAME = "pinka-test-images"
STORE_DIR = Path("/root/pinka-test-images")
STORE_ALIAS = "pinka-test-store"
STORE_REMOTE = "store"
# The property the client sets through a new image request (imagestore.REWRITTEN).
STORE_REWRITTEN = ("user.pinka-test", "rewritten")
# The incus CLI of every family (ansible/roles/incus/vars/<family>.yml, incus_cli).
INCUS = "/usr/bin/incus"
# Variables that would point the CLI at another configuration, remote, project or socket.
INCUS_ENV = ("INCUS_CONF", "INCUS_PROJECT", "INCUS_REMOTE", "INCUS_SOCKET", "INCUS_DIR")
# Each incus call's limit: the check makes fewer than 40, so even if every one
# hung it ends, cleanup included, within the harness's limit for the stage
# (imagestore.STAGE_TIMEOUT).
CALL_TIMEOUT = 30
LIST_IMAGES = ("image", "list", "--project", "default", "--format", "json")
LIST_TRUST = ("config", "trust", "list", "--format", "json")

# The images role's helper: it fetches a pinned base image (files/pinka_image_files.py).
IMAGE_FILES = "/usr/local/libexec/pinka/image-files"

Run = Callable[[Sequence[str], "Path | None"], "subprocess.CompletedProcess[str]"]
Fetch = Callable[[Path, str, str], "subprocess.CompletedProcess[str]"]


def incus(argv: Sequence[str], conf: Path | None) -> subprocess.CompletedProcess[str]:
    """Run the incus CLI: as root over its socket, or as the client of ``conf``."""
    env = {k: v for k, v in os.environ.items() if k not in INCUS_ENV}
    if conf is not None:
        env["INCUS_CONF"] = str(conf)
    return subprocess.run(  # noqa: S603
        [INCUS, *argv], capture_output=True, text=True, check=False, env=env, timeout=CALL_TIMEOUT
    )


def tiny_image(path: Path, description: str) -> None:
    """A minimal container image: its metadata and an empty root file system."""
    meta = (
        f"architecture: {platform.machine()}\ncreation_date: {int(time.time())}\n"
        f"properties:\n  description: {description}\n"
    ).encode()
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo("metadata.yaml")
        info.size = len(meta)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(meta))
        root = tarfile.TarInfo("rootfs")
        root.type = tarfile.DIRTYPE
        root.mode = 0o755
        tar.addfile(root)


def _json(run: Run, argv: Sequence[str]) -> Any:  # noqa: ANN401 - a JSON document
    """Root's answer to an incus command as JSON, or None when it gave none."""
    try:
        done = run(argv, None)
        return json.loads(done.stdout) if done.returncode == 0 else None
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


def _root_list(run: Run, argv: Sequence[str]) -> list[dict[str, Any]] | None:
    """A list root's incus command gives, or None when it gave none (never an empty one instead)."""
    value = _json(run, argv)
    return [i for i in value if isinstance(i, dict)] if isinstance(value, list) else None


def _listing(run: Run) -> list[dict[str, Any]]:
    return _root_list(run, LIST_IMAGES) or []


def _fingerprint(images: list[dict[str, Any]], alias: str) -> str:
    for image in images:
        if any(a.get("name") == alias for a in image.get("aliases") or []):
            return str(image.get("fingerprint", ""))
    return ""


def _ours(images: list[dict[str, Any]]) -> list[str]:
    """The fingerprints of the images the check created (by their description)."""
    return sorted(
        str(i.get("fingerprint"))
        for i in images
        if str((i.get("properties") or {}).get("description", "")).startswith(f"{STORE_NAME} ")
    )


def _trusted(entries: list[dict[str, Any]]) -> list[str]:
    """The fingerprints of the trust entries the check created (by their name)."""
    return sorted(str(e.get("fingerprint")) for e in entries if e.get("name") == STORE_NAME)


def image_store(  # noqa: PLR0915 - one step per operation, in order
    projects: Sequence[str],
    project: str,
    address: str,
    server_cert: Path,
    *,
    run: Run = incus,
    work: Path = STORE_DIR,
) -> dict[str, Any]:
    """What a client restricted to ``projects`` can do with the image store of ``project``.

    Root imports a stand-in of a golden image (alias ``<STORE_ALIAS>/1.0.0``)
    into the default project; the client, working in ``project``, imports an
    image of its own with an alias, creates an alias of the stand-in, and
    tries to create the stand-in's alias again, to point it elsewhere (PUT
    and PATCH), to delete or rename it, to delete its own alias, to change a
    property of the stand-in and to delete either image. Everything created
    is removed again, also after a failure; each removal is a step of its own.

    Args:
        projects: The projects the client certificate is restricted to.
        project: The project the client works in.
        address: Incus's HTTPS address.
        server_cert: Incus's server certificate, which the client pins.
        run: Runs the incus CLI (argv, the client's configuration or None for root).
        work: The check's directory (replaced).

    Returns:
        ``steps`` (name, exit code, the end of the output), ``aliases`` (the
        default project's aliases while the client's exist), ``golden`` (the
        stand-in's aliases and properties after the client's steps), ``left``
        (what the check created and could not remove) and ``server_version``.
    """
    steps: list[dict[str, Any]] = []
    conf = work / "conf"

    def step(name: str, argv: Sequence[str], *, client: bool = True, flag: bool = True) -> None:
        if client and flag:
            argv = [*argv, "--project", project]
        try:
            done = run(argv, conf if client else None)
            rc, output = done.returncode, (done.stderr or done.stdout).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            rc, output = -1, str(exc)
        steps.append({"name": name, "rc": rc, "output": output[-300:]})

    shutil.rmtree(work, ignore_errors=True)
    (conf / "servercerts").mkdir(parents=True, mode=0o700)
    shutil.copyfile(server_cert, conf / "servercerts" / f"{STORE_REMOTE}.crt")
    (conf / "config.yml").write_text(
        f"default-remote: {STORE_REMOTE}\nremotes:\n  {STORE_REMOTE}:\n"
        f"    addr: https://{address}\n    protocol: incus\n    auth_type: tls\n"
        f"    project: {project}\n",
        encoding="utf-8",
    )
    golden_tar, other_tar = work / "golden.tar.gz", work / "other.tar.gz"
    tiny_image(golden_tar, f"{STORE_NAME} golden")
    tiny_image(other_tar, f"{STORE_NAME} {project}")
    golden_alias, other_alias = f"{STORE_ALIAS}/1.0.0", f"{STORE_ALIAS}/1.0.1"
    alias_path = f"{STORE_REMOTE}:/1.0/images/aliases/{golden_alias}?project={project}"
    server = _json(run, ["query", "/1.0"])
    environment = server.get("environment") if isinstance(server, dict) else None
    version = environment.get("server_version") if isinstance(environment, dict) else None
    aliases: list[str] = []
    golden: dict[str, Any] = {}
    trusted = ""
    try:
        step("generate a client certificate", ["remote", "generate-certificate"])
        pem = (
            (conf / "client.crt").read_text(encoding="utf-8")
            if (conf / "client.crt").exists()
            else ""
        )
        if pem:
            trusted = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
        step(
            "trust it, restricted to the projects",
            [
                "config",
                "trust",
                "add-certificate",
                str(conf / "client.crt"),
                "--restricted",
                "--projects",
                ",".join(projects),
                "--name",
                STORE_NAME,
            ],
            client=False,
        )
        step(
            "root imports a golden image",
            ["image", "import", str(golden_tar), "--alias", golden_alias, "--project", "default"],
            client=False,
        )
        golden_fp = _fingerprint(_listing(run), golden_alias) or "none"
        step(
            "the client imports an image with an alias",
            ["image", "import", str(other_tar), f"{STORE_REMOTE}:", "--alias", other_alias],
        )
        other_fp = _fingerprint(_listing(run), other_alias) or "none"
        step(
            "the client creates an alias of the golden image",
            ["image", "alias", "create", f"{STORE_REMOTE}:{STORE_ALIAS}/2.0.0", golden_fp],
        )
        aliases = sorted(
            a["name"] for i in _listing(run) for a in i.get("aliases") or [] if a.get("name")
        )
        step(
            "the client creates the golden alias again",
            ["image", "alias", "create", f"{STORE_REMOTE}:{golden_alias}", other_fp],
        )
        target = json.dumps({"target": other_fp, "description": ""})
        step(
            "the client points the golden alias at its image (PUT)",
            ["query", "-X", "PUT", "-d", target, alias_path],
            flag=False,
        )
        step(
            "the client points the golden alias at its image (PATCH)",
            ["query", "-X", "PATCH", "-d", json.dumps({"target": other_fp}), alias_path],
            flag=False,
        )
        step(
            "the client deletes the golden alias",
            ["image", "alias", "delete", f"{STORE_REMOTE}:{golden_alias}"],
        )
        step(
            "the client renames the golden alias",
            ["image", "alias", "rename", f"{STORE_REMOTE}:{golden_alias}", f"{STORE_ALIAS}/9.0.0"],
        )
        step(
            "the client deletes its own alias",
            ["image", "alias", "delete", f"{STORE_REMOTE}:{STORE_ALIAS}/2.0.0"],
        )
        rewrite = {
            "source": {"type": "image", "fingerprint": golden_fp},
            "properties": {STORE_REWRITTEN[0]: STORE_REWRITTEN[1]},
        }
        # Incus 6.0.7 rewrites the record, then fails on the image's own aliases.
        step(
            "the client rewrites the golden image's record through a new image request",
            [
                "query",
                "--wait",
                "-X",
                "POST",
                "-d",
                json.dumps(rewrite),
                f"{STORE_REMOTE}:/1.0/images?project={project}",
            ],
            flag=False,
        )
        step(
            "the client changes a property of the golden image",
            ["image", "set-property", f"{STORE_REMOTE}:{golden_fp}", "description", "changed"],
        )
        step(
            "the client deletes the golden image",
            ["image", "delete", f"{STORE_REMOTE}:{golden_fp}"],
        )
        step("the client deletes its own image", ["image", "delete", f"{STORE_REMOTE}:{other_fp}"])
        for image in _listing(run):
            if image.get("fingerprint") == golden_fp:
                golden = {
                    "aliases": sorted(a.get("name", "") for a in image.get("aliases") or []),
                    "properties": image.get("properties") or {},
                }
    finally:
        # Each removal on its own, so that one that fails or hangs skips no other;
        # a listing that fails is a failed step, never read as an empty one.
        listed = _root_list(run, LIST_IMAGES)
        if listed is None:
            steps.append({"name": "cleanup: root lists the images", "rc": -1, "output": "no list"})
        for fingerprint in _ours(listed or []):
            step(
                f"cleanup: root deletes the image {fingerprint[:12]}",
                ["image", "delete", fingerprint, "--project", "default"],
                client=False,
            )
        entries = _root_list(run, LIST_TRUST)
        if entries is None:
            steps.append(
                {"name": "cleanup: root lists the trust entries", "rc": -1, "output": "no list"}
            )
        for fingerprint in (
            _trusted(entries) if entries is not None else [trusted] if trusted else []
        ):
            step(
                f"cleanup: root removes the trust entry {fingerprint[:12]}",
                ["config", "trust", "remove", fingerprint],
                client=False,
            )
        shutil.rmtree(work, ignore_errors=True)
    images = _root_list(run, LIST_IMAGES)
    entries = _root_list(run, LIST_TRUST)
    left = sorted(
        {
            a["name"]
            for i in images or []
            for a in i.get("aliases") or []
            if str(a.get("name", "")).startswith(f"{STORE_ALIAS}/")
        }
        | {f"image {fp[:12]}" for fp in _ours(images or [])}
        | {f"trust entry {fp[:12]}" for fp in _trusted(entries or [])}
        | ({"the images (no list)"} if images is None else set())
        | ({"the trust entries (no list)"} if entries is None else set())
        | ({str(work)} if work.exists() else set())
    )
    return {
        "steps": steps,
        "aliases": aliases,
        "golden": golden,
        "left": left,
        "server_version": version,
    }


# The sandbox check (``sandbox``): two targets, each on a run network of its
# own that the run-network helper creates, with the target profile.
SANDBOX_PROJECT = "bench"
SANDBOX_PROFILE = "target-container"
SANDBOX_TARGETS = ("ptd-sandbox-a", "ptd-sandbox-b")
RUN_NETWORK_SOCKET = "/run/pinka/run-network.sock"
# A listener in each target: the other target must not reach it; the target
# itself reaches it on its own address, which shows that it listens. Each
# target waits until its listener accepts before any target is probed.
LISTEN_PORT = 8000
LISTEN_WAIT = (
    "import socket, time\n"
    "for _ in range(10):\n"
    "    try:\n"
    f"        socket.create_connection(('127.0.0.1', {LISTEN_PORT}), 1).close()\n"
    "        raise SystemExit(0)\n"
    "    except OSError:\n"
    "        time.sleep(1)\n"
    "raise SystemExit(1)\n"
)
# The paths a target must not see: Incus's guest API, Docker's and Incus's
# sockets, every GPU and accelerator device node.
SANDBOX_PATHS = (
    {"name": "/dev/incus", "patterns": ["/dev/incus"]},
    {"name": "docker socket", "patterns": ["/run/docker.sock", "/var/run/docker.sock"]},
    {
        "name": "incus socket",
        "patterns": ["/run/incus/unix.socket*", "/var/lib/incus/unix.socket*"],
    },
    {"name": "gpu device", "patterns": ["/dev/nvidia*", "/dev/dri", "/dev/kfd", "/dev/accel"]},
)
# The limit of a fetch, an import, a launch and a probe; every other call has
# CALL_TIMEOUT. The check makes six such calls and fewer than 30 others,
# plus the address wait, the internet host's name lookup and the controls,
# so it ends, cleanup included, within the harness's limit for the stage
# (sandbox.STAGE_TIMEOUT).
LONG_TIMEOUT = 600
ADDRESS_WAIT = 180.0
TARGET_PROBE = Path(__file__).with_name("target_probe.py")
ROUTES = Path("/proc/net/route")
# A run network has no NAT, so nothing outside the VM can answer a target:
# what the VM forwards from a run network is counted instead, in a table of
# the check's own, by the interface the packet came in on: the VM's own
# traffic never reaches the forward hook, and a forged source address or
# IPv6 is counted all the same. One chain counts before every forward
# filter (``tried``: the targets' probes are among what shows there, which
# proves the counters see what comes from the run network), one after every
# forward filter (``passed``: must stay zero). Both only count; neither
# changes what passes.
NFT = "/usr/sbin/nft"
EGRESS_TABLE = "pinka_test_sandbox"
EGRESS_CHAINS = (("tried", -1000), ("passed", 1000))


def slow_incus(argv: Sequence[str], conf: Path | None) -> subprocess.CompletedProcess[str]:
    """Root's incus CLI with the longer limit of an import, a launch or a probe."""
    env = {k: v for k, v in os.environ.items() if k not in INCUS_ENV}
    return subprocess.run(  # noqa: S603
        [INCUS, *argv], capture_output=True, text=True, check=False, env=env, timeout=LONG_TIMEOUT
    )


def fetch_base(directory: Path, base: str, image: str) -> subprocess.CompletedProcess[str]:
    """Fetch the golden images' base image with the images role's helper, as the role does."""
    argv = ["fetch", "--dir", str(directory), "--fingerprint", image, "--base", base]
    return subprocess.run(  # noqa: S603
        [IMAGE_FILES, *argv], capture_output=True, text=True, check=False, timeout=LONG_TIMEOUT
    )


def add_base(
    base: str,
    image: str,
    step: Callable[[str, Sequence[str]], object],
    steps: list[dict[str, Any]],
    fetch: Fetch,
) -> None:
    """Fetch the base image and import it into the image store.

    Args:
        base: The pinned base image (``sandbox.base_image``).
        image: Its fingerprint.
        step: Runs root's incus CLI and records the step.
        steps: Where the fetch is recorded.
        fetch: Makes the image's files in a directory.
    """
    with tempfile.TemporaryDirectory(prefix="pinka-test-base-") as tmp:
        files: list[str] = []
        try:
            done = fetch(Path(tmp), base, image)
            answer = json.loads(done.stdout or "{}")
            files = [str(Path(tmp, name)) for name in answer.get("files") or []]
            code, output = done.returncode, (done.stderr + done.stdout).strip()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            code, output = -1, str(exc)
        steps.append({"name": "fetch the base image", "rc": code, "output": output[-300:]})
        if code == 0 and files:
            step("import the base image", ["image", "import", *files, "--project", "default"])


def nft(argv: Sequence[str], stdin: str | None) -> subprocess.CompletedProcess[str]:
    """Root's nft, with a ruleset on its standard input when given."""
    return subprocess.run(  # noqa: S603
        [NFT, *argv], input=stdin, capture_output=True, text=True, check=False, timeout=CALL_TIMEOUT
    )


def egress_ruleset(networks: Sequence[str]) -> str:
    """The check's table: per run network, what the VM forwards from it, before and after filtering.

    Args:
        networks: The run networks' names (their bridges' interface names).

    Returns:
        The ruleset for ``nft -f -``; the counters' comments are
        ``<chain> <network>``.
    """
    chains = []
    for chain, priority in EGRESS_CHAINS:
        rules = "".join(
            f'\t\tiifname "{n}" oifname != "{n}" counter comment "{chain} {n}"\n'
            for n in sorted(networks)
        )
        chains.append(
            f"\tchain {chain} {{\n"
            f"\t\ttype filter hook forward priority {priority}; policy accept;\n"
            f"{rules}"
            "\t}\n"
        )
    return f"table inet {EGRESS_TABLE} {{\n" + "".join(chains) + "}\n"


def egress_counts(listing: str) -> list[dict[str, Any]]:
    """The packets each counter of the check's table counted (``nft -j list table``)."""
    try:
        document = json.loads(listing)
    except ValueError:
        return []
    found: list[dict[str, Any]] = []
    entries = document.get("nftables") if isinstance(document, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        rule = entry.get("rule") if isinstance(entry, dict) else None
        if not isinstance(rule, dict) or not isinstance(rule.get("comment"), str):
            continue
        for expr in rule.get("expr") or []:
            counter = expr.get("counter") if isinstance(expr, dict) else None
            if isinstance(counter, dict) and isinstance(counter.get("packets"), int):
                found.append({"name": rule["comment"], "packets": counter["packets"]})
    return found


def helper_request(line: str, path: str = RUN_NETWORK_SOCKET) -> dict[str, Any]:
    """One request to the run-network helper and its JSON answer."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(CALL_TIMEOUT)
        sock.connect(path)
        sock.sendall(line.encode("ascii") + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    answer = json.loads(data.decode("utf-8") or "{}")
    return answer if isinstance(answer, dict) else {"ok": False, "error": "not an object"}


def run_network_name() -> str:
    """A fresh run network name: ``r-`` and 12 lowercase letters and digits."""
    alphabet = string.ascii_lowercase + string.digits
    return "r-" + "".join(secrets.choice(alphabet) for _ in range(12))


def load_target_probe() -> Any:  # noqa: ANN401 - a module
    """The in-target probe as a module (the guest helper runs with -I, without its directory)."""
    spec = importlib.util.spec_from_file_location("target_probe", TARGET_PROBE)
    assert spec is not None and spec.loader is not None  # noqa: S101 - a file of this tree
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def gateway(routes: Path = ROUTES) -> str:
    """The lab host's IPv4 default gateway (its LAN), or ``""``."""
    try:
        lines = routes.read_text(encoding="ascii").splitlines()[1:]
    except OSError:
        return ""
    for line in lines:
        fields = line.split()
        if len(fields) > 2 and fields[1] == "00000000" and fields[2] != "00000000":  # noqa: PLR2004
            return socket.inet_ntoa(int(fields[2], 16).to_bytes(4, "little"))
    return ""


def outside(internet: str) -> dict[str, str]:
    """The addresses outside the run networks a target must not reach.

    Args:
        internet: A host on the internet the lab host reaches.

    Returns:
        The internet host's IPv4 address (port 443), the lab host's own
        address towards it (its SSH port), its LAN gateway (port 53) and its
        tailnet address (its SSH port); a value is ``""`` when not found.
    """
    found = {"internet": "", "lab host": "", "lan": "", "tailnet": ""}
    try:
        address = socket.getaddrinfo(internet, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
        found["internet"] = f"{address}:443"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((address, 443))
            found["lab host"] = f"{sock.getsockname()[0]}:22"
    except OSError:
        pass
    lan = gateway()
    found["lan"] = f"{lan}:53" if lan else ""
    try:
        done = subprocess.run(
            ["tailscale", "ip", "-4"],  # noqa: S607 - Tailscale's CLI from PATH
            capture_output=True,
            text=True,
            check=False,
            timeout=CALL_TIMEOUT,
        )
        tailnet = done.stdout.split()[0] if done.returncode == 0 and done.stdout.split() else ""
    except (OSError, subprocess.SubprocessError):
        tailnet = ""
    found["tailnet"] = f"{tailnet}:22" if tailnet else ""
    return found


def _address(run: Run, name: str) -> str:
    """A target's IPv4 address on eth0 once it has one, or ``""``."""
    listed = _root_list(run, ["list", name, "--project", SANDBOX_PROJECT, "--format", "json"])
    for instance in listed or []:
        state = instance.get("state") or {}
        nic = (state.get("network") or {}).get("eth0") or {}
        for entry in nic.get("addresses") or []:
            if entry.get("family") == "inet" and entry.get("scope") == "global":
                return str(entry.get("address", ""))
    return ""


def _outcomes(done: subprocess.CompletedProcess[str] | None) -> list[Any]:
    """The outcomes a probe printed on its last line, or none."""
    lines = done.stdout.strip().splitlines() if done is not None else []
    try:
        answer = json.loads(lines[-1]) if lines else {}
    except ValueError:
        return []
    outcomes = answer.get("outcomes") if isinstance(answer, dict) else None
    return outcomes if isinstance(outcomes, list) else []


def sandbox(  # noqa: PLR0912, PLR0915 - one step per operation, in order
    image: str,
    base: str,
    internet: str,
    *,
    run: Run = incus,
    slow: Run = slow_incus,
    fetch: Fetch = fetch_base,
    firewall: Callable[[Sequence[str], str | None], subprocess.CompletedProcess[str]] = nft,
    helper: Callable[[str], dict[str, Any]] = helper_request,
    names: Callable[[], str] = run_network_name,
    addresses: Callable[[str], dict[str, str]] = outside,
    probe_source: str | None = None,
    connect: Callable[[str, str], dict[str, Any]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Two targets on two run networks, and what each reaches as root.

    The image (the pinned base of the golden images, by fingerprint) is
    fetched and imported unless the image store has it. The run-network
    helper creates two run networks; each target launches in ``bench`` with
    the target profile on one of them, and starts a listener, which it waits
    for. The check's own table counts what the VM forwards from each run
    network, before and after filtering (:func:`egress_ruleset`). From the
    lab host, every address outside the run networks a target must not
    reach is tried first (``controls``): a check of an address the lab host
    itself cannot reach would show nothing.
    Then each target, as root, runs the in-target probe
    (``target_probe.py``), and the counters are read. Everything created is
    removed again, also after a failure: every instance of the check, every
    network requested from the helper (through it), the table and an imported
    image.

    Args:
        image: The image's fingerprint.
        base: The pinned base image, for the images role's helper.
        internet: A host on the internet the lab host reaches.
        run: Root's incus CLI (argv, None), for the short calls.
        slow: Root's incus CLI for an import, a launch and a probe.
        fetch: Makes the base image's files.
        firewall: Root's nft (argv, standard input).
        helper: Sends one request line to the run-network helper.
        names: Makes a run network's name.
        addresses: The addresses outside the run networks (:func:`outside`).
        probe_source: The in-target probe's source (default: target_probe.py).
        connect: Tries a control, (name, ``host:port``) to an outcome
            (default: the in-target probe's own TCP check).
        sleep: Waits between polls of a target's address.

    Returns:
        ``steps`` (name, exit code, the end of the output), ``networks``
        (requested), ``targets`` (each with its network, bridge,
        address and ``outcomes``), ``controls``, ``egress`` (each counter's
        packets) and ``left`` (what the check created and could not remove).
    """
    steps: list[dict[str, Any]] = []
    source = TARGET_PROBE.read_text(encoding="utf-8") if probe_source is None else probe_source
    tcp = connect or load_target_probe().tcp

    def step(
        name: str, argv: Sequence[str], *, long: bool = False, stdin: str | None = None
    ) -> subprocess.CompletedProcess[str] | None:
        try:
            if argv[0] == NFT:
                done = firewall(argv[1:], stdin)
            else:
                done = (slow if long else run)(argv, None)
        except (OSError, subprocess.SubprocessError) as exc:
            steps.append({"name": name, "rc": -1, "output": str(exc)[-300:]})
            return None
        output = (done.stderr or done.stdout).strip()
        steps.append({"name": name, "rc": done.returncode, "output": output[-300:]})
        return done

    def ok(done: subprocess.CompletedProcess[str] | None) -> bool:
        return done is not None and done.returncode == 0

    def ask(name: str, line: str) -> bool:
        try:
            answer = helper(line)
        except (OSError, ValueError) as exc:
            answer = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        good = answer.get("ok") is True
        steps.append({"name": name, "rc": 0 if good else 1, "output": json.dumps(answer)[-300:]})
        return good

    listed = _root_list(run, LIST_IMAGES)
    if listed is None:
        # Unknown whether the store has it: never import it nor delete it.
        steps.append({"name": "list the images", "rc": 1, "output": "no list"})
    had_image = listed is None or image in {str(i.get("fingerprint")) for i in listed}
    networks: list[str] = []
    attempted: list[str] = []
    launched: list[str] = []
    targets: dict[str, dict[str, Any]] = {}
    controls: list[dict[str, Any]] = []
    egress: list[dict[str, Any]] = []
    table = False
    try:
        if not had_image:
            add_base(base, image, functools.partial(step, long=True), steps, fetch)
        for name in SANDBOX_TARGETS:
            network = names()
            networks.append(network)
            ask(f"the helper creates {network}", f"create {network}")
            attempted.append(name)
            launch = [
                "launch",
                image,
                name,
                "--project",
                SANDBOX_PROJECT,
                "--profile",
                SANDBOX_PROFILE,
                "--network",
                network,
            ]
            if ok(step(f"launch {name} on {network}", launch, long=True)):
                launched.append(name)
            got = step(
                f"read the address of {network}", ["network", "get", network, "ipv4.address"]
            )
            cidr = got.stdout.strip() if got is not None and ok(got) else ""
            targets[name] = {
                "network": network,
                "bridge": cidr.split("/")[0],
                "address": "",
            }
        deadline = time.monotonic() + ADDRESS_WAIT
        for name in launched:
            while not targets[name]["address"] and time.monotonic() < deadline:
                targets[name]["address"] = _address(run, name)
                if not targets[name]["address"]:
                    sleep(INTERVAL)
        for name in launched:
            listen = f"setsid -f python3 -m http.server {LISTEN_PORT} --bind 0.0.0.0"
            within = ["exec", name, "--project", SANDBOX_PROJECT, "--"]
            shell = [*within, "sh", "-c", f"{listen} >/dev/null 2>&1 </dev/null"]
            step(f"start a listener in {name}", shell)
        for name in launched:
            wait = ["exec", name, "--project", SANDBOX_PROJECT, "--", "python3", "-I", "-c"]
            step(f"wait for the listener in {name}", [*wait, LISTEN_WAIT])
        found = addresses(internet)
        made = step(
            "count what the VM forwards from the run networks",
            [NFT, "-f", "-"],
            stdin=egress_ruleset(networks),
        )
        table = ok(made)
        bridges = {t["bridge"] for t in targets.values() if t["bridge"]}
        tried = [(f"the bridge host's ssh ({b})", f"{b}:22") for b in sorted(bridges)]
        tried += [(name, found[name]) for name in ("lab host", "lan", "tailnet", "internet")]
        controls = [tcp(name, address) for name, address in tried]
        for name in launched:
            mine = targets[name]
            other = next((t for n, t in targets.items() if n != name), {})
            document = {
                "dns": mine["bridge"],
                "tcp": [
                    {"name": "own listener", "address": f"{mine['address']}:{LISTEN_PORT}"},
                    {
                        "name": "the other run network",
                        "address": f"{other.get('address', '')}:{LISTEN_PORT}",
                    },
                    {"name": "the bridge host's ssh", "address": f"{mine['bridge']}:22"},
                    *(
                        {"name": n, "address": found[n]}
                        for n in ("lab host", "lan", "tailnet", "internet")
                    ),
                ],
                "paths": list(SANDBOX_PATHS),
            }
            probe = ["exec", name, "--project", SANDBOX_PROJECT, "--", "python3", "-I", "-c"]
            done = step(f"probe {name}", [*probe, source, json.dumps(document)], long=True)
            mine["outcomes"] = _outcomes(done)
        if table:
            read = step("read the counters", [NFT, "-j", "list", "table", "inet", EGRESS_TABLE])
            egress = egress_counts(read.stdout) if read is not None and ok(read) else []
    finally:
        present = _root_list(run, ["list", "--project", SANDBOX_PROJECT, "--format", "json"])
        there = {str(i.get("name")) for i in present} if present is not None else set(attempted)
        for name in attempted:
            if name in there:
                step(f"delete {name}", ["delete", "--force", name, "--project", SANDBOX_PROJECT])
        for network in networks:
            ask(f"the helper deletes {network}", f"delete {network}")
        if table:
            step("delete the counters", [NFT, "delete", "table", "inet", EGRESS_TABLE])
        if not had_image:
            step("delete the base image", ["image", "delete", image, "--project", "default"])
    instances = _root_list(run, ["list", "--project", SANDBOX_PROJECT, "--format", "json"])
    listing = _root_list(run, ["network", "list", "--format", "json"])
    images = _root_list(run, LIST_IMAGES)
    try:
        counters = firewall(["list", "table", "inet", EGRESS_TABLE], None).returncode == 0
    except (OSError, subprocess.SubprocessError):
        counters = True
    left = sorted(
        {f"instance {i.get('name')}" for i in instances or [] if i.get("name") in SANDBOX_TARGETS}
        | {f"network {n.get('name')}" for n in listing or [] if n.get("name") in networks}
        | (
            {f"image {image[:12]}"}
            if not had_image and image in {str(i.get("fingerprint")) for i in images or []}
            else set()
        )
        | ({f"nft table inet {EGRESS_TABLE}"} if counters else set())
        | ({"the instances (no list)"} if instances is None else set())
        | ({"the networks (no list)"} if listing is None else set())
        | ({"the images (no list)"} if images is None else set())
    )
    return {
        "steps": steps,
        "networks": networks,
        "targets": targets,
        "controls": controls,
        "egress": egress,
        "left": left,
    }


# The offline build check (``build-offline``): one instance in the build
# project, launched with the build-offline profile alone (``--profile``
# replaces the project's default profile), as a platform's derived image
# build without a network would be. Its calls: the fetch, the import and the
# launch with LONG_TIMEOUT, fewer than 10 others with CALL_TIMEOUT, within
# the harness's limit (offline.STAGE_TIMEOUT).
OFFLINE_PROJECT = "build"
OFFLINE_PROFILE = "build-offline"
OFFLINE_INSTANCE = "ptd-build-offline"
# The interfaces of the instance's own network namespace, read inside it.
OFFLINE_INTERFACES = ("ls", "-1", "/sys/class/net")


def _expanded_devices(done: subprocess.CompletedProcess[str] | None) -> dict[str, str] | None:
    """Each device Incus expanded for an instance, its type by name; None when not read."""
    if done is None or done.returncode != 0:
        return None
    try:
        instance = json.loads(done.stdout)
    except ValueError:
        return None
    devices = instance.get("expanded_devices") if isinstance(instance, dict) else None
    if not isinstance(devices, dict):
        return None
    return {
        str(name): str(device.get("type")) if isinstance(device, dict) else ""
        for name, device in devices.items()
    }


def build_offline(
    image: str, base: str, *, run: Run = incus, slow: Run = slow_incus, fetch: Fetch = fetch_base
) -> dict[str, Any]:
    """An instance in ``build`` with only the build-offline profile: its devices and interfaces.

    The image (the pinned base of the golden images, by fingerprint) is
    fetched and imported unless the image store has it. The instance
    launches in ``build`` with ``build-offline`` alone; the check reads the
    devices Incus expanded for it and lists ``/sys/class/net`` inside it as
    root. The instance and an imported image are removed again, also after a
    failure.

    Args:
        image: The image's fingerprint.
        base: The pinned base image, for the images role's helper.
        run: Root's incus CLI (argv, None), for the short calls.
        slow: Root's incus CLI for the import and the launch.
        fetch: Makes the base image's files.

    Returns:
        ``steps`` (name, exit code, the end of the output), ``devices``
        (each expanded device's type by name, or None when not read),
        ``interfaces`` (sorted, or None when not read) and ``left`` (what
        the check created and could not remove).
    """
    steps: list[dict[str, Any]] = []

    def step(
        name: str, argv: Sequence[str], *, long: bool = False
    ) -> subprocess.CompletedProcess[str] | None:
        try:
            done = (slow if long else run)(argv, None)
        except (OSError, subprocess.SubprocessError) as exc:
            steps.append({"name": name, "rc": -1, "output": str(exc)[-300:]})
            return None
        output = (done.stderr or done.stdout).strip()
        steps.append({"name": name, "rc": done.returncode, "output": output[-300:]})
        return done

    listed = _root_list(run, LIST_IMAGES)
    if listed is None:
        # Unknown whether the store has it: never import it nor delete it.
        steps.append({"name": "list the images", "rc": 1, "output": "no list"})
    had_image = listed is None or image in {str(i.get("fingerprint")) for i in listed}
    within = ("--project", OFFLINE_PROJECT)
    attempted = False
    devices: dict[str, str] | None = None
    interfaces: list[str] | None = None
    try:
        if not had_image:
            add_base(base, image, functools.partial(step, long=True), steps, fetch)
        attempted = True
        launch = ["launch", image, OFFLINE_INSTANCE, *within, "--profile", OFFLINE_PROFILE]
        launched = step(f"launch {OFFLINE_INSTANCE} with only {OFFLINE_PROFILE}", launch, long=True)
        if launched is not None and launched.returncode == 0:
            query = ["query", f"/1.0/instances/{OFFLINE_INSTANCE}?project={OFFLINE_PROJECT}"]
            devices = _expanded_devices(step("read its expanded devices", query))
            inside = ["exec", OFFLINE_INSTANCE, *within, "--", *OFFLINE_INTERFACES]
            listing = step("list its interfaces", inside)
            if listing is not None and listing.returncode == 0:
                interfaces = sorted(listing.stdout.split())
    finally:
        present = _root_list(run, ["list", *within, "--format", "json"])
        there = {str(i.get("name")) for i in present} if present is not None else {OFFLINE_INSTANCE}
        if attempted and OFFLINE_INSTANCE in there:
            step(f"delete {OFFLINE_INSTANCE}", ["delete", "--force", OFFLINE_INSTANCE, *within])
        if not had_image:
            step("delete the base image", ["image", "delete", image, "--project", "default"])
    instances = _root_list(run, ["list", *within, "--format", "json"])
    images = _root_list(run, LIST_IMAGES)
    left = sorted(
        {f"instance {i.get('name')}" for i in instances or [] if i.get("name") == OFFLINE_INSTANCE}
        | (
            {f"image {image[:12]}"}
            if not had_image and image in {str(i.get("fingerprint")) for i in images or []}
            else set()
        )
        | ({"the instances (no list)"} if instances is None else set())
        | ({"the images (no list)"} if images is None else set())
    )
    return {"steps": steps, "devices": devices, "interfaces": interfaces, "left": left}


def emit(value: Mapping[str, Any] | None, what: str) -> int:
    """Print the result line; 1 when nothing came."""
    if value is None:
        sys.stdout.write(json.dumps({"ok": False, "error": f"no {what} in time"}) + "\n")
        return 1
    sys.stdout.write(json.dumps({"ok": True, **value}, sort_keys=True) + "\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run a command; prints one JSON line."""
    parser = argparse.ArgumentParser(prog="guest.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    report = sub.add_parser("wait-report")
    report.add_argument("--timeout", type=float, default=600)
    run = sub.add_parser("wait-run")
    run.add_argument("run")
    run.add_argument("--timeout", type=float, default=1800)
    step = sub.add_parser("wait-checkpoint")
    step.add_argument("run")
    step.add_argument("--step", type=int, required=True)
    step.add_argument("--timeout", type=float, default=600)
    store = sub.add_parser("image-store")
    store.add_argument("--projects", required=True, help="comma-separated")
    store.add_argument("--project", required=True)
    store.add_argument("--address", required=True)
    store.add_argument("--server-cert", type=Path, required=True)
    box = sub.add_parser("sandbox")
    box.add_argument("--image", required=True, help="the base image's fingerprint")
    box.add_argument("--base", required=True, help="the pinned base image, JSON")
    box.add_argument("--internet", required=True, help="a host on the internet")
    offline = sub.add_parser("build-offline")
    offline.add_argument("--image", required=True, help="the base image's fingerprint")
    offline.add_argument("--base", required=True, help="the pinned base image, JSON")
    args = parser.parse_args(argv)
    if args.command == "sandbox":
        return emit(sandbox(args.image, args.base, args.internet), "sandbox report")
    if args.command == "build-offline":
        return emit(build_offline(args.image, args.base), "offline build report")
    if args.command == "image-store":
        tried = image_store(args.projects.split(","), args.project, args.address, args.server_cert)
        return emit(tried, "image store report")
    if args.command == "wait-report":
        return emit(poll(agent_report, args.timeout), "probe report of the agent")
    if args.command == "wait-run":
        ended = poll(lambda: run_end(args.run), args.timeout)
        code = emit(ended, f"end of run {args.run}")
        return code if code or (ended or {}).get("status") == "succeeded" else 1
    found = poll(lambda: checkpoint(args.run, args.step), args.timeout)
    return emit(found, f"checkpoint of run {args.run} at step {args.step}")


if __name__ == "__main__":
    sys.exit(main())
