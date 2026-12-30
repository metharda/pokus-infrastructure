"""The VM provider starts the hypervisor's guest agent only where it can run."""

from __future__ import annotations

from typing import Any

import pytest

from ansible_testlib import FAMILIES, ROLES, load_yaml, role_vars, template_value

DEVICES = {
    "kvm": "/dev/virtio-ports/org.qemu.guest_agent.0",
    "qemu": "/dev/virtio-ports/org.qemu.guest_agent.0",
    "microsoft": "/dev/vmbus/hv_kvp",
}


def agent_tasks() -> dict[str, dict[str, Any]]:
    (block,) = [
        t
        for t in load_yaml(ROLES / "provider_vm" / "tasks" / "main.yml")
        if t["name"] == "Install the guest agent"
    ]
    return {t["name"]: t for t in block["block"]}


@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize(
    ("hypervisor", "device", "state"),
    [
        ("kvm", {"stat": {"exists": True}}, "started"),
        ("kvm", {"stat": {"exists": False}}, "left as it is"),
        ("qemu", {"stat": {"exists": False}}, "left as it is"),
        ("microsoft", {"stat": {"exists": True}}, "started"),
        ("microsoft", {"stat": {"exists": False}}, "left as it is"),
        # No device to look for: the task is skipped, so its result has no stat.
        ("vmware", {"skipped": True}, "started"),
    ],
)
def test_the_agent_starts_only_with_its_device(
    family: str, hypervisor: str, device: dict[str, Any], state: str
) -> None:
    variables = role_vars(
        "provider_vm",
        family,
        host_profile={"environment": {"hypervisor": hypervisor}},
        pinka_source_group="ubuntu",
        provider_vm_agent_device=device,
        omit="left as it is",
    )
    tasks = agent_tasks()
    look = tasks["Look for the device the guest agent talks through"]
    start = tasks["Enable the guest agent, and start it where it has its device"]
    service = start["ansible.builtin.systemd_service"]
    assert template_value(service["state"], variables) == state
    assert service["enabled"] is True
    assert template_value("{{ " + look["when"] + " }}", variables) is ("stat" in device)
    if "stat" in device:
        assert (
            template_value(look["ansible.builtin.stat"]["path"], variables) == DEVICES[hypervisor]
        )
