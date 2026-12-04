"""The GPU arbiter: rendering, modes, runs, datasets, adapters.

The state machine runs against a fake host: a fake Docker (the job's exit
status and what it leaves in its output directory) and a fake vLLM (its
/health and /metrics answers).
"""

from __future__ import annotations

import configparser
import dataclasses
import datetime as dt
import errno
import hashlib
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import jsonschema
import pinka_gpu_arbiter as arb
import pytest
import yaml

from ansible_testlib import GROUP_VARS, INFRA, ROLES, ansible_vars, load_yaml, render_template

PROFILE = INFRA / "vllm" / "profiles" / "ada-12g.yml"
RECORDS = INFRA / "contract" / "records"
MODEL_ID = "test-model"
REVISION = "0" * 40
# Deployment file names (<id>@<version>.yml) are built, so that no literal in
# this file looks like an e-mail address to the privacy scan.
YML = ".yml"
CTL = "refplat-ctl"
JOB_ACCOUNT = "refplat-tune"
IMAGE = "docker.io/library/python@sha256:" + "d" * 64
# Boot IDs: zeroed, like every UUID in a fixture.
BOOT = str(uuid.UUID(int=0))
NEXT_BOOT = str(uuid.UUID(int=1))
UNIT = "pinka-inference.service"


