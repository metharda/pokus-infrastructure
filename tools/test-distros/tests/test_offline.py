"""The images stage's offline build check: the guest helper's part and the comparison."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from pinka_test_distros import guest, offline

INFRA = Path(__file__).resolve().parents[3]
IMAGE = "a" * 64
BASE = '{"name": "ubuntu-24.04"}'
INSTANCE = guest.OFFLINE_INSTANCE


class Host:
    """Root's incus CLI on a lab host whose build-offline profile has no network device.

    Args:
        images: Fingerprints in the image store before the check.
        devices: The devices Incus expands for the instance.
        interfaces: What ``ls -1 /sys/class/net`` prints inside it.
        fail: Commands that fail (their first argument, or ``"image <verb>"``).
        stays: What a removal leaves (``"instance"``, ``"image"``).
        no_list: Listings that give nothing (``"images"``, ``"instances"``).
    """

    def __init__(
        self,
        *,
        images: Sequence[str] = (),
        devices: dict[str, Any] | None = None,
        interfaces: str = "lo\n",
        fail: Sequence[str] = (),
        stays: Sequence[str] = (),
        no_list: Sequence[str] = (),
    ) -> None:
        self.images = set(images)
        self.instances: set[str] = set()
        self.devices = {"root": {"type": "disk", "path": "/", "pool": "pinka-targets"}}
        if devices is not None:
            self.devices = devices
        self.interfaces = interfaces
        self.fail = set(fail)
        self.stays = set(stays)
        self.no_list = set(no_list)
        self.calls: list[list[str]] = []
        self.fetched = 0

    def run(self, argv: Sequence[str], conf: Path | None) -> subprocess.CompletedProcess[str]:
        assert conf is None  # always root
        argv = list(argv)
        self.calls.append(argv)
        key = " ".join(argv[:2]) if argv[0] == "image" else argv[0]
        if key in self.fail:
            return subprocess.CompletedProcess(argv, 1, "", f"Error: {key} failed")
        handlers = {
            "image list": self._images,
            "image import": self._import,
            "image delete": self._delete_image,
            "launch": self._launch,
            "list": self._instances,
            "query": self._query,
            "exec": self._exec,
            "delete": self._delete,
        }
        return handlers[key](argv)

    def _done(self, argv: list[str], out: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, out, "")

    def _no_list(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "Error: no list")

    def _images(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        if "images" in self.no_list:
            return self._no_list(argv)
        return self._done(argv, json.dumps([{"fingerprint": f} for f in sorted(self.images)]))

    def fetch(self, directory: Path, base: str, image: str) -> subprocess.CompletedProcess[str]:
        assert directory.is_dir() and (base, image) == (BASE, IMAGE)
        self.fetched += 1
        if "fetch" in self.fail:
            return subprocess.CompletedProcess([], 1, '{"ok": false, "error": "HTTP 404"}\n', "")
        files = [f"meta-{image}.tar", f"{image}.squashfs"]
        return subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "files": files}), "")

    def _import(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        meta, root, *rest = argv[2:]
        assert Path(meta).name == f"meta-{IMAGE}.tar" and Path(root).name == f"{IMAGE}.squashfs"
        assert Path(meta).is_absolute() and rest == ["--project", "default"]
        self.images.add(IMAGE)
        return self._done(argv)

    def _delete_image(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        if "image" not in self.stays:
            self.images.discard(argv[2])
        return self._done(argv)

    def _launch(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        assert argv[argv.index("--project") + 1] == "build"
        # --profile names the only profile the instance gets.
        assert argv.count("--profile") == 1
        assert argv[argv.index("--profile") + 1] == "build-offline"
        assert "--network" not in argv and "--no-profiles" not in argv
        self.instances.add(argv[2])
        return self._done(argv)

    def _instances(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        if "instances" in self.no_list:
            return self._no_list(argv)
        return self._done(argv, json.dumps([{"name": n} for n in sorted(self.instances)]))

    def _query(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        assert argv[1] == f"/1.0/instances/{INSTANCE}?project=build"
        return self._done(argv, json.dumps({"name": INSTANCE, "expanded_devices": self.devices}))

    def _exec(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        assert argv[argv.index("--") + 1 :] == ["ls", "-1", "/sys/class/net"]
        return self._done(argv, self.interfaces)

    def _delete(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        if "instance" not in self.stays:
            self.instances.discard(argv[2])
        return self._done(argv)


def check(host: Host) -> dict[str, Any]:
    return guest.build_offline(IMAGE, BASE, run=host.run, slow=host.run, fetch=host.fetch)


def test_an_instance_with_only_lo_and_nothing_left() -> None:
    host = Host()
    report = check(host)
    assert offline.compare(report) == []
    assert report["devices"] == {"root": "disk"}
    assert report["interfaces"] == ["lo"]
    assert report["left"] == []
    assert [s["name"] for s in report["steps"]] == [
        "fetch the base image",
        "import the base image",
        f"launch {INSTANCE} with only build-offline",
        "read its expanded devices",
        "list its interfaces",
        f"delete {INSTANCE}",
        "delete the base image",
    ]
    assert host.fetched == 1
    assert not host.images and not host.instances


def test_an_image_already_there_is_neither_fetched_nor_deleted() -> None:
    host = Host(images=[IMAGE])
    report = check(host)
    assert offline.compare(report) == []
    assert not any(c[:2] in (["image", "import"], ["image", "delete"]) for c in host.calls)
    assert host.fetched == 0
    assert host.images == {IMAGE}


def test_an_image_store_that_gives_no_list_is_never_written() -> None:
    host = Host(no_list=["images"])
    report = check(host)
    assert not any(c[:2] in (["image", "import"], ["image", "delete"]) for c in host.calls)
    assert host.fetched == 0
    assert "step failed: list the images (exit 1: no list)" in offline.compare(report)


def test_a_network_device_or_interface_fails_the_check() -> None:
    nic = {"type": "nic", "network": "pinka-build0"}
    host = Host(devices={"root": {"type": "disk"}, "eth0": nic}, interfaces="eth0\nlo\n")
    assert offline.compare(check(host)) == [
        "the instance's devices are eth0 (nic), root (disk), not only its root disk",
        "the instance's interfaces are ['eth0', 'lo'], not only lo",
    ]


def test_a_nic_of_type_none_is_a_device_too() -> None:
    # Not an override of eth0 with type none: the profile has no such device.
    host = Host(devices={"root": {"type": "disk"}, "eth0": {"type": "none"}})
    problems = offline.compare(check(host))
    assert problems == [
        "the instance's devices are eth0 (none), root (disk), not only its root disk"
    ]


def test_an_instance_without_its_root_disk_fails_the_check() -> None:
    report = check(Host(devices={}))
    assert offline.compare(report) == ["the instance's devices are none, not only its root disk"]


def test_a_failed_launch_reads_nothing_and_still_cleans_up() -> None:
    host = Host(fail=["launch"])
    report = check(host)
    assert (report["devices"], report["interfaces"]) == (None, None)
    assert offline.compare(report) == [
        f"step failed: launch {INSTANCE} with only build-offline (exit 1: Error: launch failed)",
        "the instance's devices were not read",
        "the instance's interfaces were not read",
    ]
    assert not any(c[0] in ("query", "exec") for c in host.calls)
    assert ["image", "delete", IMAGE, "--project", "default"] in host.calls
    assert not host.images


def test_a_base_image_that_cannot_be_fetched_is_named() -> None:
    host = Host(fail=["fetch"])
    report = check(host)
    assert 'step failed: fetch the base image (exit 1: {"ok": false, "error": "HTTP 404"})' in (
        offline.compare(report)
    )
    assert not any(c[:2] == ["image", "import"] for c in host.calls)


def test_the_base_is_fetched_with_the_images_roles_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    def run(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(subprocess, "run", run)
    guest.fetch_base(tmp_path, BASE, IMAGE)
    arguments = ["fetch", "--dir", str(tmp_path), "--fingerprint", IMAGE, "--base", BASE]
    assert seen == [[guest.IMAGE_FILES, *arguments]]
    role = (INFRA / "ansible" / "roles" / "images" / "vars" / "main.yml").read_text()
    assert yaml.safe_load(role)["images_files_helper"] == guest.IMAGE_FILES


def test_an_instance_the_launch_left_is_deleted() -> None:
    host = Host(fail=["launch"])
    host.instances.add(INSTANCE)  # created, then failed to start
    check(host)
    assert ["delete", "--force", INSTANCE, "--project", "build"] in host.calls
    assert not host.instances


def test_without_an_instance_list_the_instance_is_deleted_anyway() -> None:
    host = Host(no_list=["instances"])
    report = check(host)
    assert ["delete", "--force", INSTANCE, "--project", "build"] in host.calls
    assert report["left"] == ["the instances (no list)"]


def test_what_could_not_be_removed_is_left_behind() -> None:
    report = check(Host(stays=["instance", "image"]))
    assert report["left"] == [f"image {IMAGE[:12]}", f"instance {INSTANCE}"]
    assert offline.compare(report) == [f"left behind: image {IMAGE[:12]}, instance {INSTANCE}"]


def test_an_answer_that_is_not_an_instance_is_not_read() -> None:
    for out in ("not json", "[]", json.dumps({"expanded_devices": []})):
        done = subprocess.CompletedProcess(["query"], 0, out, "")
        assert guest._expanded_devices(done) is None, out
    assert guest._expanded_devices(None) is None
    assert guest._expanded_devices(subprocess.CompletedProcess(["query"], 1, "{}", "")) is None


def test_cleanup_runs_after_an_error() -> None:
    host = Host()

    def broken(argv: Sequence[str], conf: Path | None) -> subprocess.CompletedProcess[str]:
        if argv[0] == "exec":
            raise subprocess.TimeoutExpired(list(argv), 30)
        return host.run(argv, conf)

    report = guest.build_offline(IMAGE, BASE, run=broken, slow=broken, fetch=host.fetch)
    step = next(s for s in report["steps"] if s["name"] == "list its interfaces")
    assert step["rc"] == -1
    assert report["left"] == []


def test_the_build_offline_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[tuple[str, str]] = []

    def fake(image: str, base: str) -> dict[str, Any]:
        seen.append((image, base))
        return {"left": []}

    monkeypatch.setattr(guest, "build_offline", fake)
    assert guest.main(["build-offline", "--image", IMAGE, "--base", BASE]) == 0
    assert seen == [(IMAGE, BASE)]
    assert json.loads(capsys.readouterr().out) == {"ok": True, "left": []}


def test_the_check_uses_the_incus_roles_profile() -> None:
    # The profile the check launches with is the incus role's, in build, with
    # the build profile's root disk and no network device.
    text = (INFRA / "incus" / "profiles" / "build-offline.yaml.j2").read_text(encoding="utf-8")
    profile = yaml.safe_load(text)
    assert (profile["name"], profile["project"]) == (guest.OFFLINE_PROFILE, guest.OFFLINE_PROJECT)
    assert {name: d["type"] for name, d in profile["devices"].items()} == offline.DEVICES


def test_the_check_ends_within_the_stage() -> None:
    # The fetch, the import and the launch with the long limit, every other call
    # (at most 8: a listing, the query, the exec, two removals, two listings and
    # the first image listing) with the short one.
    host = Host()
    check(host)
    long_calls = [c for c in host.calls if c[0] == "launch" or c[:2] == ["image", "import"]]
    others = len(host.calls) - len(long_calls)
    assert len(long_calls) == 2
    assert others < 10
    budget = 3 * guest.LONG_TIMEOUT + 10 * guest.CALL_TIMEOUT
    assert budget < offline.STAGE_TIMEOUT
