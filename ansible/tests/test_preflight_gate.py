"""The preflight gate's facts after the plan's switches."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from ansible_testlib import GROUP_VARS, ROLES, ansible_vars, load_yaml, template_value

EXPOSE = "Expose the host profile, the feature flags and the training settings"
DETECTED = {"gpu_inference": True, "gpu_training": True, "vm_targets": True}


def facts(switches: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """The gate's facts for a fresh profile with these switches."""
    tasks = load_yaml(ROLES / "preflight_gate" / "tasks" / "main.yml")
    imported = next(t for t in tasks if t.get("ansible.builtin.import_tasks") == "facts.yml")
    expose = next(
        t
        for t in load_yaml(ROLES / "preflight_gate" / "tasks" / "facts.yml")
        if t.get("name") == EXPOSE
    )
    profile = {"features": DETECTED, "requirements": {"switches": switches}}
    content = base64.b64encode(json.dumps(profile).encode()).decode()
    scope = ansible_vars(GROUP_VARS, preflight_gate_fresh={"content": content}, **extra)
    scope["preflight_gate_profile"] = template_value(
        imported["vars"]["preflight_gate_profile"], scope
    )
    scope["preflight_gate_switches"] = template_value(
        expose["vars"]["preflight_gate_switches"], scope
    )
    found: dict[str, Any] = template_value(expose["ansible.builtin.set_fact"], scope)
    return found


def switches(serves: bool, runs: str, memory_max: str = "18G") -> dict[str, Any]:
    return {"inference": {"serves": serves}, "training": {"runs": runs, "memory_max": memory_max}}


def test_the_features_follow_the_switches() -> None:
    found = facts(switches(True, "gpu"))
    assert found["pinka_features"] == DETECTED
    assert found["pinka_training"] == "gpu"
    off = facts(switches(False, "cpu"))
    assert off["pinka_features"] == {**DETECTED, "gpu_inference": False, "gpu_training": False}
    assert off["pinka_training"] == "cpu"


def test_memory_max_auto_takes_the_computed_cap() -> None:
    caps = facts(switches(True, "gpu"))["pinka_training_caps"]
    assert caps == {**ansible_vars(GROUP_VARS)["training_caps"], "memory_max": "18G"}
    # A training_caps without memory_max (host_vars replace the whole value) is auto.
    caps = facts(switches(True, "gpu"), training_caps={"cpus": 4})["pinka_training_caps"]
    assert caps == {"cpus": 4, "memory_max": "18G"}
    # An explicit cap wins.
    explicit = {"memory_max": "12G", "cpus": 4}
    assert facts(switches(True, "gpu"), training_caps=explicit)["pinka_training_caps"] == explicit


def test_a_stop_says_what_the_fresh_preflight_found(tmp_path: Path) -> None:
    """Two profiles that differ by one conflict: the message names it, with what to do."""
    tasks = load_yaml(ROLES / "preflight_gate" / "tasks" / "main.yml")
    block = next(t for t in tasks if t["name"] == "Re-run preflight")["block"]
    steps = {t["name"]: t for t in block}
    action = "apt (1234) is running. Wait until it has finished"
    for name, outcome, needs in (
        ("old", "supported", []),
        ("new", "needs_action", [{"id": "package_manager_busy", "action": action}]),
    ):
        profile = {"outcome": outcome, "provider": "vm", "needs_action": needs}
        (tmp_path / f"{name}.json").write_text(json.dumps(profile))
    scope = {
        "pinka_python": sys.executable,
        "pinka_dir": str(ROLES.parents[1]),
        "preflight_gate_profile_path": str(tmp_path / "old.json"),
        "preflight_gate_tmp": {"path": str(tmp_path / "new.json")},
        "preflight_gate_fresh": {
            "content": base64.b64encode((tmp_path / "new.json").read_bytes()).decode()
        },
        "pinka_host_profile": {"outcome": "needs_action", "tier": "supported"},
    }

    def lines(step: str) -> list[str]:
        task = steps[step]
        argv = template_value(task["ansible.builtin.command"]["argv"], scope)
        env = template_value(task["environment"], scope)
        done = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)
        assert done.returncode in (0, 1), done.stderr
        return done.stdout.splitlines()

    scope["preflight_gate_diff"] = {
        "stdout_lines": lines("Compare outcome, provider and features with the validated profile")
    }
    scope["preflight_gate_reasons"] = {"stdout_lines": lines("List what the fresh profile found")}
    stop = next(t for t in tasks if t["name"] == "Stop because the host changed")["vars"]
    message = template_value(stop["bootstrap_signal_message"], scope)
    assert "(outcome: supported -> needs_action)" in message
    assert f"Preflight now finds: package_manager_busy: {action}." in message
    # No option accepts a needed action, so the message names none.
    assert message.rstrip().endswith("Do what it asks for, then re-run bootstrap.")
    content = base64.b64encode(json.dumps({"outcome": "supported"}).encode()).decode()
    nothing = {
        **scope,
        "preflight_gate_reasons": {"stdout_lines": []},
        "preflight_gate_fresh": {"content": content},
    }
    message = template_value(stop["bootstrap_signal_message"], nothing)
    assert "Preflight now finds: nothing to report." in message
    assert "--refresh-profile" in message and "--force-unsupported" not in message
    content = base64.b64encode(json.dumps({"outcome": "unsupported"}).encode()).decode()
    unsupported = {**scope, "preflight_gate_fresh": {"content": content}}
    message = template_value(stop["bootstrap_signal_message"], unsupported)
    assert message.rstrip().endswith("with --refresh-profile and --force-unsupported.")
    consent = next(t for t in tasks if t["name"].startswith("Check the preflight outcome against"))
    text = template_value(consent["ansible.builtin.assert"]["fail_msg"], scope)
    assert f"package_manager_busy: {action}" in text