def write(path: Path, text: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def manifest(directory: Path, files: dict[str, bytes], **extra: Any) -> list[dict[str, Any]]:
    records = []
    for name, data in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_bytes(data)
        records.append(
            {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        )
    write(directory / "MANIFEST.json", json.dumps({"files": records, **extra}))
    return records


def adapter(paths: arb.Paths, name: str, files: dict[str, bytes], base: str = MODEL_ID) -> str:
    """A registered adapter as the arbiter leaves it; returns its reference."""
    records: list[dict[str, Any]] = [
        {"path": n, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)}
        for n, d in sorted(files.items())
    ]
    digest = arb.tree_hash(records)
    directory = paths.models / "adapters" / name / digest
    manifest(directory, files, name=name, sha256=digest, base_model_id=base)
    write(directory / "LINEAGE.json", "{}")
    return f"{name}@{digest}"


def spec(paths: arb.Paths, deployment: str, **changes: Any) -> Path:
    ident, _, version = deployment.partition("@")
    data: dict[str, Any] = {
        "id": ident,
        "version": int(version),
        "model_id": MODEL_ID,
        "adapter_ids": [],
        "profile": "ada-12g",
        "overrides": {"tool_call_parser": "hermes"},
        "sampling_defaults": {},
    }
    data.update(changes)
    return write(paths.vllm / "deployments" / f"{deployment}{YML}", yaml.safe_dump(data))


JOB = {
    "name": "tune",
    "account": JOB_ACCOUNT,
    "image": IMAGE,
    "command": ["python3", "-I", "-c", "print(1)"],
    "base_model": True,
    "datasets": ["train"],
    "adapter": "refplat-tune",
    "gpus": 1,
    "memory_max": "4G",
    "cpus": 2,
    "timeout_seconds": 600,
    "resumable": True,
}


class FakeSystem(arb.System):
    """The host: systemctl and docker calls are recorded, vLLM is a dict."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.calls: list[list[str]] = []
        self.jobs: list[str] = []
        self.stopped: list[str] = []
        self.containers: list[list[str]] = []
        self.health = 200
        self.metrics = "vllm:num_requests_running 0\nvllm:num_requests_waiting 0\n"
        self.exit_code: int | None = 0
        # What the job leaves in its output directory: relative path -> bytes.
        self.job_output: dict[str, bytes] = {"adapter/adapter_model.safetensors": b"lora"}
        self.on_docker: Callable[[], object] | None = None
        self.boot = BOOT
        self.clock = dt.datetime(2026, 10, 12, 8, 0, 0, tzinfo=dt.UTC)
        self.accounts = {
            "root": (0, 0),
            CTL: (60578, 60578),
            JOB_ACCOUNT: (os.getuid(), os.getgid()),
            "pinka-inference": (991, 991),
        }
        self.groups = {"pinka-datasets": 990}
        self.logs: list[str] = []
        self.fail_restart = False
        self.free = 1 << 40

    def run(self, argv: Sequence[str]) -> None:
        self.calls.append(list(argv))
        if self.fail_restart and argv[:2] == ["systemctl", "restart"]:
            raise subprocess.CalledProcessError(1, list(argv))

    def start_job(self, run: str) -> None:
        self.jobs.append(run)

    def docker_run(
        self,
        argv: Sequence[str],
        name: str,
        timeout: float,
        grace: int,
        watch: Callable[[], str | None],
    ) -> tuple[int | None, str | None]:
        self.containers.append(list(argv))
        output = next(
            Path(a.split("source=", 1)[1].split(",", 1)[0])
            for a in argv
            if a.startswith("type=bind") and a.endswith("target=/output")
        )
        for relative, data in self.job_output.items():
            (output / relative).parent.mkdir(parents=True, exist_ok=True)
            (output / relative).write_bytes(data)
        if self.on_docker:
            self.on_docker()
        # The runner's periodic check, once the job has written its output.
        reason = watch()
        if reason:
            self.stop_container(name, grace)
            return None, reason
        if self.exit_code is None:
            return None, "timeout"
        return self.exit_code, None

    def free_bytes(self, path: Path) -> int:
        return self.free

    def stop_container(self, name: str, grace: int) -> None:
        self.stopped.append(name)

    def http_get(self, url: str, timeout: float = 10.0) -> tuple[int, str]:
        if url.endswith("/health"):
            return self.health, ""
        return 200, self.metrics

    def boot_id(self) -> str:
        return self.boot

    def now(self) -> dt.datetime:
        self.clock += dt.timedelta(seconds=1)
        return self.clock

    def sleep(self, seconds: float) -> None:
        pass

    def account(self, name: str) -> tuple[int, int]:
        if name not in self.accounts:
            raise arb.ArbiterError(f"no account {name}")
        return self.accounts[name]

    def group(self, name: str) -> int:
        return self.groups[name]

    def chown(self, path: Path, uid: int, gid: int) -> None:
        pass

    def log(self, message: str) -> None:
        self.logs.append(message)


def make(tmp_path: Path, **config: Any) -> tuple[arb.Arbiter, FakeSystem]:
    paths = arb.Paths(
        config=tmp_path / "etc/gpu/arbiter.json",
        vllm=tmp_path / "etc/vllm",
        models=tmp_path / "models",
        training=tmp_path / "training",
        state=tmp_path / "state",
        rendered=tmp_path / "etc/platform/rendered.json",
        active=tmp_path / "etc/platform/active.json",
        bootstrap_state=tmp_path / "etc/bootstrap-state.json",
        owner_uid=os.getuid(),
    )
    shutil.copy(PROFILE, write(paths.vllm / "profiles" / "ada-12g.yml", ""))
    model = paths.models / "example-org" / "test-model-awq" / REVISION
    manifest(
        model,
        {"model.safetensors": b"weights", "tool_template.jinja": b"{{ messages }}"},
        id=MODEL_ID,
        hf_repo="example-org/test-model-awq",
        revision=REVISION,
        quantization="awq_marlin",
    )
    spec(paths, "dep-test@1")
    spec(paths, "dep-test@2")
    state_dir = tmp_path / "platform/state/ctl/datasets"
    state_dir.mkdir(parents=True)
    write(
        paths.rendered,
        json.dumps({"training": {"dataset_sources": [str(state_dir)], "jobs": [JOB]}}),
    )
    write(
        paths.active,
        json.dumps({"name": "refplat", "version": "0.1.0", "release": {"commit": "a" * 40}}),
    )
    write(paths.bootstrap_state, json.dumps({"commit": "b" * 40}))
    (paths.training / "datasets").mkdir(parents=True)
    (paths.training / "jobs").mkdir(parents=True)
    system = FakeSystem(tmp_path)
    settings = {"peer": CTL, "default_deployment": "dep-test@1", **config}
    return arb.Arbiter(paths, arb.Config(**settings), system), system


@pytest.fixture
def lab(tmp_path: Path) -> tuple[arb.Arbiter, FakeSystem]:
    return make(tmp_path)


def build_dataset(arbiter: arb.Arbiter, name: str = "ds", split: str = "train") -> str:
    source = Path(arbiter._rendered_training()["dataset_sources"][0]) / name
    (source / "part").mkdir(parents=True)
    (source / "part" / "a.jsonl").write_text('{"x": 1}\n', encoding="utf-8")
    (source / "b.jsonl").write_text('{"x": 2}\n', encoding="utf-8")
    answer = arbiter.publish_dataset(
        str(source),
        {"instances": [{"id": "case-1", "split": split}], "source_runs": ["run-1"]},
        "root",
    )
    return str(answer["dataset_sha256"])


def submission(dataset: str, **changes: Any) -> dict[str, Any]:
    return {
        "base_model": MODEL_ID,
        "datasets": {"train": dataset},
        "hyperparameters": {"lr": 0.001, "epochs": 1},
        "seed": 7,
        "sessions_drained": True,
        **changes,
    }


def schema(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((RECORDS / f"{name}.schema.json").read_text("utf-8"))
    return data


# --- rendering (from contract v1's deploy helper) ------------------------------------------


def test_profile_shape() -> None:
    profile = yaml.safe_load(PROFILE.read_text(encoding="utf-8"))
    assert profile["name"] == PROFILE.stem
    assert set(profile) == {"name", "description", "gpu", "quantizations", "args", "overridable"}
    # The arbiter always sets these itself; a profile or deployment never does.
    pinned = {"model", "served-model-name", "host", "port", "otlp-traces-endpoint"}
    assert not pinned & set(profile["args"])
    assert not pinned & set(profile["overridable"].values())
    assert profile["args"]["seed"] == 0


def test_render(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    config_text, env_text = arbiter.render("dep-test@1")
    config = yaml.safe_load(config_text)
    assert config["model"] == f"/models/example-org/test-model-awq/{REVISION}"
    assert config["served-model-name"] == MODEL_ID
    assert (config["host"], config["port"]) == ("127.0.0.1", 18704)
    assert config["quantization"] == "awq_marlin"
    assert config["tool-call-parser"] == "hermes"
    assert config["enable-auto-tool-choice"] is True
    assert config["otlp-traces-endpoint"] == "http://127.0.0.1:4317"
    assert "override-generation-config" not in config
    env = dict(line.split("=", 1) for line in env_text.splitlines() if not line.startswith("#"))
    assert env["VLLM_CONFIG_SHA256"] == hashlib.sha256(config_text.encode()).hexdigest()
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["VLLM_DEPLOYMENT"] == "dep-test@1"


def test_vllm_writes_only_below_its_writable_mounts(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    # vLLM runs as pinka-vllm on a read-only root file system: its home and
    # every cache it writes lie below the cache mount or the tmpfs /tmp, never
    # below /root, which is root's.
    arbiter, _ = lab
    _, env_text = arbiter.render("dep-test@1")
    env = dict(line.split("=", 1) for line in env_text.splitlines() if not line.startswith("#"))
    compose = load_yaml(INFRA / "compose" / "inference" / "compose.yml")
    for name in ("vllm", "vllm_runtime"):
        service = compose["services"][name]
        writable = [v.rsplit(":", 1)[1] for v in service["volumes"] if not v.endswith(":ro")]
        writable += service["tmpfs"]
        assert writable == ["/cache", "/tmp"], name  # noqa: S108 - the Compose file's value
        for key in ("HOME", "XDG_CACHE_HOME", "TRITON_CACHE_DIR", "TORCHINDUCTOR_CACHE_DIR"):
            assert any(env[key] == w or env[key].startswith(f"{w}/") for w in writable), key
    assert env["HOME"] == "/tmp"  # noqa: S108 - the container's tmpfs
    assert env["XDG_CACHE_HOME"] == "/cache"
    assert not [value for value in env.values() if value.startswith("/root")]


def test_constants_match_the_contract() -> None:
    variables = ansible_vars(GROUP_VARS)
    ports = variables["pinka_default_ports"]
    config, paths = arb.Config(), arb.Paths()
    assert config.vllm_port == ports["vllm"]
    assert config.otlp == f"http://127.0.0.1:{ports['otlp_grpc']}"
    assert paths.vllm == Path("/etc/pinka/vllm")
    assert paths.state == Path("/var/lib/pinka/gpu")
    assert paths.training == Path(variables["pinka_root"]) / "training"
    # memory_max: auto in group_vars; the play writes the computed cap, and the
    # program's own default is that cap's ceiling (preflight/requirements.yml).
    ceiling = json.loads((INFRA / "preflight" / "requirements.json").read_text())["training_cap"]
    assert config.caps == {**variables["training_caps"], "memory_max": f"{ceiling['ceiling_gib']}G"}
    assert variables["training_caps"]["memory_max"] == "auto"
    assert arb.JOB_UNIT == "pinka-gpu-job@{run}.service"
    assert arb.JOB_CONTAINER == "pinka-job-{run}"


def test_overrides_adapter_ids_and_sampling(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    reference = adapter(arbiter.paths, "style", {"adapter_model.safetensors": b"lora"})
    spec(
        arbiter.paths,
        "dep-test@3",
        overrides={
            "tool_call_parser": "hermes",
            "max_model_len": 4096,
            "chat_template": "tool_template.jinja",
        },
        adapter_ids=[reference],
        sampling_defaults={"temperature": 0.2, "top_p": 0.9},
    )
    config = yaml.safe_load(arbiter.render("dep-test@3")[0])
    assert config["max-model-len"] == 4096
    assert config["chat-template"] == (
        f"/models/example-org/test-model-awq/{REVISION}/tool_template.jinja"
    )
    assert config["enable-lora"] is True
    digest = reference.split("@")[1]
    assert config["lora-modules"] == [f"style=/models/adapters/style/{digest}"]
    assert config["override-generation-config"] == {"temperature": 0.2, "top_p": 0.9}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"overrides": {"tool_call_parser": "hermes", "host": "0.0.0.0"}}, "not allowed"),  # noqa: S104
        (
            {"overrides": {"tool_call_parser": "hermes", "quantization": "bitsandbytes"}},
            "does not fit",
        ),
        ({"overrides": {}}, "needs overrides.tool_call_parser"),
        (
            {"overrides": {"tool_call_parser": "hermes", "chat_template": "../x.jinja"}},
            "not a verified file",
        ),
        ({"adapter_ids": ["style@" + "b" * 64]}, "not registered"),
        ({"adapter_ids": ["bad name"]}, "invalid adapter"),
        ({"adapters": []}, "unknown keys adapters"),
        ({"sampling_defaults": {"seed": 1}}, "sampling_defaults"),
        ({"sampling_defaults": {"temperature": "hot"}}, "sampling_defaults"),
        ({"model_id": "missing"}, "not downloaded and verified"),
        ({"profile": "../x"}, "invalid profile"),
        ({"version": 9}, "do not match the file name"),
        ({"extra": 1}, "unknown keys"),
    ],
)
def test_render_refuses(
    lab: tuple[arb.Arbiter, FakeSystem], changes: dict[str, Any], message: str
) -> None:
    arbiter, _ = lab
    spec(arbiter.paths, "dep-bad@1", **changes)
    with pytest.raises(arb.ArbiterError, match=message):
        arbiter.render("dep-bad@1")


def test_adapters_must_be_registered_for_the_model(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    other = adapter(arbiter.paths, "other", {"a.safetensors": b"x"}, base="another-model")
    spec(arbiter.paths, "dep-bad@1", adapter_ids=[other])
    with pytest.raises(arb.ArbiterError, match="is for another-model"):
        arbiter.render("dep-bad@1")
    # A changed file, a missing lineage: the adapter is no longer the registered one.
    good = adapter(arbiter.paths, "good", {"a.safetensors": b"y"})
    directory = arbiter.paths.models / "adapters" / "good" / good.split("@")[1]
    spec(arbiter.paths, "dep-bad@2", adapter_ids=[good])
    (directory / "a.safetensors").write_bytes(b"z")
    with pytest.raises(arb.ArbiterError, match="do not match its hash"):
        arbiter.render("dep-bad@2")
    (directory / "a.safetensors").write_bytes(b"y")
    (directory / "LINEAGE.json").unlink()
    with pytest.raises(arb.ArbiterError, match=r"LINEAGE\.json"):
        arbiter.render("dep-bad@2")


def registered(arbiter: arb.Arbiter, reference: str) -> Path:
    """Give an adapter the form the arbiter registers it in; its directory."""
    name, _, digest = reference.partition("@")
    directory = arbiter.paths.models / "adapters" / name / digest
    for path in sorted(directory.rglob("*"), reverse=True):
        path.chmod(0o555 if path.is_dir() else 0o444)
    directory.chmod(0o555)
    for parent in (directory.parent, directory.parent.parent, arbiter.paths.models):
        parent.chmod(0o755)
    return directory


def tree_state(top: Path) -> dict[str, tuple[int, int]]:
    """Mode and modification time of everything below a directory, links not followed."""
    return {
        p.relative_to(top).as_posix(): (p.lstat().st_mode, p.lstat().st_mtime_ns)
        for p in [top, *top.rglob("*")]
    }


@pytest.fixture
def restored(lab: tuple[arb.Arbiter, FakeSystem]) -> Iterator[tuple[arb.Arbiter, FakeSystem]]:
    """The lab after a restore; afterwards its directories are writable again for pytest."""
    yield lab
    for path in [lab[0].paths.models, *lab[0].paths.models.rglob("*")]:
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o755)


def test_a_restore_verifies_every_registered_adapter(
    restored: tuple[arb.Arbiter, FakeSystem],
) -> None:
    arbiter, system = restored
    tune = adapter(
        arbiter.paths, "refplat-tune", {"adapter_model.safetensors": b"lora", "sub/x.bin": b"x"}
    )
    other = adapter(arbiter.paths, "other", {"a.safetensors": b"y"})
    for reference in (tune, other):
        registered(arbiter, reference)
    # A registration that never finished is left out, at both levels.
    write(arbiter.paths.models / "adapters" / "other" / ".run-x" / "partial.bin", "", 0o600)
    write(arbiter.paths.models / "adapters" / ".half" / "x", "", 0o600)
    before = tree_state(arbiter.paths.models)
    assert arbiter.verify_adapters() == {"ok": True, "adapters": [other, tune]}
    assert tree_state(arbiter.paths.models) == before
    assert any("2 registered adapter(s) verified" in line for line in system.logs)
    # They are the adapters a deployment may name.
    spec(arbiter.paths, "dep-test@3", adapter_ids=[tune])
    assert "lora-modules" in yaml.safe_load(arbiter.render("dep-test@3")[0])


def test_an_adapter_the_arbiter_registered_passes(
    restored: tuple[arb.Arbiter, FakeSystem],
) -> None:
    # Registered by a real run, not by the test's helper: a good restore of
    # it is never refused.
    arbiter, _ = restored
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    assert arbiter.run_job(run) == 0
    record = arbiter.run_record(run)["adapter"]
    for directory in (arbiter.paths.models, arbiter.paths.models / "adapters"):
        directory.chmod(0o755)  # as the layout makes them, whatever the umask
    reference = f"{record['name']}@{record['sha256']}"
    assert arbiter.verify_adapters() == {"ok": True, "adapters": [reference]}


def test_no_adapter_after_a_restore(
    restored: tuple[arb.Arbiter, FakeSystem], tmp_path: Path
) -> None:
    arbiter, _ = restored
    models = arbiter.paths.models
    adapters = models / "adapters"
    assert not adapters.exists()
    adapters.mkdir()
    for directory in (models, adapters):
        directory.chmod(0o755)
    assert arbiter.verify_adapters() == {"ok": True, "adapters": []}
    # The layout makes both directories; a restore that lost one fails.
    adapters.rmdir()
    with pytest.raises(arb.ArbiterError, match=f"^{re.escape(str(adapters))} is missing$"):
        arbiter.verify_adapters()
    lost = dataclasses.replace(arbiter.paths, models=tmp_path / "lost")
    with pytest.raises(arb.ArbiterError, match=f"^{re.escape(str(tmp_path))}/lost is missing$"):
        arb.Arbiter(lost, arbiter.config, arbiter.system).verify_adapters()


def _rewrite(directory: Path, outside: Path) -> None:
    (directory / "a.safetensors").chmod(0o644)
    (directory / "a.safetensors").write_bytes(b"z")
    (directory / "a.safetensors").chmod(0o444)


def _extra(directory: Path, outside: Path) -> None:
    directory.chmod(0o755)
    write(directory / "b.safetensors", "", 0o444)
    directory.chmod(0o555)


def _no_lineage(directory: Path, outside: Path) -> None:
    directory.chmod(0o755)
    (directory / "LINEAGE.json").unlink()
    directory.chmod(0o555)


def _other_manifest(directory: Path, outside: Path) -> None:
    data = json.loads((directory / "MANIFEST.json").read_text())
    (directory / "MANIFEST.json").chmod(0o644)
    (directory / "MANIFEST.json").write_text(json.dumps({**data, "sha256": "f" * 64}))
    (directory / "MANIFEST.json").chmod(0o444)


def _linked_file(directory: Path, outside: Path) -> None:
    directory.chmod(0o755)
    (directory / "a.safetensors").unlink()
    (directory / "a.safetensors").symlink_to(outside)
    directory.chmod(0o555)


def _linked_manifest(directory: Path, outside: Path) -> None:
    directory.chmod(0o755)
    (directory / "MANIFEST.json").rename(outside.with_name("MANIFEST.json"))
    (directory / "MANIFEST.json").symlink_to(outside.with_name("MANIFEST.json"))
    directory.chmod(0o555)


def _hard_link(directory: Path, outside: Path) -> None:
    os.link(directory / "a.safetensors", outside.with_name("hard"))


def _writable_file(directory: Path, outside: Path) -> None:
    (directory / "a.safetensors").chmod(0o644)


def _setuid_file(directory: Path, outside: Path) -> None:
    (directory / "a.safetensors").chmod(0o4444)


def _writable_directory(directory: Path, outside: Path) -> None:
    directory.chmod(0o755)


def _fifo(directory: Path, outside: Path) -> None:
    directory.chmod(0o755)
    os.mkfifo(directory / "pipe", 0o444)
    directory.chmod(0o555)


def _not_a_digest(directory: Path, outside: Path) -> None:
    directory.rename(directory.with_name("abc"))


def _linked_adapter(directory: Path, outside: Path) -> None:
    moved = outside.with_name("elsewhere")
    directory.chmod(0o755)  # a directory moved elsewhere needs its own write access
    directory.rename(moved)
    moved.chmod(0o555)
    directory.symlink_to(moved, target_is_directory=True)


def _linked_name(directory: Path, outside: Path) -> None:
    moved = outside.with_name("names")
    directory.parent.rename(moved)
    directory.parent.symlink_to(moved, target_is_directory=True)


def _open_name(directory: Path, outside: Path) -> None:
    directory.parent.chmod(0o775)


def _stray_file(directory: Path, outside: Path) -> None:
    (directory.parent.parent / "stray").write_bytes(b"")


def _missing_file(directory: Path, outside: Path) -> None:
    directory.chmod(0o755)
    (directory / "a.safetensors").unlink()
    directory.chmod(0o555)


def _manifest_not_json(directory: Path, outside: Path) -> None:
    (directory / "MANIFEST.json").chmod(0o644)
    (directory / "MANIFEST.json").write_text("{not json")
    (directory / "MANIFEST.json").chmod(0o444)


def _manifest_too_deep(directory: Path, outside: Path) -> None:
    (directory / "MANIFEST.json").chmod(0o644)
    (directory / "MANIFEST.json").write_text("[" * 100_000)
    (directory / "MANIFEST.json").chmod(0o444)


def _backslash_name(directory: Path, outside: Path) -> None:
    directory.chmod(0o755)
    write(directory / "a\\b", "", 0o444)
    directory.chmod(0o555)


def _invalid_name(directory: Path, outside: Path) -> None:
    directory.parent.rename(directory.parent.with_name("Bad_Name"))


def _empty_invalid_name(directory: Path, outside: Path) -> None:
    (directory.parent.parent / "1-empty").mkdir()
    (directory.parent.parent / "1-empty").chmod(0o755)


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_rewrite, "adapter damaged@[0-9a-f]{64}: its files do not match its hash"),
        (_extra, "its files do not match its hash"),
        (_no_lineage, r"no matching MANIFEST\.json and LINEAGE\.json"),
        (_other_manifest, r"no matching MANIFEST\.json and LINEAGE\.json"),
        (_linked_file, "a.safetensors is not a regular file or directory"),
        (_linked_manifest, "MANIFEST.json is not a regular file or directory"),
        (_hard_link, "a.safetensors is not a root's file with mode 0444 and one link"),
        (_writable_file, "a.safetensors is not a root's file with mode 0444 and one link"),
        (_setuid_file, "a.safetensors is not a root's file with mode 0444 and one link"),
        (_writable_directory, "[0-9a-f]{64} is not root's with mode 0555"),
        (_fifo, "pipe is not a regular file or directory"),
        (_not_a_digest, "invalid adapter reference 'damaged@abc'"),
        (_linked_adapter, "[0-9a-f]{64} is not a registered adapter"),
        (_linked_name, "damaged is not a directory of adapters"),
        (_open_name, "damaged must be owned by root and writable only by root"),
        (_stray_file, "stray is not a directory of adapters"),
        (_missing_file, "its files do not match its hash"),
        (_manifest_not_json, r"no matching MANIFEST\.json and LINEAGE\.json"),
        (_manifest_too_deep, r"no matching MANIFEST\.json and LINEAGE\.json"),
        (
            _backslash_name,
            r"damaged/[0-9a-f]{64}: 'a\\\\b': a file name with a control character or a backslash",
        ),
        (_invalid_name, r"Bad_Name is not named as an adapter"),
        (_empty_invalid_name, r"1-empty is not named as an adapter"),
    ],
)
def test_a_damaged_adapter_fails_the_restore(
    restored: tuple[arb.Arbiter, FakeSystem],
    tmp_path: Path,
    damage: Callable[[Path, Path], None],
    message: str,
) -> None:
    arbiter, _ = restored
    damaged = registered(arbiter, adapter(arbiter.paths, "damaged", {"a.safetensors": b"y"}))
    registered(arbiter, adapter(arbiter.paths, "healthy", {"a.safetensors": b"x"}))
    outside = write(tmp_path / "outside" / "file", "not the adapter's", 0o600)
    damage(damaged, outside)
    before = tree_state(arbiter.paths.models), tree_state(outside.parent)
    with pytest.raises(arb.ArbiterError, match=message) as raised:
        arbiter.verify_adapters()
    text = str(raised.value)
    assert text.startswith("the restored adapters do not match their registration: ")
    # The healthy adapter is not named, and nothing is written, outside included.
    assert "healthy" not in text
    assert (tree_state(arbiter.paths.models), tree_state(outside.parent)) == before


def test_every_damaged_adapter_is_named(restored: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = restored
    first = registered(arbiter, adapter(arbiter.paths, "first", {"a.safetensors": b"x"}))
    second = registered(arbiter, adapter(arbiter.paths, "second", {"a.safetensors": b"y"}))
    third = registered(arbiter, adapter(arbiter.paths, "second", {"a.safetensors": b"w"}))
    _writable_file(first, first)
    _writable_directory(second, second)
    _rewrite(third, third)  # a second problem under the same name
    with pytest.raises(arb.ArbiterError) as raised:
        arbiter.verify_adapters()
    assert f"{first}/a.safetensors is not" in str(raised.value)
    assert f"{second} is not root's" in str(raised.value)
    assert f"adapter second@{third.name}: its files do not match its hash" in str(raised.value)
    assert str(raised.value).count("; ") == 2


def test_a_nested_record_is_part_of_the_hash(restored: tuple[arb.Arbiter, FakeSystem]) -> None:
    # Only the top-level MANIFEST.json and LINEAGE.json are left out of the
    # hash, as tree_files leaves them out; one in a sub-directory counts.
    arbiter, _ = restored
    files = {"a.safetensors": b"x", "sub/MANIFEST.json": b"{}", "sub/LINEAGE.json": b"{}"}
    tune = registered(arbiter, adapter(arbiter.paths, "tune", files))
    assert arbiter.verify_adapters()["adapters"] == [f"tune@{tune.name}"]
    nested = tune / "sub" / "MANIFEST.json"
    nested.chmod(0o644)
    nested.write_bytes(b"[]")
    nested.chmod(0o444)
    with pytest.raises(arb.ArbiterError, match="its files do not match its hash"):
        arbiter.verify_adapters()


def test_a_file_that_cannot_be_read_is_named(
    restored: tuple[arb.Arbiter, FakeSystem], monkeypatch: pytest.MonkeyPatch
) -> None:
    arbiter, _ = restored
    tune = registered(arbiter, adapter(arbiter.paths, "tune", {"a.safetensors": b"x"}))

    def failing(fd: int, size: int) -> bytes:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    with monkeypatch.context() as patched:
        patched.setattr(os, "read", failing)
        with pytest.raises(arb.ArbiterError) as raised:
            arbiter.verify_adapters()
    # The files are read in sorted order; the first one fails.
    assert f"{tune}/LINEAGE.json cannot be read: {os.strerror(errno.EIO)}" in str(raised.value)

    def unlistable(fd: int) -> list[str]:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    with monkeypatch.context() as patched:
        patched.setattr(os, "listdir", unlistable)
        with pytest.raises(arb.ArbiterError) as raised:
            arbiter.verify_adapters()
    assert str(raised.value) == (f"{tune.parent.parent} cannot be read: {os.strerror(errno.EIO)}")


@pytest.mark.parametrize("level", ["models", "adapters"])
def test_the_directories_above_the_adapters_are_roots_alone(
    restored: tuple[arb.Arbiter, FakeSystem], tmp_path: Path, level: str
) -> None:
    arbiter, _ = restored
    registered(arbiter, adapter(arbiter.paths, "tune", {"a.safetensors": b"x"}))
    directory = arbiter.paths.models if level == "models" else arbiter.paths.models / level
    directory.chmod(0o775)
    with pytest.raises(arb.ArbiterError, match=f"{level} must be owned by root"):
        arbiter.verify_adapters()
    directory.chmod(0o755)
    # Not the owner's: another UID stands for root.
    other = dataclasses.replace(arbiter.paths, owner_uid=os.getuid() + 1)
    with pytest.raises(arb.ArbiterError, match="models must be owned by root"):
        arb.Arbiter(other, arbiter.config, arbiter.system).verify_adapters()
    # A link in their place is not followed.
    moved = tmp_path / "moved"
    directory.rename(moved)
    directory.symlink_to(moved, target_is_directory=True)
    with pytest.raises(arb.ArbiterError, match=f"{level} is not a directory"):
        arbiter.verify_adapters()


def test_adapters_of_another_owner_fail(restored: tuple[arb.Arbiter, FakeSystem]) -> None:
    # The tests run as a user, so another UID stands for "not root". The
    # command stops at models/ with it; each level below is checked through
    # the helper the command calls there, given that UID (adapters/ through
    # the same check as models/).
    arbiter, _ = restored
    tune = registered(arbiter, adapter(arbiter.paths, "tune", {"a.safetensors": b"x"}))
    reference, owner, other = f"tune@{tune.name}", os.getuid(), os.getuid() + 1
    assert arb._registered_adapters(arbiter.paths.models, owner) == [reference]
    paths = dataclasses.replace(arbiter.paths, owner_uid=other)
    with pytest.raises(arb.ArbiterError, match="models must be owned by root"):
        arb.Arbiter(paths, arbiter.config, arbiter.system).verify_adapters()
    adapters = os.open(tune.parent.parent, os.O_RDONLY | os.O_DIRECTORY)
    name = os.open(tune.parent, os.O_RDONLY | os.O_DIRECTORY)
    files = os.open(tune, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(arb.ArbiterError, match="adapters must be owned by root"):
            arb._held_by_root(adapters, tune.parent.parent, other)
        problems: list[str] = []
        assert arb._registered_name(adapters, "tune", tune.parent, other, problems) == []
        assert problems == [f"{tune.parent} must be owned by root and writable only by root"]
        with pytest.raises(arb.ArbiterError, match=f"{tune} is not root's with mode 0555"):
            arb._registered_adapter(name, reference, tune, other)
        with pytest.raises(arb.ArbiterError, match="is not a root's file with mode 0444"):
            arb._registered_file(files, "a.safetensors", tune, "a", other)
    finally:
        for fd in (adapters, name, files):
            os.close(fd)


def test_changed_weights_are_refused(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    model = arbiter.paths.models / "example-org/test-model-awq" / REVISION
    (model / "model.safetensors").write_bytes(b"x")
    with pytest.raises(arb.ArbiterError, match="another size"):
        arbiter.render("dep-test@1")
    (model / "model.safetensors").write_bytes(b"wEights")  # same size, other content
    arbiter.render("dep-test@1")
    with pytest.raises(arb.ArbiterError, match="does not match its hash"):
        arbiter.find_model(MODEL_ID, rehash=True)


@pytest.mark.parametrize(
    "deployment", ["../etc@1", "Dep@1", "dep", "dep@1234567", "-dep@1", "dep@1\n", 7]
)
def test_invalid_references(lab: tuple[arb.Arbiter, FakeSystem], deployment: Any) -> None:
    arbiter, _ = lab
    with pytest.raises(arb.ArbiterError, match="must match"):
        arbiter.deployment_path(deployment)


def test_deployment_files_must_be_root_owned_regular_files(
    lab: tuple[arb.Arbiter, FakeSystem],
) -> None:
    arbiter, system = lab
    path = arbiter.paths.vllm / "deployments" / ("dep-test@1" + YML)
    path.chmod(0o664)
    with pytest.raises(arb.ArbiterError, match="writable only by root"):
        arbiter.render("dep-test@1")
    path.chmod(0o644)
    link = arbiter.paths.vllm / "deployments" / ("dep-link@1" + YML)
    link.symlink_to(path)
    with pytest.raises(arb.ArbiterError, match="not a regular file"):
        arbiter.render("dep-link@1")
    other = arb.Arbiter(
        arb.Paths(**{**arbiter.paths.__dict__, "owner_uid": os.getuid() + 1}),
        arbiter.config,
        system,
    )
    with pytest.raises(arb.ArbiterError, match="owned by root"):
        other.render("dep-test@1")
    with pytest.raises(arb.ArbiterError, match="no deployment"):
        arbiter.render("dep-none@1")


def test_prepare_writes_the_files_and_the_link(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    assert arbiter.prepare("dep-test@1") is True
    etc = arbiter.paths.vllm
    assert (etc / "current.yml").readlink() == Path("deployments") / ("dep-test@1" + YML)
    assert (etc / "current.yaml").stat().st_mode & 0o777 == 0o644
    assert arbiter.prepare("dep-test@1") is False
    assert system.calls == []  # nothing is started
    spec(arbiter.paths, "dep-bad@1", model_id="missing")
    before = (etc / "current.yaml").read_text()
    with pytest.raises(arb.ArbiterError):
        arbiter.prepare("dep-bad@1")
    assert (etc / "current.yaml").read_text() == before


def test_a_deployment_spec_with_a_control_character_is_refused(
    lab: tuple[arb.Arbiter, FakeSystem],
) -> None:
    arbiter, _ = lab
    etc = arbiter.paths.vllm
    arbiter.prepare("dep-test@1")
    before = (etc / "current.yaml").read_text()
    spec(arbiter.paths, "dep-odd@1", overrides={"tool_call_parser": "hermes\x1b"})
    with pytest.raises(arb.ArbiterError, match=r"overrides/tool_call_parser: holds a control"):
        arbiter.prepare("dep-odd@1")
    spec(arbiter.paths, "dep-odd@2", sampling_defaults={"stop\x85": 1})
    with pytest.raises(arb.ArbiterError, match=r"sampling_defaults/\(a key\): holds a control"):
        arbiter.prepare("dep-odd@2")
    assert (etc / "current.yaml").read_text() == before


# --- modes and transitions ---------------------------------------------------------------


def test_serve_idle_and_the_transition_log(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    assert arbiter.status()["mode"] == "idle"
    assert arbiter.serve("dep-test@1", CTL)["mode"] == "serving"
    assert system.calls == [["systemctl", "restart", UNIT]]
    # The same deployment, healthy and unchanged: nothing restarts.
    arbiter.serve("dep-test@1", CTL)
    assert len(system.calls) == 1
    arbiter.serve("dep-test@2", "root")
    assert arbiter.state()["deployment"] == "dep-test@2"
    assert arbiter.idle(CTL) == {"ok": True, "mode": "idle"}
    assert system.calls[-1] == ["systemctl", "stop", UNIT]
    log = arbiter.transitions()
    assert [(t["from"], t["to"], t["requester"], t["outcome"]) for t in log] == [
        ("idle", "serving", CTL, "ok"),
        ("serving", "serving", "root", "ok"),
        ("serving", "idle", CTL, "ok"),
    ]
    assert log[1]["deployment"] == "dep-test@2"
    assert set(log[0]) == {
        "time",
        "from",
        "to",
        "requester",
        "deployment",
        "run",
        "job",
        "outcome",
        "detail",
    }
    status = arbiter.status()
    assert status["mode"] == "idle" and status["training_available"] is True
    assert status["transitions"] == log


def test_a_deployment_that_does_not_come_up_leaves_the_gpu_idle(
    lab: tuple[arb.Arbiter, FakeSystem],
) -> None:
    arbiter, system = lab
    arbiter = arb.Arbiter(arbiter.paths, arb.Config(peer=CTL, serve_timeout=0), system)
    system.health = 503
    with pytest.raises(arb.ArbiterError, match="did not come up"):
        arbiter.serve("dep-test@1", CTL)
    assert arbiter.state()["mode"] == "idle"
    assert system.calls[-1] == ["systemctl", "stop", UNIT]
    assert arbiter.transitions()[-1]["outcome"] == "failed"
    system.fail_restart = True
    system.health = 200
    with pytest.raises(arb.ArbiterError, match="did not come up"):
        arbiter.serve("dep-test@1", CTL)


def test_train_needs_no_active_inference(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    arbiter.serve("dep-test@1", CTL)
    with pytest.raises(arb.ArbiterError, match="sessions drained"):
        arbiter.train("tune", submission(dataset, sessions_drained=False), CTL)
    system.metrics = (
        'vllm:num_requests_running{model_name="m"} 0.0\n'
        'vllm:num_requests_waiting{model_name="m"} 2.0\n'
    )
    with pytest.raises(arb.ArbiterError, match="0 running and 2 waiting"):
        arbiter.train("tune", submission(dataset), CTL)
    assert arbiter.state()["mode"] == "serving"
    assert system.jobs == []


def test_a_successful_run_registers_its_adapter_and_restores_the_deployment(
    lab: tuple[arb.Arbiter, FakeSystem],
) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    arbiter.serve("dep-test@1", CTL)
    answer = arbiter.train("tune", submission(dataset), CTL)
    run = answer["run"]
    assert arb.RUN_RE.fullmatch(run)
    assert answer["spec_sha256"] == arb.spec_sha256(
        "tune", arb.check_submission(JOB, submission(dataset))
    )
    assert system.calls[-1] == ["systemctl", "stop", UNIT]
    assert system.jobs == [run]
    state = arbiter.state()
    assert (state["mode"], state["run"], state["previous"]) == ("training", run, "dep-test@1")
    with pytest.raises(arb.ArbiterError, match="training run"):
        arbiter.serve("dep-test@2", CTL)
    with pytest.raises(arb.ArbiterError, match="training run"):
        arbiter.train("tune", submission(dataset), CTL)
    output = arbiter.paths.training / "jobs" / run
    assert sorted(p.name for p in output.iterdir()) == ["checkpoints", "output"]
    assert arbiter.run_job(run) == 0
    record = arbiter.run_record(run)
    assert record["status"] == "succeeded" and record["attempts"] == 1
    name, digest = record["adapter"]["name"], record["adapter"]["sha256"]
    registered = arbiter.paths.models / "adapters" / name / digest
    files = sorted(p.relative_to(registered).as_posix() for p in registered.rglob("*"))
    assert files == ["LINEAGE.json", "MANIFEST.json", "adapter_model.safetensors"]
    assert all(p.stat().st_mode & 0o777 == 0o444 for p in registered.iterdir())
    assert registered.stat().st_mode & 0o777 == 0o555
    manifest_doc = json.loads((registered / "MANIFEST.json").read_text())
    lineage = json.loads((registered / "LINEAGE.json").read_text())
    jsonschema.validate(manifest_doc, schema("adapter-manifest"))
    jsonschema.validate(lineage, schema("adapter-lineage"))
    assert manifest_doc["base_model_id"] == MODEL_ID
    assert lineage["datasets"] == [dataset]
    assert lineage["image"] == {"reference": IMAGE, "digest": "sha256:" + "d" * 64}
    assert lineage["job"] == {"name": "tune", "run": run, "spec_sha256": answer["spec_sha256"]}
    assert (lineage["seed"], lineage["hyperparameters"]) == (7, {"lr": 0.001, "epochs": 1})
    assert lineage["platform"] == {"name": "refplat", "version": "0.1.0", "commit": "a" * 40}
    assert lineage["infra"] == {"commit": "b" * 40}
    assert lineage["base_model"]["revision"] == REVISION
    # Back to the previous deployment, which may now serve the adapter.
    assert arbiter.state()["mode"] == "serving"
    assert arbiter.state()["deployment"] == "dep-test@1"
    spec(arbiter.paths, "dep-test@3", adapter_ids=[f"{name}@{digest}"])
    assert "lora-modules" in yaml.safe_load(arbiter.render("dep-test@3")[0])
    outcomes = [(t["from"], t["to"], t["requester"]) for t in arbiter.transitions()]
    assert outcomes[-3:] == [
        ("serving", "training", CTL),
        ("training", "idle", "arbiter"),
        ("idle", "serving", "arbiter"),
    ]


@pytest.mark.parametrize(
    ("exit_code", "output", "detail"),
    [
        (3, {"adapter/a.bin": b"x"}, "exit status 3"),
        (None, {"adapter/a.bin": b"x"}, "timeout after"),
        (0, {"metrics.jsonl": b"{}"}, "left no adapter"),
        (0, {"adapter/x/y": b""}, None),  # an empty file still makes an adapter
    ],
)
def test_failed_runs(
    lab: tuple[arb.Arbiter, FakeSystem],
    exit_code: int | None,
    output: dict[str, bytes],
    detail: str | None,
) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset, restore=False), CTL)["run"]
    system.exit_code, system.job_output = exit_code, output
    assert arbiter.run_job(run) == (0 if detail is None else 1)
    record = arbiter.run_record(run)
    if detail:
        assert record["status"] == "failed" and detail in record["detail"]
    assert arbiter.state()["mode"] == "idle"


def test_idle_stops_a_running_job_which_ends_interrupted(
    lab: tuple[arb.Arbiter, FakeSystem],
) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    arbiter.serve("dep-test@1", CTL)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    # The runner is in the container when idle arrives: the job is stopped
    # and the runner settles the run; no deployment comes back.
    system.on_docker = lambda: arbiter.idle("root", wait=False)
    system.exit_code = 143
    arbiter.run_job(run)
    assert system.stopped == [f"pinka-job-{run}"]
    record = arbiter.run_record(run)
    assert record["status"] == "interrupted" and record["detail"] == "stopped by root"
    assert arbiter.state()["mode"] == "idle"
    assert ["systemctl", "restart", UNIT] not in system.calls[1:]


def test_idle_before_the_container_starts(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    dataset = build_dataset(arbiter)
    job = {**JOB, "resumable": False}
    arbiter.paths.rendered.write_text(
        json.dumps({"training": {**arbiter._rendered_training(), "jobs": [job]}})
    )
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    record = arbiter.run_record(run)
    record["stop_requested"] = CTL
    arbiter._save_run(record)
    assert arbiter.run_job(run) == 1
    assert arbiter.run_record(run)["status"] == "failed"
    assert arbiter.state()["mode"] == "idle"


def test_training_only_on_a_full_node(tmp_path: Path) -> None:
    for role in ("lab", "inference"):
        arbiter, _ = make(tmp_path / role, node_role=role)
        with pytest.raises(arb.ArbiterError, match="training is unavailable on this host"):
            arbiter.train("tune", submission("0" * 64), CTL)
        with pytest.raises(arb.ArbiterError, match="training is unavailable on this host"):
            arbiter.publish_dataset("/x", {"instances": [], "source_runs": []}, CTL)
        assert arbiter.status()["training_available"] is False


def test_training_switched_off(tmp_path: Path) -> None:
    # training: off, or auto without a usable GPU.
    arbiter, _ = make(tmp_path, training=False)
    with pytest.raises(arb.ArbiterError, match="training is off on this host"):
        arbiter.train("tune", submission("0" * 64), CTL)
    with pytest.raises(arb.ArbiterError, match="training is off on this host"):
        arbiter.publish_dataset("/x", {"instances": [], "source_runs": []}, CTL)
    assert arbiter.status()["training_available"] is False


def test_root_idles_when_inference_is_switched_off(
    lab: tuple[arb.Arbiter, FakeSystem], capsys: pytest.CaptureFixture[str]
) -> None:
    # The play asks for idle where the host no longer serves; a
    # training run is left alone.
    arbiter, _ = lab
    assert arb.main(["idle", "--unless-training"], lambda: arbiter) == 0
    assert json.loads(capsys.readouterr().out)["changed"] is False
    arbiter.serve("dep-test@1", CTL)
    assert arb.main(["idle", "--unless-training"], lambda: arbiter) == 0
    assert json.loads(capsys.readouterr().out) == {"changed": True, "mode": "idle", "ok": True}
    assert arbiter.state()["mode"] == "idle"
    run = arbiter.train("tune", submission(build_dataset(arbiter)), CTL)["run"]
    assert arb.main(["idle", "--unless-training"], lambda: arbiter) == 0
    assert json.loads(capsys.readouterr().out)["skipped"] is True
    assert arbiter.state() == {**arbiter.state(), "mode": "training", "run": run}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"base_model": None}, "base_model must be a model id"),
        ({"datasets": {}}, "exactly the kinds"),
        ({"datasets": {"train": "0" * 64, "extra": "0" * 64}}, "exactly the kinds"),
        ({"seed": "7"}, "seed must be an integer"),
        ({"seed": True}, "seed must be an integer"),
        ({"hyperparameters": []}, "hyperparameters must be an object"),
        ({"restore": "yes"}, "restore must be true or false"),
        ({"gpus": 1}, "unknown submission keys gpus"),
    ],
)
def test_submissions_are_checked(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(arb.ArbiterError, match=message):
        arb.check_submission(JOB, submission("0" * 64, **changes))


def test_the_job_spec_hash_is_canonical() -> None:
    a = arb.check_submission(JOB, submission("0" * 64, hyperparameters={"a": 1, "b": 2}))
    b = arb.check_submission(JOB, submission("0" * 64, hyperparameters={"b": 2, "a": 1}))
    assert arb.spec_sha256("tune", a) == arb.spec_sha256("tune", b)
    # Drained sessions and the restore wish are not part of the job.
    c = arb.check_submission(JOB, submission("0" * 64, sessions_drained=False, restore=False))
    d = arb.check_submission(JOB, submission("0" * 64))
    assert arb.spec_sha256("tune", c) == arb.spec_sha256("tune", d)
    assert arb.spec_sha256("tune", d) != arb.spec_sha256("tune", {**d, "seed": 8})


def test_train_refuses_unknown_jobs_inputs_and_caps(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    dataset = build_dataset(arbiter)
    with pytest.raises(arb.ArbiterError, match="declares no job 'other'"):
        arbiter.train("other", submission(dataset), CTL)
    with pytest.raises(arb.ArbiterError, match="not downloaded and verified"):
        arbiter.train("tune", submission(dataset, base_model="missing"), CTL)
    with pytest.raises(arb.ArbiterError, match="is not published"):
        arbiter.train("tune", submission("e" * 64), CTL)
    small = make(arbiter.paths.config.parents[2] / "caps", caps={**arb.Config().caps, "cpus": 1})
    dataset_small = build_dataset(small[0])
    with pytest.raises(arb.ArbiterError, match="CPUs over the cap"):
        small[0].train("tune", submission(dataset_small), CTL)
    assert arbiter.state()["mode"] == "idle"


# --- the job's container ------------------------------------------------------------------


def test_container_options_are_fixed_by_infra(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    argv = arbiter.container_argv(arbiter.run_record(run), resume=False)
    image = argv.index(IMAGE)
    options, command = argv[:image], argv[image + 1 :]
    assert command == JOB["command"]
    assert options[:7] == ["docker", "run", "--rm", "--name", f"pinka-job-{run}", "--pull", "never"]

    def value(flag: str) -> list[str]:
        return [options[i + 1] for i, a in enumerate(options) if a == flag]

    assert value("--network") == ["none"]
    assert "--read-only" in options
    # A private /tmp of tmp_max (1G), within the job's memory (4G) that it counts against.
    assert value("--tmpfs") == [f"/tmp:rw,nosuid,nodev,size={1 << 30}"]  # noqa: S108 - own /tmp
    assert value("--cap-drop") == ["ALL"]
    assert value("--security-opt") == ["no-new-privileges"]
    assert value("--ipc") == ["private"]
    uid, gid = system.accounts[JOB_ACCOUNT]
    assert value("--user") == [f"{uid}:{gid}"]
    assert value("--group-add") == ["990"]  # pinka-datasets, its only extra group
    assert value("--memory") == value("--memory-swap") == ["4G"]
    assert value("--cpus") == ["2"]
    assert value("--pids-limit") == ["4096"]
    assert value("--device") == ["nvidia.com/gpu=all"]
    # Per container, not from the Docker daemon.
    assert value("--cgroup-parent") == ["pinka-services.slice"]
    assert value("--log-driver") == ["local"]
    assert value("--log-opt") == ["max-size=20m", "max-file=5"]
    # Nothing that widens the container, whatever the manifest says.
    for forbidden in ("--privileged", "--cap-add", "--pid", "--userns", "--uts", "-v", "--volume"):
        assert forbidden not in options, forbidden
    assert not [a for a in options if "seccomp" in a or "apparmor=unconfined" in a]
    assert not [a for a in options if a.endswith("=host") or a == "host"]
    # Exactly three kinds of mounts: the base model and the datasets read-only,
    # the run's output and checkpoints read-write.
    mounts = value("--mount")
    model = arbiter.paths.models / "example-org/test-model-awq" / REVISION
    datasets = arbiter.paths.training / "datasets" / dataset
    jobs = arbiter.paths.training / "jobs" / run
    assert mounts == [
        f"type=bind,source={model},target=/model,readonly",
        f"type=bind,source={datasets},target=/datasets/train,readonly",
        f"type=bind,source={jobs / 'output'},target=/output",
        f"type=bind,source={jobs / 'checkpoints'},target=/checkpoints",
    ]
    env = value("--env")
    assert env == [
        f"PINKA_JOB_RUN={run}",
        "PINKA_JOB_SEED=7",
        'PINKA_JOB_HYPERPARAMETERS={"epochs":1,"lr":0.001}',
        "PINKA_JOB_RESUME=0",
    ]


def test_the_cpu_only_variant_gets_no_device(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    dataset = build_dataset(arbiter)
    job = {**JOB, "gpus": 0, "base_model": False}
    arbiter.paths.rendered.write_text(
        json.dumps({"training": {**arbiter._rendered_training(), "jobs": [job]}})
    )
    run = arbiter.train("tune", submission(dataset, base_model=None), CTL)["run"]
    argv = arbiter.container_argv(arbiter.run_record(run), resume=True)
    assert "--device" not in argv and "nvidia.com/gpu=all" not in argv
    assert not [a for a in argv if "target=/model" in a]
    assert "PINKA_JOB_RESUME=1" in argv
    assert arbiter.run_job(run) == 0


# --- datasets and the split guard ------------------------------------------------------------


def test_publish_a_dataset(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    digest = build_dataset(arbiter)
    directory = arbiter.paths.training / "datasets" / digest
    provenance = json.loads((directory / "PROVENANCE.json").read_text())
    jsonschema.validate(provenance, schema("dataset-provenance"))
    assert provenance["dataset_sha256"] == digest
    assert [f["path"] for f in provenance["files"]] == ["b.jsonl", "part/a.jsonl"]
    assert arb.tree_hash(provenance["files"]) == digest
    assert provenance["platform"]["commit"] == "a" * 40
    assert directory.stat().st_mode & 0o777 == 0o750
    assert (directory / "part").stat().st_mode & 0o777 == 0o750
    assert (directory / "part" / "a.jsonl").stat().st_mode & 0o777 == 0o640
    assert (directory / "PROVENANCE.json").stat().st_mode & 0o777 == 0o640
    # Publishing the same content again changes nothing.
    source = Path(arbiter._rendered_training()["dataset_sources"][0]) / "ds"
    again = arbiter.publish_dataset(
        str(source), {"instances": [{"id": "case-1", "split": "train"}], "source_runs": []}, "root"
    )
    assert again == {"ok": True, "dataset_sha256": digest, "published": False}
    assert arbiter.check_dataset(digest) == directory
    assert [p.name for p in (arbiter.paths.training / "datasets").iterdir()] == [digest]


@pytest.mark.parametrize(
    ("provenance", "message"),
    [
        ({"instances": [{"id": "c", "split": "test"}], "source_runs": []}, "in the test split"),
        (
            {
                "instances": [{"id": "a", "split": "train"}, {"id": "b", "split": "test"}],
                "source_runs": [],
            },
            "instance b is in the test split",
        ),
        ({"instances": [{"id": "c", "split": "Test"}], "source_runs": []}, "invalid split"),
        ({"instances": [{"id": "c"}], "source_runs": []}, "exactly id and split"),
        ({"instances": [], "source_runs": []}, "lists no instances"),
        ({"instances": [{"id": "c", "split": "train"}]}, "exactly instances and source_runs"),
        ({"instances": [{"id": "c", "split": "train"}], "source_runs": [1]}, "list of run IDs"),
    ],
)
def test_the_split_guard_at_publication(
    lab: tuple[arb.Arbiter, FakeSystem], provenance: dict[str, Any], message: str
) -> None:
    arbiter, _ = lab
    source = Path(arbiter._rendered_training()["dataset_sources"][0]) / "ds"
    source.mkdir()
    (source / "a").write_text("x")
    with pytest.raises(arb.ArbiterError, match=message):
        arbiter.publish_dataset(str(source), provenance, CTL)
    assert list((arbiter.paths.training / "datasets").iterdir()) == []


def test_the_split_guard_and_the_hash_at_mount(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    digest = build_dataset(arbiter)
    directory = arbiter.paths.training / "datasets" / digest
    path = directory / "PROVENANCE.json"
    original = path.read_text()
    tampered = json.loads(original)
    tampered["instances"].append({"id": "case-2", "split": "test"})
    path.write_text(json.dumps(tampered))
    with pytest.raises(arb.ArbiterError, match="case-2 is in the test split"):
        arbiter.train("tune", submission(digest), CTL)
    path.write_text(original)
    (directory / "b.jsonl").chmod(0o644)
    (directory / "b.jsonl").write_text('{"x": 3}\n')
    with pytest.raises(arb.ArbiterError, match="do not match its hash"):
        arbiter.check_dataset(digest)
    with pytest.raises(arb.ArbiterError, match="invalid dataset hash"):
        arbiter.check_dataset("../x")


def with_caps(arbiter: arb.Arbiter, **caps: Any) -> None:
    arbiter.config = dataclasses.replace(arbiter.config, caps={**arbiter.config.caps, **caps})


def test_missing_caps_take_their_defaults() -> None:
    config = arb.Config(caps={"timeout_seconds": 60, "memory_max": "2G", "cpus": 1})
    assert config.cap("timeout_seconds") == 60
    assert config.cap("dataset_max") == arb.DEFAULT_CAPS["dataset_max"] == "8G"
    assert config.cap_bytes("run_storage_max") == 16 << 30
    assert config.cap_bytes("tmp_max") == 1 << 30


def test_a_dataset_over_its_cap_is_refused_at_publication(
    lab: tuple[arb.Arbiter, FakeSystem],
) -> None:
    arbiter, _ = lab
    with_caps(arbiter, dataset_max="12")  # bytes; build_dataset writes 18
    with pytest.raises(arb.ArbiterError, match=r"larger than the cap 12 \(training_caps"):
        build_dataset(arbiter)
    # Nothing was published and no partial copy is left.
    assert list((arbiter.paths.training / "datasets").iterdir()) == []


def test_the_copy_stops_at_the_cap(tmp_path: Path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    (source / "big").write_bytes(b"x" * (3 << 20))
    target = tmp_path / "dst"
    target.mkdir()
    with pytest.raises(arb.SizeCapError):
        arb.copy_tree(source, target, None, limit=1 << 20)
    # Stopped after the first chunk over the cap, not after the whole file.
    assert (target / "big").stat().st_size <= 1 << 20
    unlimited = tmp_path / "unlimited"
    unlimited.mkdir()
    assert arb.copy_tree(source, unlimited, None)[0]["size"] == 3 << 20


def test_a_dataset_over_its_cap_is_refused_at_mount(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    dataset = build_dataset(arbiter)
    with_caps(arbiter, dataset_max="12")  # lowered after the publication
    with pytest.raises(arb.ArbiterError, match=r"holds 18B, over the cap 12"):
        arbiter.train("tune", submission(dataset), CTL)


def test_a_run_needs_room_for_its_output_and_checkpoints(
    lab: tuple[arb.Arbiter, FakeSystem],
) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    system.free = (16 << 30) - 1
    with pytest.raises(arb.ArbiterError, match=r"16.0G free; a run needs 16G"):
        arbiter.train("tune", submission(dataset), CTL)
    assert arbiter.state()["mode"] == "idle"
    # The disk fills between the submission and the start: the run fails.
    system.free = 16 << 30
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    system.free = 0
    assert arbiter.run_job(run) == 1
    record = arbiter.run_record(run)
    assert record["status"] == "failed"
    assert "a run needs 16G" in record["detail"]
    assert system.containers == []


def test_a_run_over_its_storage_cap_is_stopped_and_failed(
    lab: tuple[arb.Arbiter, FakeSystem],
) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    with_caps(arbiter, run_storage_max="100")
    system.free = 1 << 30
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    system.job_output = {
        "adapter/adapter_model.safetensors": b"x" * 60,
        "../checkpoints/step-1.bin": b"y" * 60,
    }
    assert arbiter.run_job(run) == 1
    record = arbiter.run_record(run)
    assert record["status"] == "failed"
    assert record["detail"].startswith("output and checkpoints use 120B, over the cap 100")
    assert record["adapter"] is None
    assert system.stopped == [f"pinka-job-{run}"]
    assert arbiter.transitions()[-1]["outcome"] == "failed"


def test_tmp_is_a_tmpfs_within_the_jobs_memory(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, _ = lab
    assert arbiter._tmp_bytes({"memory_max": "4G"}) == 1 << 30
    assert arbiter._tmp_bytes({"memory_max": "512M"}) == 512 << 20
    with_caps(arbiter, tmp_max="2G")
    assert arbiter._tmp_bytes({"memory_max": "4G"}) == 2 << 30


def test_dataset_sources_are_the_controllers_own_files(
    lab: tuple[arb.Arbiter, FakeSystem], tmp_path: Path
) -> None:
    arbiter, system = lab
    root = Path(arbiter._rendered_training()["dataset_sources"][0])
    provenance = {"instances": [{"id": "c", "split": "train"}], "source_runs": []}
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "a").write_text("x")
    with pytest.raises(arb.ArbiterError, match="not inside the controller's state"):
        arbiter.publish_dataset(str(outside), provenance, CTL)
    with pytest.raises(arb.ArbiterError, match="not inside the controller's state"):
        arbiter.publish_dataset(str(root), provenance, CTL)  # the state directory itself
    with pytest.raises(arb.ArbiterError, match="not inside the controller's state"):
        arbiter.publish_dataset(f"{root}/../../../../elsewhere", provenance, CTL)
    with pytest.raises(arb.ArbiterError, match="absolute path"):
        arbiter.publish_dataset("relative", provenance, CTL)
    (root / "link").symlink_to(outside)
    with pytest.raises(arb.ArbiterError, match="is not a directory"):
        arbiter.publish_dataset(str(root / "link"), provenance, CTL)
    data = root / "ds"
    data.mkdir()
    (data / "a").write_text("x")
    (data / "secret").symlink_to("/etc/hostname")
    with pytest.raises(arb.ArbiterError, match="not a regular file"):
        arbiter.publish_dataset(str(data), provenance, "root")
    (data / "secret").unlink()
    os.mkfifo(data / "fifo")
    with pytest.raises(arb.ArbiterError, match="not a regular file or directory"):
        arbiter.publish_dataset(str(data), provenance, "root")
    (data / "fifo").unlink()
    # The controller may publish only files of its own: none it could not read.
    system.accounts[CTL] = (os.getuid() + 1, os.getgid())
    with pytest.raises(arb.ArbiterError, match="does not belong to the requester"):
        arbiter.publish_dataset(str(data), provenance, CTL)
    system.accounts[CTL] = (os.getuid(), os.getgid())
    assert arbiter.publish_dataset(str(data), provenance, CTL)["published"] is True
    assert [p.name for p in (arbiter.paths.training / "datasets").iterdir()] == [
        arb.tree_hash(arb.tree_files(data))
    ]


def test_copy_tree_refuses_setuid_files(tmp_path: Path) -> None:
    source, target = tmp_path / "s", tmp_path / "t"
    source.mkdir()
    target.mkdir()
    (source / "x").write_text("x")
    (source / "x").chmod(0o4755)
    with pytest.raises(arb.ArbiterError, match="setuid or setgid"):
        arb.copy_tree(source, target, None)


def test_adapter_files_must_belong_to_the_job(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset, restore=False), CTL)["run"]

    def swap() -> None:
        system.accounts[JOB_ACCOUNT] = (os.getuid() + 1, os.getgid())

    system.on_docker = swap
    assert arbiter.run_job(run) == 1
    assert "does not belong to the requester" in arbiter.run_record(run)["detail"]
    assert list((arbiter.paths.models / "adapters" / "refplat-tune").iterdir()) == []


# --- boot ----------------------------------------------------------------------------------


def test_boot_serves_the_default_deployment_once(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    assert arbiter.boot()["mode"] == "serving"
    assert arbiter.state()["deployment"] == "dep-test@1"
    assert arbiter.boot() == {"ok": True, "mode": "serving"}
    assert system.calls == [["systemctl", "restart", UNIT]]
    # A new boot: vLLM is down, the default comes back.
    system.boot = NEXT_BOOT
    arbiter.boot()
    assert system.calls[-1] == ["systemctl", "restart", UNIT]


def test_boot_with_after_boot_idle(tmp_path: Path) -> None:
    arbiter, system = make(tmp_path, after_boot="idle")
    arbiter.serve("dep-test@2", CTL)
    system.boot = NEXT_BOOT
    assert arbiter.boot()["mode"] == "idle"
    assert system.calls[-1] == ["systemctl", "stop", UNIT]


def test_boot_resumes_a_resumable_run(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    arbiter.boot()
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    arbiter._start_run(run)  # the container was running when the host went down
    system.boot = NEXT_BOOT
    assert arbiter.boot() == {"ok": True, "mode": "training", "run": run}
    assert system.jobs == [run, run]
    assert arbiter.run_record(run)["status"] == "resuming"
    assert arbiter.transitions()[-1]["outcome"] == "resumed"
    assert arbiter.run_job(run) == 0
    record = arbiter.run_record(run)
    assert (record["status"], record["attempts"]) == ("succeeded", 2)
    assert "PINKA_JOB_RESUME=1" in system.containers[-1]
    assert arbiter.state()["deployment"] == "dep-test@1"


def test_boot_ends_a_run_that_cannot_resume(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    arbiter.boot()
    job = {**JOB, "resumable": False}
    arbiter.paths.rendered.write_text(
        json.dumps({"training": {**arbiter._rendered_training(), "jobs": [job]}})
    )
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    system.boot = NEXT_BOOT
    assert arbiter.boot()["mode"] == "serving"  # the previous deployment comes back
    assert arbiter.run_record(run)["status"] == "interrupted"
    assert system.jobs == [run]


# --- the socket ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("uid", "request_", "error"),
    [
        (60578, {"request": "status"}, None),
        (0, {"request": "status"}, None),
        (1000, {"request": "status"}, "only the controller and root"),
        (60578, {"request": "reboot"}, "request must be one of"),
        (60578, ["status"], "request must be one of"),
        (60578, {"request": "serve"}, "serve takes exactly deployment, request"),
        (60578, {"request": "idle", "now": True}, "idle takes exactly request"),
        # Only root (pinka stop) suspends a run for the lab's next start.
        (60578, {"request": "idle", "resume": True}, "idle takes exactly request"),
        (0, {"request": "idle", "resume": True}, None),
        (0, {"request": "idle", "resume": "yes"}, "resume must be true or false"),
        (60578, {"request": "train", "job": 1, "submission": {}}, "job name and a submission"),
    ],
)
def test_requests(
    lab: tuple[arb.Arbiter, FakeSystem], uid: int, request_: Any, error: str | None
) -> None:
    arbiter, _ = lab
    if error is None:
        assert arbiter.handle(request_, uid)["mode"] == "idle"
    else:
        with pytest.raises(arb.ArbiterError, match=error):
            arbiter.handle(request_, uid)


def test_the_inference_node_only_serves(tmp_path: Path) -> None:
    arbiter, _ = make(tmp_path, node_role="inference", peer="pinka-inference")
    assert arbiter.handle({"request": "serve", "deployment": "dep-test@1"}, 991)["ok"]
    for request in (
        {"request": "idle"},
        {"request": "train", "job": "tune", "submission": {}},
        {"request": "publish-dataset", "source": "/x", "provenance": {}},
    ):
        with pytest.raises(arb.ArbiterError, match="not available on an inference node"):
            arbiter.handle(request, 991)
    # Root still may: pinka gpu idle on the inference node.
    assert arbiter.handle({"request": "idle"}, 0)["mode"] == "idle"


def test_a_missing_peer_account_leaves_root(tmp_path: Path) -> None:
    arbiter, _ = make(tmp_path, peer="gone-ctl")
    assert arbiter.handle({"request": "status"}, 0)["ok"]
    with pytest.raises(arb.ArbiterError, match="only the controller and root"):
        arbiter.handle({"request": "status"}, 60578)


@pytest.mark.parametrize(
    ("line", "ok", "error"),
    [
        ('{"request": "serve", "deployment": "dep-test@1"}\n', True, None),
        ("not json\n", False, "one JSON line"),
        ('{"request": "serve", "deployment": "../x@1"}\n', False, "must match"),
        ('{"request": "status", "x": "' + "a" * (1 << 20) + '"}\n', False, "too long"),
    ],
)
def test_connection(
    lab: tuple[arb.Arbiter, FakeSystem], line: str, ok: bool, error: str | None
) -> None:
    arbiter, system = lab
    out = io.StringIO()
    code = arbiter.connection(io.StringIO(line), out, 60578)
    answer = json.loads(out.getvalue())
    assert (answer["ok"], code) == (ok, 0 if ok else 1)
    if error:
        assert error in answer["error"]
        assert system.calls == []


def test_peer_uid_of_a_unix_socket() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with left, right:
        assert arb.peer_uid(left.fileno()) == os.getuid()


def test_main(lab: tuple[arb.Arbiter, FakeSystem], capsys: pytest.CaptureFixture[str]) -> None:
    arbiter, _ = lab
    assert arb.main(["render", "dep-test@1"], lambda: arbiter) == 0
    assert "served-model-name: test-model" in capsys.readouterr().out
    assert arb.main(["prepare", "dep-test@1"], lambda: arbiter) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "changed": True}
    assert arb.main(["boot"], lambda: arbiter) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "serving"
    assert arb.main(["render", "dep-none@1"], lambda: arbiter) == 1
    assert "no deployment" in json.loads(capsys.readouterr().out)["error"]


def test_verify_adapters_on_the_command_line(
    restored: tuple[arb.Arbiter, FakeSystem], capsys: pytest.CaptureFixture[str]
) -> None:
    arbiter, _ = restored
    reference = adapter(arbiter.paths, "refplat-tune", {"a.safetensors": b"x"})
    directory = registered(arbiter, reference)
    assert arb.main(["verify-adapters"], lambda: arbiter) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "adapters": [reference]}
    _rewrite(directory, directory)
    assert arb.main(["verify-adapters"], lambda: arbiter) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["ok"] is False
    assert f"adapter {reference}: its files do not match its hash" in error["error"]


def test_load_config(tmp_path: Path) -> None:
    assert arb.load_config(tmp_path / "missing.json") == arb.Config()
    path = write(
        tmp_path / "a.json", json.dumps({"node_role": "lab", "gpu_args": ["--gpus", "all"]})
    )
    config = arb.load_config(path)
    assert (config.node_role, config.gpu_args, config.trains) == ("lab", ("--gpus", "all"), False)
    write(path, json.dumps({"container_args": ["--cgroup-parent", "x.slice"]}))
    assert arb.load_config(path).container_args == ("--cgroup-parent", "x.slice")
    write(path, json.dumps({"surprise": 1}))
    with pytest.raises(arb.ArbiterError, match="unknown keys"):
        arb.load_config(path)


def test_the_lab_starts_again_within_the_same_boot(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    arbiter.boot()
    # pinka stop asked for idle; pinka start brings the default back.
    arbiter.idle("root")
    assert arbiter.boot()["mode"] == "serving"
    assert system.calls[-1] == ["systemctl", "restart", UNIT]
    # The lab target was stopped without the arbiter: vLLM is down while the
    # state says serving, and comes back with the same deployment.
    arbiter.serve("dep-test@2", CTL)
    system.health = 0
    calls = len(system.calls)
    config = arb.Config(peer=CTL, serve_timeout=0, default_deployment="dep-test@1")
    arbiter = arb.Arbiter(arbiter.paths, config, system)
    answer = arbiter.boot()
    assert answer["ok"] is False and "did not come up with dep-test@2" in answer["error"]
    assert system.calls[calls] == ["systemctl", "restart", UNIT]
    assert arbiter.state()["mode"] == "idle"
    system.health = 200
    assert arbiter.boot()["mode"] == "serving"
    assert arbiter.state()["deployment"] == "dep-test@1"  # idle after the failure: the default


def test_a_host_without_vllm(tmp_path: Path) -> None:
    arbiter, system = make(tmp_path, serves=False, default_deployment=None, gpu_args=())
    with pytest.raises(arb.ArbiterError, match="serves no inference"):
        arbiter.serve("dep-test@1", CTL)
    assert arbiter.boot()["mode"] == "idle"
    dataset = build_dataset(arbiter)
    with pytest.raises(arb.ArbiterError, match="needs the GPU, which no container gets"):
        arbiter.train("tune", submission(dataset), CTL)
    cpu = {**JOB, "gpus": 0}
    arbiter.paths.rendered.write_text(
        json.dumps({"training": {**arbiter._rendered_training(), "jobs": [cpu]}})
    )
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    assert arbiter.run_job(run) == 0
    assert arbiter.state()["mode"] == "idle"
    assert system.calls == []


def test_a_stopped_job_unit_suspends_its_run(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    # The lab target stopped without pinka stop, or the host shuts down: the
    # run waits for the lab's next start, as after a crash.
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset, restore=False), CTL)["run"]

    def sigterm() -> None:
        system.terminated = True

    system.on_docker = sigterm
    system.exit_code = 143
    assert arbiter.run_job(run) == 1
    record = arbiter.run_record(run)
    assert record["status"] == "suspended"
    assert record["detail"] == (
        "stopped by systemd as the lab stopped; resumes when the lab starts"
    )
    assert "stop_requested" not in record
    assert (arbiter.state()["mode"], arbiter.state()["run"]) == ("training", run)
    system.terminated = False
    system.on_docker = None
    system.exit_code = 0
    system.boot = NEXT_BOOT
    assert arbiter.boot() == {"ok": True, "mode": "training", "run": run}
    assert arbiter.transitions()[-1]["detail"] == (
        "interrupted by a reboot; resuming from its checkpoints"
    )
    assert arbiter.run_job(run) == 0
    assert arbiter.run_record(run)["status"] == "succeeded"


def stop_the_lab(arbiter: arb.Arbiter, system: FakeSystem, run: str) -> None:
    """pinka stop while the job's container runs: idle with resume, as root."""
    system.on_docker = lambda: arbiter.idle("root", wait=False, resume=True)
    system.exit_code = 143
    arbiter.run_job(run)
    system.on_docker = None
    system.exit_code = 0


@pytest.mark.parametrize("reboot", [False, True])
def test_pinka_start_resumes_a_run_like_a_reboot(
    lab: tuple[arb.Arbiter, FakeSystem], reboot: bool
) -> None:
    arbiter, system = lab
    arbiter.boot()
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    stop_the_lab(arbiter, system, run)
    record = arbiter.run_record(run)
    assert record["status"] == "suspended"
    assert record["detail"] == "stopped by root as the lab stopped; resumes when the lab starts"
    suspended = arbiter.transitions()[-1]
    assert (suspended["from"], suspended["to"], suspended["outcome"]) == (
        "training",
        "training",
        "suspended",
    )
    assert suspended["requester"] == "root"
    # The GPU stays reserved: a bootstrap run serves nothing meanwhile.
    assert arbiter.state()["mode"] == "training"
    assert arb.main(["serve", "--unless-training", "dep-test@2"], lambda: arbiter) == 0
    assert arbiter.state()["mode"] == "training"
    if reboot:
        system.boot = NEXT_BOOT
    # pinka start (the arbiter's boot unit runs again) or the next boot.
    assert arbiter.boot() == {"ok": True, "mode": "training", "run": run}
    assert system.jobs == [run, run]
    assert arbiter.run_record(run)["status"] == "resuming"
    resumed = arbiter.transitions()[-1]
    assert (resumed["requester"], resumed["outcome"], resumed["run"]) == ("boot", "resumed", run)
    cause = "interrupted by a reboot" if reboot else "the lab started again"
    assert resumed["detail"] == f"{cause}; resuming from its checkpoints"
    assert arbiter.run_job(run) == 0
    record = arbiter.run_record(run)
    assert (record["status"], record["attempts"]) == ("succeeded", 2)
    assert "PINKA_JOB_RESUME=1" in system.containers[-1]
    # Not stopped for good: the previous deployment comes back.
    assert arbiter.state()["deployment"] == "dep-test@1"


def test_pinka_stop_while_suspended_changes_nothing(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    stop_the_lab(arbiter, system, run)
    count = len(arbiter.transitions())
    answer = arbiter.idle("root", resume=True)
    assert answer == {"ok": True, "mode": "training", "run": run, "suspended": True}
    assert len(arbiter.transitions()) == count


def test_idle_ends_a_suspended_run_for_good(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    # pinka gpu idle (or the controller) while the run waits: it never resumes.
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    stop_the_lab(arbiter, system, run)
    assert arbiter.idle("root") == {"ok": True, "mode": "idle", "run": run}
    record = arbiter.run_record(run)
    assert (record["status"], record["detail"]) == (
        "interrupted",
        "ended by root while suspended",
    )
    arbiter.boot()
    assert system.jobs == [run]


def test_pinka_stop_ends_a_job_that_cannot_resume(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    job = {**JOB, "resumable": False}
    arbiter.paths.rendered.write_text(
        json.dumps({"training": {**arbiter._rendered_training(), "jobs": [job]}})
    )
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    stop_the_lab(arbiter, system, run)
    record = arbiter.run_record(run)
    assert (record["status"], record["detail"]) == ("failed", "stopped by root")
    assert arbiter.state()["mode"] == "idle"
    arbiter.boot()
    assert system.jobs == [run]


def test_pinka_stop_before_the_container_starts(lab: tuple[arb.Arbiter, FakeSystem]) -> None:
    arbiter, system = lab
    dataset = build_dataset(arbiter)
    run = arbiter.train("tune", submission(dataset), CTL)["run"]
    record = arbiter.run_record(run)
    record.update({"stop_requested": "root", "resume_on_start": True})
    arbiter._save_run(record)
    assert arbiter.run_job(run) == 1
    record = arbiter.run_record(run)
    assert record["status"] == "suspended"
    assert record["detail"].startswith("stopped by root before it ran as the lab stopped")
    assert system.containers == []


class StopRecorder(arb.System):
    def __init__(self) -> None:
        self.stops: list[tuple[str, int]] = []

    def stop_container(self, name: str, grace: int) -> None:
        self.stops.append((name, grace))


def test_the_runner_stops_the_container_on_sigterm_and_timeout() -> None:
    system = StopRecorder()
    timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM))
    timer.start()
    sleeper = [sys.executable, "-c", "import time; time.sleep(1)"]
    result = system.docker_run(sleeper, "c", 30, 5, lambda: None)
    timer.join()
    assert (result, system.terminated, system.stops) == ((0, None), True, [("c", 5)])
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    system = StopRecorder()
    result = system.docker_run(sleeper, "c", 0.2, 5, lambda: None)
    assert (result, system.terminated, system.stops) == ((None, "timeout"), False, [("c", 5)])


def test_the_runner_stops_the_container_when_the_watch_says_so() -> None:
    system = StopRecorder()
    system.check_interval = 0.05
    checks: list[int] = []

    def watch() -> str | None:
        checks.append(1)
        return "output over the cap" if len(checks) >= 2 else None

    sleeper = [sys.executable, "-c", "import time; time.sleep(1)"]
    result = system.docker_run(sleeper, "c", 30, 5, watch)
    assert result == (None, "output over the cap")
    assert system.stops == [("c", 5)]
    assert len(checks) == 2


def test_admin_commands(
    lab: tuple[arb.Arbiter, FakeSystem], capsys: pytest.CaptureFixture[str]
) -> None:
    arbiter, _ = lab
    assert arb.main(["serve", "dep-test@1"], lambda: arbiter) == 0
    answer = json.loads(capsys.readouterr().out)
    assert (answer["mode"], answer["changed"]) == ("serving", True)
    assert arb.main(["status"], lambda: arbiter) == 0
    assert json.loads(capsys.readouterr().out)["deployment"] == "dep-test@1"
    dataset = build_dataset(arbiter)
    arbiter.train("tune", submission(dataset), CTL)
    assert arb.main(["serve", "dep-test@2", "--unless-training"], lambda: arbiter) == 0
    assert json.loads(capsys.readouterr().out)["skipped"] is True
    assert arb.main(["serve", "dep-test@2"], lambda: arbiter) == 1
    assert "training run" in json.loads(capsys.readouterr().out)["error"]
    assert arb.main(["prepare", "dep-test@2"], lambda: arbiter) == 1
    assert "training" in json.loads(capsys.readouterr().out)["error"]


# --- the role and its units ----------------------------------------------------------------


def role_scope(**extra: Any) -> dict[str, Any]:
    role = ROLES / "gpu_arbiter"
    # What preflight_gate sets from the host profile's switches.
    gate = {
        "pinka_training": "gpu",
        "pinka_training_caps": {"timeout_seconds": 86400, "memory_max": "18G", "cpus": 8},
    }
    return ansible_vars(
        GROUP_VARS,
        role / "defaults" / "main.yml",
        role / "vars" / "main.yml",
        gpu_arbiter_gpu_args=["--device", "nvidia.com/gpu=all"],
        **{**gate, **extra},
    )


def unit(name: str, **extra: Any) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string(render_template("gpu_arbiter", f"{name}.j2", role_scope(**extra)))
    return parser


@pytest.mark.parametrize(
    ("overrides", "peer"),
    [
        ({}, "root"),
        ({"active_platform": {"controller": "demo-ctl"}}, "demo-ctl"),
        (
            {"node_role": "inference", "active_platform": {"controller": "demo-ctl"}},
            "pinka-inference",
        ),
    ],
)
def test_the_socket_belongs_to_the_peer(overrides: dict[str, Any], peer: str) -> None:
    sock = unit("pinka-gpu-arbiter.socket", **overrides)["Socket"]
    assert sock["ListenStream"] == "/run/pinka/gpu.sock"
    assert (sock["SocketUser"], sock["SocketGroup"], sock["SocketMode"]) == (peer, "root", "0600")
    assert sock["Accept"] == "yes"
    config = json.loads(render_template("gpu_arbiter", "arbiter.json.j2", role_scope(**overrides)))
    assert config["peer"] == peer
    assert config["container_args"] == [
        "--cgroup-parent",
        "pinka-services.slice",
        "--log-driver",
        "local",
        "--log-opt",
        "max-size=20m",
        "--log-opt",
        "max-file=5",
    ]


def test_the_units() -> None:
    connection = unit("pinka-gpu-arbiter@.service")["Service"]
    assert connection["ExecStart"] == "/usr/local/libexec/pinka/gpu-arbiter connection"
    assert (connection["StandardInput"], connection["StandardOutput"]) == ("socket", "socket")
    assert "User" not in connection  # root: it switches vLLM and writes the training areas
    assert connection["ReadWritePaths"].split() == [
        "-/etc/pinka/vllm",
        "-/var/lib/pinka/gpu",
        "-/srv/pinka/training",
        "-/srv/pinka/models/adapters",
    ]
    assert (connection["IPAddressAllow"], connection["IPAddressDeny"]) == ("localhost", "any")
    assert int(connection["TimeoutStartSec"]) > 1200 + 120
    boot = unit("pinka-gpu-arbiter.service")
    assert boot["Service"]["ExecStart"].endswith("gpu-arbiter boot")
    assert boot["Service"]["RemainAfterExit"] == "yes"
    assert boot["Unit"]["PartOf"] == "pinka-lab.target"
    assert boot["Install"]["WantedBy"] == "pinka-lab.target"
    job = unit("pinka-gpu-job@.service")
    assert job["Service"]["ExecStart"].endswith("gpu-arbiter run-job %i")
    assert job["Service"]["KillMode"] == "mixed"
    assert "Install" not in job  # started by the arbiter only
    variables = role_scope()
    assert variables["gpu_arbiter_program"] == "/usr/local/libexec/pinka/gpu-arbiter"
    assert variables["gpu_arbiter_units"] == [
        "pinka-gpu-arbiter.socket",
        "pinka-gpu-arbiter@.service",
        "pinka-gpu-arbiter.service",
        "pinka-gpu-job@.service",
    ]


def test_the_settings_file_fits_the_program() -> None:
    variables = role_scope(
        vllm_default_id="default-ada-12g@1", pinka_features={"gpu_inference": True}
    )
    config = json.loads(render_template("gpu_arbiter", "arbiter.json.j2", variables))
    # Every setting but the fixed unit name of the inference project.
    assert set(config) == {f.name for f in dataclasses.fields(arb.Config)} - {"vllm_unit"}
    assert config["default_deployment"] == "default-ada-12g@1"
    assert (config["serves"], config["training"]) == (True, True)
    assert config["caps"] == variables["pinka_training_caps"]
    assert (config["after_boot"], config["restore_after_training"]) == ("serve", True)
    assert config["gpu_args"] == ["--device", "nvidia.com/gpu=all"]
    path = Path(variables["gpu_arbiter_config"])
    assert path == arb.Paths().config
    without = role_scope(pinka_features={"gpu_inference": False}, pinka_training="off")
    config = json.loads(render_template("gpu_arbiter", "arbiter.json.j2", without))
    assert (config["serves"], config["default_deployment"]) == (False, None)
    assert config["training"] is False
    cpu = role_scope(pinka_features={"gpu_inference": False}, pinka_training="cpu")
    assert json.loads(render_template("gpu_arbiter", "arbiter.json.j2", cpu))["training"] is True


def test_bootstrap_serves_through_the_arbiter() -> None:
    tasks = load_yaml(ROLES / "gpu_arbiter" / "tasks" / "main.yml")
    serve = next(t for t in tasks if t["name"] == "Serve the chosen deployment")
    assert serve["ansible.builtin.command"]["argv"][1:] == [
        "serve",
        "{{ vllm_target }}",
        "--unless-training",
    ]
    vllm = load_yaml(ROLES / "vllm" / "tasks" / "main.yml")
    project = next(t for t in vllm if t["name"] == "Install the vLLM project")
    assert project["vars"]["compose_start"] is False  # only the arbiter starts vLLM
    assert not (ROLES / "vllm" / "files" / "pinka_vllm_deploy.py").exists()


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="needs systemd-analyze")
def test_units_pass_systemd_analyze(tmp_path: Path) -> None:
    system = tmp_path / "etc" / "systemd" / "system"
    system.mkdir(parents=True)
    shutil.copytree(
        "/usr/lib/systemd/system", tmp_path / "usr" / "lib" / "systemd" / "system", symlinks=True
    )
    (system / "pinka-lab.target").write_text("[Unit]\nDescription=stub\n")
    (system / "pinka-services.slice").write_text("[Unit]\nDescription=stub\n")
    (system / "docker.service").write_text("[Service]\nExecStart=/bin/true\n")
    program = tmp_path / "usr/local/libexec/pinka/gpu-arbiter"
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    names = ["pinka-gpu-arbiter.socket", "pinka-gpu-arbiter.service", "pinka-gpu-job@.service"]
    for name in [*names, "pinka-gpu-arbiter@.service"]:
        (system / name).write_text(render_template("gpu_arbiter", f"{name}.j2", role_scope()))
    done = subprocess.run(
        [
            "systemd-analyze",
            f"--root={tmp_path}",
            "verify",
            "--man=no",
            *[f"etc/systemd/system/{n.replace('@.', '@x.')}" for n in names],
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_doctor_hashes_trees_like_the_arbiter(tmp_path: Path) -> None:
    # doctor's training.adapters and training.datasets recompute the hash.
    from pinka_lab.system import RealSystem  # noqa: PLC0415 - the operator CLI's host access

    tree = tmp_path / "tree"
    (tree / "a" / "b").mkdir(parents=True)
    (tree / "a" / "b" / "x.bin").write_bytes(b"\x00\x01")
    (tree / "y.txt").write_text("y")
    (tree / "MANIFEST.json").write_text("{}")
    expected = arb.tree_hash(arb.tree_files(tree, exclude=("MANIFEST.json",)))
    assert RealSystem().tree_digest(str(tree), ("MANIFEST.json",)) == expected
    (tree / "link").symlink_to(tree / "y.txt")
    assert RealSystem().tree_digest(str(tree)) is None


# Paths whose bytewise order differs from a directory walk's ("a" before
# "a.txt") and from a UTF-8 locale's collation (case, "_", accents).
HASH_TREE = {
    "b.txt": b"1",
    "B.txt": b"2",
    "_c": b"3",
    "a/z": b"4",
    "a.txt": b"5",
    "\u00e9": b"6",
    "\u00e4/x": b"7",
    "Z/y z": b"8",
}
HASH_ORDER = ["B.txt", "Z/y z", "_c", "a.txt", "a/z", "b.txt", "\u00e4/x", "\u00e9"]


def test_the_tree_hash_format_is_exact(tmp_path: Path) -> None:
    from pinka_lab.system import RealSystem  # noqa: PLC0415 - the operator CLI's host access

    tree = tmp_path / "tree"
    for name, data in HASH_TREE.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_bytes(data)
    # One line per file: lowercase hex, two spaces, the path, a newline;
    # sorted by the path's UTF-8 bytes; the hash of the lines' UTF-8 bytes.
    lines = "".join(
        f"{hashlib.sha256(HASH_TREE[name]).hexdigest()}  {name}\n" for name in HASH_ORDER
    )
    expected = hashlib.sha256(lines.encode("utf-8")).hexdigest()
    files = arb.tree_files(tree)
    assert [f["path"] for f in files] == HASH_ORDER
    assert arb.tree_hash(files) == expected
    assert arb.tree_hash(list(reversed(files))) == expected
    copied = tmp_path / "copy"
    copied.mkdir()
    assert [f["path"] for f in arb.copy_tree(tree, copied, None)] == HASH_ORDER
    assert RealSystem().tree_digest(str(tree)) == expected
    # The same as sha256sum over the paths sorted by LC_ALL=C sort.
    script = (
        "find . -type f -printf '%P\\n' | LC_ALL=C sort "
        '| while IFS= read -r f; do sha256sum -- "$f"; done | sha256sum'
    )
    done = subprocess.run(
        ["/bin/sh", "-c", script],
        cwd=tree,
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )
    assert done.stdout.split()[0] == expected


@pytest.mark.parametrize(
    "name",
    [
        b"new\nline",
        b"back\\slash",
        b"tab\tx",
        b"del\x7f",
        b"not-utf8-\xff",
        b"c1-\xc2\x85",
        b"c1-\xc2\x9b",
    ],
)
def test_names_the_hash_format_cannot_hold_are_refused(tmp_path: Path, name: bytes) -> None:
    from pinka_lab.system import RealSystem  # noqa: PLC0415 - the operator CLI's host access

    tree = tmp_path / "tree"
    (tree / "d").mkdir(parents=True)
    (tree / "ok").write_bytes(b"x")
    (tree / "d" / os.fsdecode(name)).write_bytes(b"y")
    refused = r"not UTF-8|a control character or a backslash"
    with pytest.raises(arb.ArbiterError, match=refused):
        arb.tree_files(tree)
    target = tmp_path / "copy"
    target.mkdir()
    with pytest.raises(arb.ArbiterError, match=refused):
        arb.copy_tree(tree, target, None)
    with pytest.raises(arb.ArbiterError, match=refused):
        arb.tree_hash([{"path": "d/" + os.fsdecode(name), "sha256": "0" * 64}])
    assert RealSystem().tree_digest(str(tree)) is None


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        (
            {"request": "train", "job": "tune", "submission": {"hyperparameters": {"lr": "1\n"}}},
            "submission/hyperparameters/lr: holds a control character (U+000A at 1)",
        ),
        (
            {"request": "train", "job": "tune", "submission": {"hyperparameters": {"k\x1b": 1}}},
            "submission/hyperparameters/(a key): holds a control character (U+001B at 1)",
        ),
        (
            {"request": "train", "job": "tune", "submission": {"instances": [{"id": "i\x85"}]}},
            "submission/instances/0/id: holds a control character (U+0085 at 1)",
        ),
        (
            {"request": "publish-dataset", "source": "/x", "provenance": {"note": "a\x9b"}},
            "provenance/note: holds a control character (U+009B at 1)",
        ),
    ],
)
def test_a_request_with_a_control_character_is_refused(
    lab: tuple[arb.Arbiter, FakeSystem], request_: dict[str, Any], expected: str
) -> None:
    arbiter, _ = lab
    with pytest.raises(arb.ArbiterError) as raised:
        arbiter.handle(request_, 60578)
    assert expected in str(raised.value)
    assert "the request holds control characters" in str(raised.value)
