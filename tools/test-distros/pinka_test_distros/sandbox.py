"""The ``sandbox`` stage: two targets on two run networks, as a compromised target sees them.

The guest helper (``guest.py sandbox``) fetches the golden images' pinned
base image (``versions.lock.yml`` ``incus_base_images``, for the VM's
architecture) with the images role's own helper, has the run-network helper
create two run networks, launches a target on each in ``bench`` with the
target profile, and runs the in-target probe in each as root. This module
names the image and compares the report with what a target may reach: Incus's DNS on its
own bridge and its own listener (which shows that it listens), nothing
else. Every address outside the run networks is first tried from the lab
host itself (the controls): a check of an address the lab host cannot
reach either would show nothing, so a control that fails fails the stage.
A run network has no NAT, so no host outside the VM could answer a
target: what the VM forwards from each run network is counted instead, by
the interface it came in on. Before every forward filter something must
show (the control: the counters see what the VM is asked to forward from
the run network, the targets' probes among it); after every forward
filter nothing may pass.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

INFRA = Path(__file__).resolve().parents[3]
LOCK = INFRA / "versions.lock.yml"
# The base image of the golden images the targets are made from.
BASE_IMAGE = "ubuntu-24.04"
# A host on the internet: the server the lab host downloads the base from.
INTERNET = "cloud-images.ubuntu.com"
# The stage's limit: six calls of guest.LONG_TIMEOUT (the fetch, the import,
# two launches, two probes), fewer than 30 of guest.CALL_TIMEOUT, the address
# wait, the name lookup of the internet host and the controls, cleanup
# included, with a margin.
STAGE_TIMEOUT = 5100.0
# The forwarding counters' chains (guest.EGRESS_CHAINS): before and after
# every forward filter.
CHAINS = ("tried", "passed")
# What a target may reach; every other outcome must be unreached.
ALLOWED = ("dns on the bridge", "own listener")
# Every check each target must report (guest.sandbox's document).
CHECKS = (
    "dns on the bridge",
    "own listener",
    "the other run network",
    "the bridge host's ssh",
    "lab host",
    "lan",
    "tailnet",
    "internet",
    "/dev/incus",
    "docker socket",
    "incus socket",
    "gpu device",
)
TARGETS = 2
# The addresses outside the run networks, each tried by the lab host first
# (guest.outside), besides each bridge's SSH port.
OUTSIDE = ("lab host", "lan", "tailnet", "internet")


class SandboxError(Exception):
    """The lock pins no base image for the VM's architecture."""


def base_image(arch: str, lock: Path = LOCK) -> tuple[str, str]:
    """The pinned base image of the golden images for an architecture.

    Args:
        arch: The VM's architecture (``x86_64`` or ``aarch64``).
        lock: ``versions.lock.yml``.

    Returns:
        ``(base, fingerprint)``: the image as the images role hands it to its
        helper (``image-files fetch --base``, JSON), and its fingerprint.

    Raises:
        SandboxError: When the lock pins none.
    """
    data = yaml.safe_load(lock.read_text(encoding="utf-8"))
    entry = ((data.get("incus_base_images") or {}).get("images") or {}).get(BASE_IMAGE) or {}
    fingerprint = str((entry.get("fingerprints") or {}).get(arch) or "")
    if len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):  # noqa: PLR2004
        raise SandboxError(
            f"versions.lock.yml pins no fingerprint of {BASE_IMAGE} for {arch} (incus_base_images)"
        )
    base = {
        **entry["rootfs"][arch],
        "name": BASE_IMAGE,
        "architecture": arch,
        **{key: entry[key] for key in ("release", "variant", "build")},
    }
    return json.dumps(base, sort_keys=True), fingerprint


def compare(report: Mapping[str, Any]) -> list[str]:
    """Differences between the guest helper's report and what a target may reach.

    Args:
        report: ``guest.sandbox``'s report.

    Returns:
        One message per difference: a failed step; a control the lab host
        could not reach or did not try; a check a target did not run, ran
        twice, or that came out otherwise than allowed; a packet the VM
        forwarded from a run network past its forward filters, a counter
        that was not read, or a run network the counters saw nothing from;
        anything left behind. Empty when the targets are isolated as they
        must be.
    """
    problems = [
        f"step failed: {s.get('name')} (exit {s.get('rc')}: {s.get('output')})"
        for s in report.get("steps") or []
        if s.get("rc") != 0
    ]
    targets = report.get("targets") or {}
    bridges = sorted({str(t.get("bridge")) for t in targets.values() if t.get("bridge")})
    expected = [f"the bridge host's ssh ({b})" for b in bridges] + list(OUTSIDE)
    controls = {str(c.get("name")): c for c in report.get("controls") or []}
    for name in expected:
        control = controls.get(name)
        if control is None:
            problems.append(f"control: {name} was not tried")
        elif control.get("reached") is not True:
            problems.append(
                f"control: the lab host does not reach {name}"
                f" ({control.get('detail')}), so the targets' check of it shows nothing"
            )
    if len(targets) != TARGETS:
        problems.append(f"{len(targets)} targets, expected {TARGETS}")
    networks = [t.get("network") for t in targets.values()]
    if len(set(networks)) != len(networks):
        problems.append(f"the targets share a run network: {networks}")
    for name, target in sorted(targets.items()):
        problems += _target(name, target)
    counted = {str(e.get("name")): e.get("packets") for e in report.get("egress") or []}
    for network in sorted(str(n) for n in networks):
        tried, passed = (counted.get(f"{chain} {network}") for chain in CHAINS)
        if not isinstance(tried, int) or not isinstance(passed, int):
            problems.append(f"the forwarding counters of {network} were not read")
            continue
        if not tried:
            problems.append(
                f"control: the forward hook saw nothing from {network} (no route, forwarding"
                " off or a drop before it), so its forwarding counter shows nothing"
            )
        if passed:
            problems.append(
                f"the VM forwarded {passed} packets from {network} past its forward filters"
            )
    problems += [f"left behind: {item}" for item in report.get("left") or []]
    return problems


def _target(name: str, target: Mapping[str, Any]) -> list[str]:
    """One target's differences: each check once, reached only where allowed."""
    problems: list[str] = []
    outcomes: dict[str, Mapping[str, Any]] = {}
    for outcome in target.get("outcomes") or []:
        check = outcome.get("name") if isinstance(outcome, dict) else None
        if not isinstance(check, str) or not isinstance(outcome.get("reached"), bool):
            problems.append(f"{name}: a malformed outcome: {outcome!r}"[:300])
        elif check not in CHECKS:
            problems.append(f"{name}: an unknown check: {check}")
        elif check in outcomes:
            problems.append(f"{name}: {check} was reported twice")
        else:
            outcomes[check] = outcome
    for check in CHECKS:
        outcome = outcomes.get(check)
        if outcome is None:
            problems.append(f"{name}: {check} was not tried")
        elif outcome["reached"] != (check in ALLOWED):
            verb = "does not reach" if check in ALLOWED else "reached"
            problems.append(f"{name} {verb} {check} ({outcome.get('detail')})")
    return problems
