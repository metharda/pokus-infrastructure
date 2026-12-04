"""restore.yml runs without site.yml's preflight gate, and verifies the adapters.

A real ansible-playbook run of restore.yml on its own, in check mode against
localhost and limited to its always-tagged tasks, which change nothing: the
feature flags and the training settings must come from the host profile
bootstrap passes, as the gate's do, before any task reads them.

The restore itself does not run in check mode; its adapter task is checked
against the arbiter it runs, on a fake host: every registered adapter
verified with its hash, and a damaged one failing the restore.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pinka_gpu_arbiter as arb
import pytest
from test_gpu_arbiter import adapter, make, registered

from ansible_testlib import ANSIBLE, INFRA, ROLES, evaluate, fixture_profile, load_yaml

GPU = "ubuntu2404-baremetal-nvidia-driver-loaded"
SWITCHED_OFF = "ubuntu2404-gpu-switched-off"
FLAGS = ("pinka_host_profile", "pinka_features", "pinka_training", "pinka_training_caps")


def restore_facts(tmp_path: Path, profile: dict[str, Any]) -> dict[str, Any]:
    """Run restore.yml's always-tagged tasks; the facts its set_fact tasks set."""
    extra = tmp_path / "vars.json"
    extra.write_text(
        json.dumps({"host_profile": profile, "pinka_bootstrap": {"interactive": False}}),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "ANSIBLE_CONFIG": str(ANSIBLE / "ansible.cfg"),
        "ANSIBLE_HOME": str(tmp_path / "home"),
        "ANSIBLE_COLLECTIONS_PATH": str(INFRA / ".ansible-collections"),
        "ANSIBLE_STDOUT_CALLBACK": "ansible.posix.json",
        "ANSIBLE_LOCALHOST_WARNING": "False",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    binary = Path(sys.executable).with_name("ansible-playbook")
    done = subprocess.run(
        [
            str(binary),
            str(ANSIBLE / "restore.yml"),
            "--check",
            "--tags",
            "always",
            "-e",
            "machine=example-machine",
            "-e",
            f"@{extra}",
            "-e",
            f"ansible_python_interpreter={sys.executable}",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=ANSIBLE,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-4000:]
    facts: dict[str, Any] = {}
    for task in json.loads(done.stdout)["plays"][0]["tasks"]:
        facts.update(task["hosts"]["localhost"].get("ansible_facts", {}))
    return facts


@pytest.mark.parametrize(
    ("fixture", "serves", "runs"), [(GPU, True, "gpu"), (SWITCHED_OFF, False, "off")]
)
def test_restore_sets_the_flags_without_the_gate(
    tmp_path: Path, fixture: str, serves: bool, runs: str
) -> None:
    profile = fixture_profile(fixture)
    switches = profile["requirements"]["switches"]
    assert (switches["inference"]["serves"], switches["training"]["runs"]) == (serves, runs)
    facts = restore_facts(tmp_path, profile)
    assert set(FLAGS) <= set(facts)
    assert facts["pinka_features"]["gpu_inference"] is serves
    assert facts["pinka_features"]["gpu_training"] is (runs == "gpu")
    assert facts["pinka_training"] == runs
    assert facts["pinka_training_caps"]["memory_max"] == switches["training"]["memory_max"]
    # The model re-verification and the re-render of the restored deployment
    # run exactly where vLLM serves.
    block = next(
        t
        for t in load_yaml(ANSIBLE / "restore.yml")[0]["tasks"]
        if t["name"] == "Restore the snapshot"
    )
    scope = {**facts, "node_role": "full"}
    for name in ("Re-verify the model files", "Render the restored vLLM deployment"):
        task = next(t for t in block["block"] if t["name"] == name)
        conditions = [c for c in task["when"] if "pinka_features" in c]
        assert conditions, name
        assert all(evaluate(c, scope) is serves for c in conditions), name


def test_the_gate_and_restore_share_the_facts() -> None:
    # One definition of the flags: the gate passes its fresh profile, restore
    # the profile bootstrap passes, before any of its tasks reads them.
    gate = load_yaml(ANSIBLE / "roles" / "preflight_gate" / "tasks" / "main.yml")
    imported = [t for t in gate if t.get("ansible.builtin.import_tasks") == "facts.yml"]
    assert len(imported) == 1
    assert "preflight_gate_fresh" in imported[0]["vars"]["preflight_gate_profile"]
    tasks = load_yaml(ANSIBLE / "restore.yml")[0]["tasks"]
    position = next(
        i
        for i, t in enumerate(tasks)
        if (t.get("ansible.builtin.import_role") or {}).get("tasks_from") == "facts"
    )
    facts = tasks[position]
    assert facts["ansible.builtin.import_role"]["name"] == "preflight_gate"
    assert facts["vars"] == {"preflight_gate_profile": "{{ host_profile }}"}
    assert "always" in facts["tags"]
    text = [json.dumps(t) for t in tasks]
    first = min(i for i, t in enumerate(text) if any(f in t for f in FLAGS[1:]) and i != position)
    assert position < first


TASK = "Verify the restored adapters"


def restore_block() -> dict[str, Any]:
    """restore.yml's "Restore the snapshot" block."""
    return next(
        t
        for t in load_yaml(ANSIBLE / "restore.yml")[0]["tasks"]
        if t["name"] == "Restore the snapshot"
    )


def adapter_task() -> dict[str, Any]:
    return next(t for t in restore_block()["block"] if t["name"] == TASK)


def test_the_adapters_are_verified_before_the_lab_starts() -> None:
    block = restore_block()
    names = [t["name"] for t in block["block"]]
    position = names.index(TASK)
    # After the files and the model hashes, before the deployment that may
    # name an adapter is rendered and before anything starts.
    for earlier in ("Restore the files", "Re-verify the model files"):
        assert names.index(earlier) < position, earlier
    for later in (
        "Render the restored vLLM deployment",
        "Redeploy the platform the snapshot recorded",
        "Start the lab",
    ):
        assert position < names.index(later), later
    task = adapter_task()
    program = load_yaml(ROLES / "gpu_arbiter" / "vars" / "main.yml")["gpu_arbiter_program"]
    assert task["ansible.builtin.command"]["argv"] == [program, "verify-adapters"]
    assert task["changed_when"] is False
    # A failure of the arbiter fails the task and the restore: nothing
    # overrides it, neither on the task nor on its block.
    assert not {"failed_when", "ignore_errors"} & set(task)
    assert not {"rescue", "always", "ignore_errors"} & set(block)
    # Wherever the arbiter is installed (site.yml: full and inference nodes),
    # whatever the GPU and the switches leave on.
    for role, applies in (("full", True), ("inference", True), ("lab", False)):
        assert evaluate(task["when"], {"node_role": role}) is applies, role
    site = next(
        t for t in load_yaml(ANSIBLE / "site.yml")[0]["tasks"] if t.get("name") == "GPU arbiter"
    )
    assert site["when"] == task["when"]


def run_task(arbiter: arb.Arbiter, capsys: pytest.CaptureFixture[str]) -> tuple[int, Any]:
    """The task's command against the arbiter: its exit status and its answer."""
    argv = adapter_task()["ansible.builtin.command"]["argv"]
    rc = arb.main(argv[1:], lambda: arbiter)
    return rc, json.loads(capsys.readouterr().out)


def test_the_restore_verifies_every_adapter_with_its_hash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arbiter, _ = make(tmp_path)
    references = [
        adapter(arbiter.paths, "refplat-tune", {"adapter_model.safetensors": b"lora"}),
        adapter(arbiter.paths, "other", {"a.safetensors": b"x"}),
    ]
    try:
        for reference in references:
            registered(arbiter, reference)
        assert run_task(arbiter, capsys) == (0, {"ok": True, "adapters": sorted(references)})
    finally:
        for path in [arbiter.paths.models, *arbiter.paths.models.rglob("*")]:
            if path.is_dir():
                path.chmod(0o755)


def test_a_damaged_adapter_fails_the_restore(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arbiter, _ = make(tmp_path)
    reference = adapter(arbiter.paths, "refplat-tune", {"adapter_model.safetensors": b"lora"})
    directory = registered(arbiter, reference)
    try:
        weights = directory / "adapter_model.safetensors"
        weights.chmod(0o644)
        weights.write_bytes(b"LORA")
        weights.chmod(0o444)
        # The command module fails the task on a non-zero status, and the
        # failure shows the answer, which names the adapter.
        rc, answer = run_task(arbiter, capsys)
        assert rc == 1
        assert answer["ok"] is False
        assert f"adapter {reference}: its files do not match its hash" in answer["error"]
    finally:
        for path in [arbiter.paths.models, *arbiter.paths.models.rglob("*")]:
            if path.is_dir():
                path.chmod(0o755)
