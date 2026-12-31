"""The images stage's offline build check: the build-offline profile has no network.

A platform builds derived images without a network by launching in the
``build`` project with the ``build-offline`` profile alone: the build
profile's limits, root disk and state volume, and no network device at all
(not a NIC whose type is ``none``). The guest helper (``guest.py
build-offline``) launches such an instance from the golden images' pinned
base image (as the sandbox stage does, :func:`pinka_test_distros.sandbox.base_image`),
reads the devices Incus expanded for it and lists the interfaces inside it;
this module says what the report must show: the instance started, it has
only its root disk, and its only interface is ``lo``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# The guest helper's limit for the check: the fetch, the import and the
# launch (guest.LONG_TIMEOUT each) and fewer than 10 calls of guest.CALL_TIMEOUT,
# cleanup included, with a margin.
STAGE_TIMEOUT = 2400.0
# What the instance must have: its root disk as the only device, lo as the
# only interface.
DEVICES = {"root": "disk"}
INTERFACES = ["lo"]


def compare(report: Mapping[str, Any]) -> list[str]:
    """Every difference between the guest helper's report and an instance without a network.

    Args:
        report: ``guest.build_offline``'s report.

    Returns:
        One message per difference: a failed step; devices or interfaces
        that were not read or are not exactly the root disk and ``lo``;
        anything left behind. Empty when the instance started with nothing
        but ``lo``.
    """
    problems = [
        f"step failed: {s.get('name')} (exit {s.get('rc')}: {s.get('output')})"
        for s in report.get("steps") or []
        if s.get("rc") != 0
    ]
    devices = report.get("devices")
    if devices is None:
        problems.append("the instance's devices were not read")
    elif devices != DEVICES:
        shown = ", ".join(f"{name} ({kind})" for name, kind in sorted(devices.items()))
        problems.append(f"the instance's devices are {shown or 'none'}, not only its root disk")
    interfaces = report.get("interfaces")
    if interfaces is None:
        problems.append("the instance's interfaces were not read")
    elif interfaces != INTERFACES:
        problems.append(f"the instance's interfaces are {interfaces}, not only lo")
    if report.get("left"):
        problems.append(f"left behind: {', '.join(report['left'])}")
    return problems
