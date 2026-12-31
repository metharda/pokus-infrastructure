"""Tests of the distribution test harness, against a fake ``incus``."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from pinka_test_distros import (
    aliases,
    checkmode,
    cli,
    harness,
    imagestore,
    isolation,
    preexisting,
    refplat,
    results,
    snapshot,
    targets,
)
from pinka_test_distros import sandbox as sandbox_mod
from pinka_test_distros.incus import Incus, Result

from pinka_installer import answers as answers_mod
from pinka_installer import hostvars
from pinka_installer import plan as plan_mod
from pinka_platform import contract as contract_mod
from pinka_platform import render
from pinka_preflight import requirements
from pinka_preflight.detect.os_release import OsRelease
from pinka_preflight.fs import FileSystem
from pinka_preflight.matrix import load_matrix, match_os
from pinka_preflight.runner import FixtureRunner

INFRA = Path(__file__).resolve().parents[3]
AUTHKEY = "placeholder-auth-key-for-tests"
GOOD_LOG = "PLAY RECAP *****\nlocalhost : ok=500 changed=0 unreachable=0 failed=0 skipped=9\n"
CONTRACT = contract_mod.load()
ADAPTER = "c" * 64
RENAMED_COMMIT = "1" * 40
PORTS = yaml.safe_load((INFRA / "ansible" / "group_vars" / "all" / "main.yml").read_text())[
    "pinka_default_ports"
]


def endpoints_text(name: str) -> str:
    """The endpoints.toml infra renders for the reference platform under a name."""
    data = {**refplat.manifest(), "name": name}
    facts = render.LabFacts(machine_name="ptd", lab_mode="staging", node_role="full", ports=PORTS)
    return render.endpoints_toml(render.endpoints(data, facts))


def target_file() -> targets.TargetFile:
    return targets.load(INFRA / "tests" / "distros" / "targets.yml")


# --- the targets ----------------------------------------------------------------------------------


def test_every_supported_and_tested_release_has_a_target() -> None:
    matrix = load_matrix()
    covered = set()
    for t in target_file().targets:
        rule = match_os(matrix, OsRelease(id=t.os_id, version_id=t.version_id))
        assert rule["tier"] in ("supported", "tested"), (t.id, rule["tier"])
        covered.add(json.dumps(rule["match"], sort_keys=True))
    for rule in matrix["os"]:
        if rule["tier"] in ("supported", "tested"):
            assert json.dumps(rule["match"], sort_keys=True) in covered, rule["match"]


def test_variants() -> None:
    all_targets = target_file().targets
    assert {t.firewall for t in all_targets} == set(targets.FIREWALLS)
    enforcing = {t.os_id for t in all_targets if t.selinux == "enforcing"}
    assert enforcing == {"fedora", "almalinux"}
    for t in all_targets:
        name = f"{t.vm_name_stem}-abcdef"
        assert len(name) <= 63, t.id
        assert name.replace("-", "").isalnum(), t.id


def test_targets_file_is_checked(tmp_path: Path) -> None:
    path = tmp_path / "targets.yml"
    good = {
        "id": "x-1",
        "image": "a/b",
        "arches": ["x86_64"],
        "os": {"id": "ubuntu"},
        "firewall": "ufw",
    }
    defaults = {"remote": "images", "cpus": 2, "memory": "4GiB", "disk": "20GiB"}
    verified = {"verified_on": "2026-12-03", "source": "https://example.com/images.json"}
    doc: dict[str, Any] = {
        "schema_version": 1,
        "image_aliases": verified,
        "defaults": defaults,
        "targets": [good],
    }
    path.write_text(yaml.safe_dump(doc))
    loaded = targets.load(path)
    assert loaded.unverified is None
    assert (loaded.verified_on, loaded.source) == ("2026-12-03", "https://example.com/images.json")
    assert loaded.targets[0].image_ref == "images:a/b"
    assert loaded.targets[0].arches == ("x86_64",)
    with pytest.raises(targets.TargetError, match="unknown"):
        loaded.select(["nope"])
    # Unverified: no image_aliases, or a verify note.
    path.write_text(yaml.safe_dump({k: v for k, v in doc.items() if k != "image_aliases"}))
    assert "not verified" in str(targets.load(path).unverified)
    path.write_text(yaml.safe_dump({**doc, "verify": "the aliases are not checked yet"}))
    assert targets.load(path).unverified == "the aliases are not checked yet"
    for aliases_bad in (
        {"verified_on": "2026-12-03"},
        {"source": "https://example.com/images.json"},
        {**verified, "verified_on": None},
        {**verified, "verified_on": "2026-W49-4"},  # a date, but not YYYY-MM-DD
        {**verified, "verified_on": "20261203"},
        "2026-12-03",
    ):
        path.write_text(yaml.safe_dump({**doc, "image_aliases": aliases_bad}))
        with pytest.raises(targets.TargetError, match="image_aliases needs"):
            targets.load(path)
    # A date YAML reads as a date is refused too: it must be quoted.
    path.write_text(
        yaml.safe_dump({**doc, "image_aliases": {}}).replace(
            "image_aliases: {}",
            "image_aliases: {verified_on: 2026-12-03, source: https://example.com/i.json}",
        )
    )
    with pytest.raises(targets.TargetError, match="image_aliases needs"):
        targets.load(path)
    # No arches is a target with no VM image anywhere.
    path.write_text(yaml.safe_dump({**doc, "targets": [{**good, "arches": []}]}))
    assert targets.load(path).targets[0].arches == ()
    for bad in (
        {**good, "firewall": "iptables"},
        {**good, "os": {"id": "gentoo"}},
        {**good, "preexisting": ["lxd"]},
        {**good, "os": {"id": "fedora"}, "preexisting": ["docker"]},
        {k: v for k, v in good.items() if k != "arches"},
        {**good, "arches": "x86_64"},
        {**good, "arches": ["amd64"]},
        {**good, "arches": ["x86_64", "x86_64"]},
    ):
        path.write_text(yaml.safe_dump({**doc, "targets": [bad]}))
        with pytest.raises(targets.TargetError, match="invalid"):
            targets.load(path)
    path.write_text(yaml.safe_dump({**doc, "targets": [good, good]}))
    with pytest.raises(targets.TargetError, match="duplicate"):
        targets.load(path)


def image_index(products: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A simplestreams index of the image remote with these products."""
    return {"format": "products:1.0", "products": products}


def product(alias: str, arch: str, *versions: tuple[str, list[str]]) -> dict[str, Any]:
    """One product: its aliases, its architecture and each version's file types."""
    return {
        "aliases": alias,
        "arch": arch,
        "versions": {
            name: {"items": {f"f{n}": {"ftype": f} for n, f in enumerate(ftypes)}}
            for name, ftypes in versions
        },
    }


def index_of(file: targets.TargetFile) -> dict[str, Any]:
    """The index the targets file's arches describe."""
    products = {}
    for t in file.targets:
        for arch in t.arches:
            vm = ("20261203_00:00", ["incus.tar.xz", aliases.VM_IMAGE])
            products[f"{t.image}:{arch}"] = product(f"{t.image},other", targets.ARCHES[arch], vm)
    return image_index(products)


def test_the_architectures_with_a_vm_image_under_an_alias() -> None:
    index = image_index(
        {
            "a": product(
                "debian/13/cloud, debian/trixie/cloud", "amd64", ("1", [aliases.VM_IMAGE])
            ),
            "b": product("debian/13/cloud", "arm64", ("1", ["incus.tar.xz", aliases.VM_IMAGE])),
            # An architecture the harness does not run on.
            "c": product("debian/13/cloud", "riscv64", ("1", [aliases.VM_IMAGE])),
            # A container image only: no VM.
            "d": product("alma/9/cloud", "amd64", ("1", ["squashfs"])),
            # Only the latest version counts: a release whose VM images the
            # remote no longer builds counts as having none.
            "e": product(
                "leap/15.6/cloud",
                "amd64",
                ("20261201_00:00", [aliases.VM_IMAGE]),
                ("20261202_00:00", ["squashfs"]),
            ),
            "f": product("leap/15.6/cloud", "arm64"),
        }
    )
    assert aliases.vm_arches(index, "debian/13/cloud") == {"x86_64", "aarch64"}
    assert aliases.vm_arches(index, "debian/trixie/cloud") == {"x86_64"}
    assert aliases.vm_arches(index, "debian/13") == set()  # an alias is matched whole
    assert aliases.vm_arches(index, "alma/9/cloud") == set()
    assert aliases.vm_arches(index, "leap/15.6/cloud") == set()
    assert aliases.vm_arches({}, "debian/13/cloud") == set()


def test_each_targets_arches_against_the_index(tmp_path: Path) -> None:
    file = target_file()
    index = index_of(file)
    assert aliases.differences(file, {"images": index}) == []
    del index["products"]["debian/13/cloud:aarch64"]
    index["products"]["almalinux/9/cloud:aarch64"] = product(
        "almalinux/9/cloud", "arm64", ("1", [aliases.VM_IMAGE])
    )
    assert aliases.differences(file, {"images": index}) == [
        "debian-13: images:debian/13/cloud has VM images for x86_64; arches says x86_64, aarch64",
        "almalinux-9: images:almalinux/9/cloud has VM images for aarch64, x86_64;"
        " arches says x86_64",
    ]
    assert aliases.differences(file, {}) == [
        f"{t.id}: no index for the remote images" for t in file.targets
    ]


def test_cli_images(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    index = index_of(target_file())
    saved = tmp_path / "images.json"
    saved.write_text(json.dumps(index), encoding="utf-8")
    assert run_cli(["images", "--index", str(saved)]) == 0
    out = capsys.readouterr().out
    assert f"recorded as verified on {target_file().verified_on}" in out
    del index["products"]["ubuntu/24.04/cloud:x86_64"]
    saved.write_text(json.dumps(index), encoding="utf-8")
    assert run_cli(["images", "--index", str(saved)]) == 1
    out = capsys.readouterr().out
    assert "ubuntu-24.04: images:ubuntu/24.04/cloud has VM images for aarch64;" in out
    assert "update arches in tests/distros/targets.yml" in out
    for bad in (
        "[]",
        "not json",
        "{}",
        '{"products": []}',
        '{"products": {"p": []}}',
        '{"products": {"p": {"versions": []}}}',
        '{"products": {"p": {"versions": {"1": {"items": []}}}}}',
        '{"products": {"p": {"versions": {"1": {"items": {"f": "disk-kvm.img"}}}}}}',
    ):
        saved.write_text(bad, encoding="utf-8")
        assert run_cli(["images", "--index", str(saved)]) == 2, bad
        assert "the image index cannot be read" in capsys.readouterr().err


def kept_section() -> str:
    """What docs/how-to/uninstall.md lists as kept, its whitespace folded."""
    page = (INFRA / "docs" / "how-to" / "uninstall.md").read_text(encoding="utf-8")
    start = page.index("Uninstall keeps everything the record lists as there before pinka")
    end = page.index("While packages are removed", start)
    return " ".join(page[start:end].split())


def unlisted(kept: Sequence[snapshot.Kept], listed: dict[str, str], section: str) -> list[str]:
    """What the kept section of the page does not list."""
    spans = re.findall(r"`([^`]+)`", section)
    out = [name for name, text in listed.items() if text not in section]
    for entry in kept:
        path = re.fullmatch(r"`([^`]+)`", entry.listed)
        # A file's listed text is a code span with a path the pattern
        # matches; the page's placeholders stand for a name.
        shown = entry.section != "files" or bool(
            path and path[1] in spans and re.search(entry.pattern, re.sub(r"<[^>]+>", "x", path[1]))
        )
        if entry.listed not in section or not shown:
            out.append(entry.pattern)
    return out


def test_the_uninstall_page_lists_everything_the_snapshot_comparison_keeps() -> None:
    # Every difference the uninstall lane excuses is one the page tells the
    # operator about; a new entry in KEPT needs its row first.
    section = kept_section()
    assert unlisted(snapshot.KEPT, snapshot.LISTED, section) == []
    assert set(snapshot.LISTED) == {"system_account", "kept_account", "version_change"}
    # The check fails on an entry the page does not list, on a listed text
    # that is not the entry's path, and on a missing exception.
    new = snapshot.Kept("files", r"^/opt/pinka(/|$)", "a test", "`/opt/pinka`")
    elsewhere = snapshot.Kept("files", r"^/opt/pinka(/|$)", "a test", "`/srv/pinka/backups/`")
    words = snapshot.Kept("files", r"^/opt/pinka(/|$)", "a test", "The logs")
    for entry in (new, elsewhere, words):
        assert unlisted([*snapshot.KEPT, entry], snapshot.LISTED, section) == [entry.pattern]
    missing = {**snapshot.LISTED, "other": "an exception the page does not name"}
    assert unlisted(snapshot.KEPT, missing, section) == ["other"]
    # Each entry has a text of its own, so no two share one row.
    texts = [k.listed for k in snapshot.KEPT] + list(snapshot.LISTED.values())
    assert len(set(texts)) == len(texts)
    # No kept file pattern excuses what uninstall removes.
    for gone in ("/etc/pinka", "/opt/pinka", "/var/lib/pinka/install-record.json", "/srv"):
        assert not any(k.matches("files", gone) for k in snapshot.KEPT), gone


def test_answers_template() -> None:
    template = INFRA / "tests" / "answers" / "ci.yml"
    data = yaml.safe_load(template.read_text())
    assert data["machine"]["lab_mode"] == "staging"  # test VMs never join a production lab
    assert data["gpu"]["default_model"] == "none"
    rendered = yaml.safe_load(harness.render_answers(template, "ptd-debian-13-abcdef"))
    assert rendered["machine"]["name"] == "ptd-debian-13-abcdef"
    assert rendered["backups"] == data["backups"]


def test_changed_tasks() -> None:
    assert harness.changed_tasks(GOOD_LOG) == 0
    two = GOOD_LOG + "PLAY RECAP\nlocalhost : ok=3 changed=2 unreachable=0 failed=0\n"
    assert harness.changed_tasks(two) == 2
    assert harness.changed_tasks("no recap here") is None


# --- the pipeline ---------------------------------------------------------------------------------


# The access guard as nft lists it on a ufw or firewalld lane.
GUARD = (
    "table inet pinka_access_guard {\n\tchain input {\n"
    '\t\tiifname != { "lo", "tailscale0" } ct state new tcp dport 8080 drop\n\t}\n}\n'
)


# A host's snapshot (pinka_test_distros.snapshot), by section.
SNAPSHOT: dict[str, list[str]] = {
    "packages": [
        "bash 5.2",
        "containerd 1.7.28",
        "docker-buildx 0.14.1",
        "docker-compose-v2 2.27.1",
        "docker.io 26.1.3-0ubuntu1",
        "runc 1.3.0",
        "tailscale 1.104.1",
    ],
    "holds": [],
    "repositories": ["/etc/apt/sources.list.d/ubuntu.sources"],
    "users": ["root:0:/root:/bin/bash", "ubuntu:1000:/home/ubuntu:/bin/bash"],
    "groups": ["root:0:", "docker:990:"],
    "units": ["ssh.service enabled"],
    "nftables": [],
    "listening": ["tcp 0.0.0.0:22", "udp 0.0.0.0:41641"],
    "files": ["/etc/ssh/sshd_config"],
    "config_left": [],
    "settings": ["net.ipv4.ip_forward = 0"],
    "tailscale": [
        "state Running",
        "node n1 ptd-ubuntu-24-04-preexisting-abcdef-owner",
        "tags tag:pinka-qa,tag:pinka-qa-owner",
    ],
    "docker": [f"container {preexisting.WORKLOAD} python"],
}
UNINSTALL_REPORT = "/var/log/pinka-uninstall/20260101T120000Z.json"
# Uninstall's note of what it kept with the lab's data.
KEPT_NOTE: dict[str, Any] = {
    "lab_root": "/srv/pinka",
    "lock": {"shell": "/usr/sbin/nologin", "expire": "1"},
    "accounts": [
        {"name": "pinka-postgres", "uid": "981", "gid": "975", "shell": "/usr/sbin/nologin"},
        {"name": "researcher1", "uid": "1001", "gid": "1001", "shell": "/bin/bash"},
    ],
    "groups": [
        {"name": "pinka-postgres", "gid": "975", "component": False},
        {"name": "pinka", "gid": "989", "component": False},
    ],
}


def snapshot_text(sections: dict[str, list[str]]) -> str:
    return "".join(
        f"{snapshot.MARK}{name}\n" + "".join(f"{x}\n" for x in lines)
        for name, lines in sections.items()
    )


def store_report(**changes: Any) -> dict[str, Any]:
    """The guest helper's image store report of a store that behaves."""
    steps = [{"name": n, "rc": 0, "output": ""} for n in imagestore.ALLOWED]
    steps += [{"name": n, "rc": 1, "output": f"Error: {e}"} for n, e in imagestore.REFUSED.items()]
    golden = [f"{imagestore.ALIAS}/1.0.0", f"{imagestore.ALIAS}/2.0.0"]
    key, value = imagestore.REWRITTEN
    properties = {"description": "pinka-test-images golden", key: value}
    return {
        "steps": steps,
        "aliases": [*golden, f"{imagestore.ALIAS}/1.0.1"],
        "golden": {"aliases": golden, "properties": properties},
        "left": [],
        "server_version": "6.0.7",
        **changes,
    }


def offline_report(**changes: Any) -> dict[str, Any]:
    """The guest helper's offline build report of an instance without a network."""
    return {
        "steps": [{"name": "launch ptd-build-offline with only build-offline", "rc": 0}],
        "devices": {"root": "disk"},
        "interfaces": ["lo"],
        "left": [],
        **changes,
    }


def sandbox_report(**changes: Any) -> dict[str, Any]:
    """The guest helper's sandbox report of two isolated targets."""
    controls = [
        {"name": n, "reached": True, "detail": "connected"}
        for n in (
            "the bridge host's ssh (10.0.0.1)",
            "the bridge host's ssh (10.0.1.1)",
            "lab host",
            "lan",
            "tailnet",
            "internet",
        )
    ]
    targets = {
        name: {
            "network": network,
            "bridge": bridge,
            "address": address,
            "outcomes": [
                {"name": c, "reached": c in sandbox_mod.ALLOWED, "detail": "x"}
                for c in sandbox_mod.CHECKS
            ],
        }
        for name, network, bridge, address in (
            ("ptd-sandbox-a", "r-aaaaaaaaaaaa", "10.0.0.1", "10.0.0.10"),
            ("ptd-sandbox-b", "r-bbbbbbbbbbbb", "10.0.1.1", "10.0.1.10"),
        )
    }
    return {
        "steps": [{"name": "launch", "rc": 0, "output": ""}],
        "networks": ["r-aaaaaaaaaaaa", "r-bbbbbbbbbbbb"],
        "targets": targets,
        "controls": controls,
        "egress": [
            {"name": "tried r-aaaaaaaaaaaa", "packets": 3},
            {"name": "tried r-bbbbbbbbbbbb", "packets": 3},
            {"name": "passed r-aaaaaaaaaaaa", "packets": 0},
            {"name": "passed r-bbbbbbbbbbbb", "packets": 0},
        ],
        "left": [],
        **changes,
    }


class FakeIncus:
    """Answers incus commands for one VM; ``exec`` answers come from ``scripts``."""

    def __init__(self, tmp: Path, **behaviour: Any) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.pushed: dict[str, tuple[str, str]] = {}
        self.tmp = tmp
        self.behaviour = {
            "launch": 0,
            "getenforce": "Enforcing",
            "setenforce": 0,
            "bootstrap": 1,
            "backend": "nftables",
            "second_log": GOOD_LOG,
            "doctor": 0,
            "agent_reached": [],
            "leak": None,
            "models": [refplat.STANDIN_MODEL],
            "transitions": ["suspended", "resumed", "ok"],
            "replaced": True,
            "infra_source": "package",
            "address": "10.170.0.23",
            "guard": GUARD,
            "tailnet_up": 0,
            "tailnet_ssh": 0,
            "tailnet_kept": 0,
            "tailnet_closed": 28,  # curl: timed out
            "before": SNAPSHOT,
            "after": SNAPSHOT,
            "uninstall": 0,
            "again": harness.NOTHING_LEFT,
            "report_items": [{"name": "/etc/pinka", "result": "removed", "reason": "pinka's path"}],
            "workload": 0,
            "egress": 0,
            "tailscale_now": SNAPSHOT["tailscale"],
            "kept_marked": ["/srv/pinka", "/var/lib/docker"],
            "kept_check": 0,
            "kept_note": json.dumps(KEPT_NOTE),
            "kept_locked": 0,
            "kept_backup": 0,
            "versions_now": SNAPSHOT["packages"][1:],
            "image_store": {},
            "build_offline": offline_report(),
            "sandbox": sandbox_report(),
            "engines_missing": "",
            **behaviour,
        }
        self.snapshots = 0
        self.uninstalls = 0
        self.infra_source = self.behaviour["infra_source"]
        self.runs = 0
        self.platform = "refplat"
        self.restarts = 0
        self.standins = 0

    def __call__(self, argv: Sequence[str], *, timeout: float | None = None) -> Result:
        args = tuple(argv)
        self.calls.append(args)
        rc, out = self.answer(args)
        return Result(args, rc, out, "" if rc == 0 else "simulated failure")

    def answer(self, args: tuple[str, ...]) -> tuple[int, str]:
        b = self.behaviour
        verb = args[1]
        if verb == "launch":
            return int(b["launch"]), ""
        if verb == "query":
            return 0, json.dumps({"config": {"volatile.base_image": "f" * 64}})
        if verb == "file" and args[2] == "push":
            local, dest = args[-2], args[-1]
            self.pushed[dest.split("/", 1)[1]] = (
                Path(local).read_text(),
                args[args.index("--mode") + 1],
            )
            return 0, ""
        if verb == "file" and args[2] == "pull":
            return self.pull(args[-2].split("/", 1)[1], Path(args[-1]))
        if verb == "exec":
            return self.exec(args[args.index("--") + 1 :])
        if verb == "restart":
            self.restarts += 1
        return 0, ""

    def pull(self, remote: str, local: Path) -> tuple[int, str]:
        if remote == "etc/pinka/bootstrap-state.json":
            local.write_text(
                json.dumps(
                    {
                        "log_file": f"/var/log/run-{self.runs}.log",
                        "result": "ok",
                        "infra_source": self.infra_source,
                    }
                )
            )
        elif remote.startswith("var/log/run-"):
            local.write_text(
                GOOD_LOG if remote.endswith("1.log") else str(self.behaviour["second_log"])
            )
        elif remote == "etc/pinka/host-profile.json":
            local.write_text(json.dumps({"firewall": {"backend": self.behaviour["backend"]}}))
        elif remote == refplat.ACTIVE[1:]:
            local.write_text(json.dumps({"name": self.platform}))
        elif remote == refplat.ENDPOINTS[1:]:
            local.write_text(endpoints_text(self.platform))
        elif remote == refplat.LAB[1:]:
            health = f"http://127.0.0.1:{PORTS['vllm']}/health"
            local.write_text(json.dumps({"vllm": {"health_url": health}}))
        elif remote == UNINSTALL_REPORT[1:]:
            local.write_text(json.dumps({"items": self.behaviour["report_items"]}, indent=2))
        elif remote == refplat.TRANSITIONS[1:]:
            lines = [
                json.dumps({"run": "run-resume", "outcome": o})
                for o in self.behaviour["transitions"]
            ]
            local.write_text("\n".join(['{"run": "other", "outcome": "ok"}', *lines]) + "\n")
        else:
            return 1, ""
        return 0, ""

    def exec(self, command: tuple[str, ...]) -> tuple[int, str]:  # noqa: PLR0911, PLR0912 - one answer per command
        if command[0] == refplat.CLI:
            return self.cli(command[1:])
        if command[0] == refplat.GUEST_PYTHON:
            return self.guest(command[3:])
        if command[0] == "systemd-run":
            return self.probe(command)
        script = command[-1]
        b = self.behaviour
        if "git rev-parse HEAD" in script:
            return 0, f"{RENAMED_COMMIT}\n"
        if refplat.STANDIN_UNIT in script and "enable --now" in script:
            self.standins += 1
            return 0, "started\n" if self.standins == 1 else "running\n"
        if "--replace-platform" in script and b["replaced"]:
            self.platform = refplat.RENAMED_NAME
        access = self.access(script)
        if access is not None:
            return access
        lane = self.uninstall_lane(script)
        if lane is not None:
            return lane
        if script == isolation.ENGINE_CONTROL:
            return 0, str(b["engines_missing"])
        if script == "getenforce":
            return 0, f"{b['getenforce']}\n"
        if script.startswith("setenforce"):
            return int(b["setenforce"]), ""
        if "bootstrap.sh" in script:
            self.runs += 1
            return int(b["bootstrap"]), ""
        if "doctor --smoke" in script:
            return int(b["doctor"]), ""
        return 0, ""

    def uninstall_lane(self, script: str) -> tuple[int, str] | None:  # noqa: PLR0911 - one answer per command
        """The uninstall lane's and the pre-existing variant's commands; None for any other."""
        b = self.behaviour
        if script.startswith(f"echo '{snapshot.MARK}packages'"):
            self.snapshots += 1
            return 0, snapshot_text(b["before"] if self.snapshots == 1 else b["after"])
        if "bootstrap.sh --uninstall" in script:
            self.uninstalls += 1
            if self.uninstalls == 1:
                return int(b["uninstall"]), "uninstall: 9 removed\n"
            return 0, f"{b['again']}\n"
        if script.startswith(f"ls -1t {harness.UNINSTALL_REPORTS}/"):
            return 0, f"{UNINSTALL_REPORT}\n"
        stamp = "kept-ptd-debian-13-abcdef"
        if script == harness.mark_kept_data(stamp):
            return 0, "".join(f"{d}\n" for d in b["kept_marked"])
        if script == harness.check_kept_data(b["kept_marked"], stamp):
            return int(b["kept_check"]), ""
        if script == harness.KEPT_BACKUP:
            return int(b["kept_backup"]), ""
        if script == f"cat {harness.KEPT_NOTE}":
            return (0, b["kept_note"]) if b["kept_note"] else (1, "")
        if script == harness.check_kept_locked(KEPT_NOTE):
            return int(b["kept_locked"]), ""
        if script == preexisting.CODENAME:
            return 0, "noble\n"
        if script == snapshot.section_script("tailscale"):
            return 0, "".join(f"{line}\n" for line in b["tailscale_now"])
        if script.startswith("dpkg-query -W -f '${Package} ${Version}"):
            return 0, "".join(f"{line}\n" for line in b["versions_now"])
        answers = {
            preexisting.workload_answers(): "workload",
            preexisting.workload_egress(): "egress",
        }
        return (int(b[answers[script]]), "") if script in answers else None

    def access(self, script: str) -> tuple[int, str] | None:
        """The access stage's commands; None for any other."""
        b = self.behaviour
        if script == harness.LAN_ADDRESS:
            return 0, f"{b['address']}\n"
        if script == "nft list table inet pinka_access_guard":
            return (0, str(b["guard"])) if b["guard"] else (1, "")
        answers = {
            harness.tailnet_http(harness.KEPT_PORT): "tailnet_kept",
            harness.tailnet_http(harness.CLOSED_PORT): "tailnet_closed",
        }
        if harness.TAILNET_CLIENT_UNIT in script and " up " in script:
            answers[script] = "tailnet_up"
        if script.startswith("ssh -i /root/ci-researcher"):
            answers[script] = "tailnet_ssh"
        return (int(b[answers[script]]), "") if script in answers else None

    def cli(self, args: tuple[str, ...]) -> tuple[int, str]:
        answers: dict[str, dict[str, Any]] = {
            "status": {"ok": True, "database": "ok"},
            "dataset": {"ok": True, "dataset": "a" * 64},
            "lineage": {"ok": True, "lineage": {"adapter": {"sha256": ADAPTER}}},
        }
        if args[0] == "infer":
            return 0, json.dumps({"ok": True, "models": self.behaviour["models"]}) + "\n"
        if args[0] == "train":
            if "--wait" in args:
                answer = {"ok": True, "run": "run-train", "status": "succeeded", "adapter": ADAPTER}
            else:
                answer = {"ok": True, "run": "run-resume"}
            return 0, json.dumps(answer) + "\n"
        return 0, json.dumps(answers[args[0]]) + "\n"

    def guest(self, args: tuple[str, ...]) -> tuple[int, str]:
        # The checks that answer with a report: what each is, and its behaviour.
        checks = {"sandbox": "sandbox", "build-offline": "offline build"}
        if args[0] in (*checks, "image-store"):
            if args[0] == "image-store":
                what, report = (
                    "image store",
                    self.behaviour["image_store"].get(
                        args[args.index("--project") + 1], store_report()
                    ),
                )
            else:
                what, report = checks[args[0]], self.behaviour[args[0].replace("-", "_")]
            if report is None:
                return 1, json.dumps({"ok": False, "error": f"no {what} report in time"}) + "\n"
            return 0, json.dumps({"ok": True, **report}) + "\n"
        if args[0] == "wait-report":
            outcomes = [
                {"name": n, "reached": n in self.behaviour["agent_reached"], "detail": "x"}
                for n in ("restricted area", "outside tcp")
            ]
            return 0, json.dumps({"ok": True, "outcomes": outcomes}) + "\n"
        return 0, json.dumps({"ok": True, "status": "succeeded", "step": 3}) + "\n"

    def probe(self, command: tuple[str, ...]) -> tuple[int, str]:
        profile = command[command.index("--profile") + 1]
        user = next(a for a in command if a.startswith("User="))
        expected = isolation.expectations(CONTRACT, profile, rendered=user != "User=refplat-probe")
        outcomes = [
            {
                "name": n,
                "reached": wanted != ((profile, n) == self.behaviour["leak"]),
                "detail": "x",
            }
            for n, wanted in expected.items()
        ]
        report = {"profile": profile, "reached": [], "outcomes": outcomes}
        return 0, "noise\n" + json.dumps(report) + "\n"

    def scripts(self) -> list[str]:
        return [c[-1] for c in self.calls if c[1] == "exec"]


def owner_ports(address: str, port: int) -> bool:
    """The harness host reaches the kept listener, never the closed one."""
    return port == harness.KEPT_PORT


def make_test(
    tmp_path: Path,
    target_id: str,
    keep: str = "failed",
    keep_running: bool = False,
    reachable: Any = owner_ports,
    *,
    tier: str = "supported",
    arch: str = "x86_64",
    **behaviour: Any,
) -> tuple[harness.Test, FakeIncus]:
    fake = FakeIncus(tmp_path, **behaviour)
    incus = Incus(fake, "pinka-test-distros", sleep=lambda _s: None)
    tar = tmp_path / "pinka.tar"
    tar.write_text("tar")
    package = tmp_path / "package-0.0.0+000000000000.tar.gz"
    package.write_text("package")
    secrets_env = tmp_path / "secrets.env"
    secrets_env.write_text(f"PINKA_SECRET_TAILSCALE_AUTHKEY={AUTHKEY}\n")
    times = iter(
        [dt.datetime(2026, 1, 1, 10, tzinfo=dt.UTC), dt.datetime(2026, 1, 1, 11, 30, tzinfo=dt.UTC)]
    )
    settings = harness.Settings(
        repo_tar=tar,
        package=package,
        answers=INFRA / "tests" / "answers" / "ci.yml",
        commit="0" * 40,
        out_dir=tmp_path / "out",
        secrets_env=secrets_env,
        keep=keep,
        keep_running=keep_running,
        now=lambda: next(times),
        token=lambda: "abcdef",
        reachable=reachable,
        arch=arch,
    )
    target = next(t for t in target_file().targets if t.id == target_id)
    return harness.Test(target, incus, settings, tier), fake


def test_the_vm_bootstraps_from_the_release_package(tmp_path: Path) -> None:
    # make test-distros checks the bundled
    # collections by bootstrapping from a release package of the commit.
    test, fake = make_test(tmp_path, "debian-13")
    test.run()
    package = harness.GUEST_PACKAGE.lstrip("/")
    assert fake.pushed[package][0] == "package"
    unpack = next(s for s in fake.scripts() if "--strip-components=1" in s)
    assert f"test -f {harness.GUEST_INFRA}/release/RELEASE.json" in unpack
    assert all(
        f"cd {harness.GUEST_INFRA} && ./bootstrap/bootstrap.sh" in s
        for s in fake.scripts()
        if "bootstrap.sh" in s
    )
    (tmp_path / "checkout").mkdir()
    test, _ = make_test(tmp_path / "checkout", "debian-13", infra_source="checkout")
    record = test.run()
    assert record["stages"]["bootstrap"] == "failed"
    assert "bootstrap ran from checkout, not the package" in record["error"]


def test_a_passing_test(tmp_path: Path) -> None:
    test, fake = make_test(tmp_path, "debian-13")
    record = test.run()
    assert record == {
        "target": "debian-13",
        "image": "images:debian/13/cloud",
        "image_fingerprint": "f" * 64,
        "arch": "x86_64",
        "tier": "supported",
        "accept_experimental": False,
        "tested_on": "2026-01-01",
        "commit": "0" * 40,
        "stages": dict.fromkeys(harness.STAGES, "passed"),
        "changed_on_second_run": 0,
        "error": None,
        "duration_minutes": 90,
    }
    launch = next(c for c in fake.calls if c[1] == "launch")
    assert launch[2:5] == ("images:debian/13/cloud", "ptd-debian-13-abcdef", "--vm")
    assert launch[-2:] == ("--device", "root,size=220GiB")
    assert "limits.cpu=8" in launch and "limits.memory=10GiB" in launch
    scripts = fake.scripts()
    assert any(harness.DISABLE_MANAGERS in s for s in scripts)
    runs = [s for s in scripts if "bootstrap.sh" in s]
    first, second, deploy, redeploy, replace, restore, uninstall, again = runs
    answers_option = (
        "--answers /root/pokus-infrastructure/installer-answers/ptd-debian-13-abcdef.yml"
    )
    assert answers_option in first
    assert "--accept-degraded" in first and "--answers" not in second
    assert second.endswith("--machine ptd-debian-13-abcdef") and redeploy == second
    # The platform is enabled, replaced and restored through the answers.
    assert deploy.endswith(answers_option) and restore.endswith(answers_option)
    assert replace.endswith(f"{answers_option} --replace-platform refplat")
    # The uninstall lane: twice, with the typed machine name.
    assert uninstall == again
    assert uninstall.endswith(
        "--uninstall --non-interactive --confirm-machine ptd-debian-13-abcdef"
    )
    assert any(s == "pinka backup now" for s in scripts)
    # Secrets travel in 0600 files, never on a command line.
    assert all(AUTHKEY not in " ".join(c) for c in fake.calls)
    assert fake.pushed["root/ci-secrets.env"][1] == "0600"
    assert fake.pushed["root/ci-vault-pass"][1] == "0600"
    answers = yaml.safe_load(
        fake.pushed["root/pokus-infrastructure/installer-answers/ptd-debian-13-abcdef.yml"][0]
    )
    assert answers["machine"]["name"] == "ptd-debian-13-abcdef"
    # Deleted after leaving the tailnet.
    names = [c[1:3] for c in fake.calls[-2:]]
    assert names == [("exec", "--project"), ("delete", "--project")]
    assert not test.kept
    assert (tmp_path / "out" / "debian-13" / "host-profile.json").exists()


def test_an_experimental_target_consents_in_every_bootstrap(tmp_path: Path) -> None:
    # On an aarch64 host the harness consents for the operator who passed
    # --accept-experimental: every bootstrap gets it (uninstall takes none),
    # and the record says so.
    test, fake = make_test(tmp_path, "debian-13", tier="experimental", arch="aarch64")
    record = test.run()
    assert record["stages"] == dict.fromkeys(harness.STAGES, "passed")
    assert (record["arch"], record["tier"], record["accept_experimental"]) == (
        "aarch64",
        "experimental",
        True,
    )
    scripts = fake.scripts()
    runs = [s for s in scripts if "bootstrap.sh" in s and "--uninstall" not in s]
    assert len(runs) == 6
    assert all(r.endswith(" --accept-experimental") for r in runs)
    uninstalls = [s for s in scripts if "bootstrap.sh --uninstall" in s]
    assert len(uninstalls) == 2
    assert not any("--accept-experimental" in s for s in uninstalls)


def test_a_supported_target_does_not_consent(tmp_path: Path) -> None:
    test, fake = make_test(tmp_path, "debian-13")
    test.run()
    assert not any("--accept-experimental" in s for s in fake.scripts())


def assert_the_offline_build(
    tmp_path: Path, calls: list[tuple[str, ...]], last_store: tuple[str, ...]
) -> None:
    """The offline build check: the sandbox's base image, after the image store checks, kept."""
    (offline_call,) = [c for c in calls if c[1] == "exec" and "build-offline" in c]
    args = offline_call[offline_call.index("build-offline") :]
    assert args[args.index("--image") + 1] == sandbox_mod.base_image("x86_64")[1]
    assert args[args.index("--base") + 1] == sandbox_mod.base_image("x86_64")[0]
    assert calls.index(offline_call) > calls.index(last_store)
    kept = json.loads((tmp_path / "out" / "debian-13" / "build-offline.json").read_text())
    assert kept["interfaces"] == ["lo"]


def test_the_reference_platform_stages(tmp_path: Path) -> None:
    test, fake = make_test(tmp_path, "debian-13")
    assert test.run()["error"] is None
    out = tmp_path / "out" / "debian-13"
    first, second, restored = (
        yaml.safe_load((out / f"{stage}-answers.yml").read_text())
        for stage in ("platform", "replace", "restore")
    )
    assert first["mode"] == second["mode"] == "modify"
    assert first["machine"]["name"] == "ptd-debian-13-abcdef"
    assert first["platform"] == {
        "path": "tests/reference-platform",
        "ref": "0" * 40,
        "repo": "file:///root/pinka",
    }
    assert first["content"]["cases"]["path"] == "tests/reference-platform-cases"
    assert first["platform_settings"] == {"ctl": {"job": "tunecpu"}}
    # The installer generates the platform's secrets: none in the answers.
    assert "platform" not in first["secrets"]
    assert second["platform"] == {
        "path": "release",
        "ref": RENAMED_COMMIT,
        "repo": "file:///root/refplat-renamed",
    }
    # The restore keeps the replaced platform and restores the latest snapshot.
    assert restored["mode"] == "restore" and restored["restore"] == {"snapshot": "latest"}
    assert restored["platform"] == second["platform"]
    # One probe unit per loopback-capable profile; the controller and the
    # broker as their own accounts, the others as a temporary one.
    probes = [c for c in fake.calls if c[1] == "exec" and "systemd-run" in c]
    users = [next(a for a in c if a.startswith("User=")) for c in probes]
    own = {"controller": "User=refplat-ctl", "inference-broker": "User=refplat-broker"}
    assert users == [
        own.get(profile, "User=refplat-probe") for profile in isolation.loopback_profiles(CONTRACT)
    ]
    scripts = fake.scripts()
    assert sum("useradd" in x for x in scripts) == sum("userdel" in x for x in scripts) == 4
    # The stand-in serves the inference API before the platform is deployed,
    # as an enabled unit that outlives the reboot; it is never stopped.
    standin = next(i for i, x in enumerate(scripts) if refplat.STANDIN_UNIT in x)
    platform_bootstrap = [i for i, x in enumerate(scripts) if "bootstrap.sh" in x][2]
    assert standin < platform_bootstrap
    assert not any(f"systemctl stop {refplat.STANDIN_UNIT}" in x for x in scripts)
    assert fake.standins == 2  # the platform stage, then the isolation stage finds it running
    assert any(c[-2:] == (refplat.CLI, "infer") for c in fake.calls)
    reports = json.loads((tmp_path / "out" / "debian-13" / "isolation.json").read_text())
    assert [r["profile"] for r in reports] == isolation.loopback_profiles(CONTRACT)
    # The image store, once per project of every restricted profile's certificate.
    stores = json.loads((tmp_path / "out" / "debian-13" / "images.json").read_text())
    assert [(r["projects"], r["project"]) for r in stores] == imagestore.runs(CONTRACT)
    tried = [c for c in fake.calls if c[1] == "exec" and "image-store" in c]
    assert len(tried) == 3
    for call in tried:
        args = call[call.index("image-store") :]
        assert args[args.index("--address") + 1] == imagestore.ADDRESS
        assert args[args.index("--server-cert") + 1] == imagestore.SERVER_CERT
    # The sandbox: the golden images' pinned base for the VM's architecture,
    # as the images role fetches it; the report is kept.
    (box,) = [c for c in fake.calls if c[1] == "exec" and "sandbox" in c]
    args = box[box.index("sandbox") :]
    assert args[args.index("--image") + 1] == sandbox_mod.base_image("x86_64")[1]
    assert args[args.index("--base") + 1] == sandbox_mod.base_image("x86_64")[0]
    assert args[args.index("--internet") + 1] == sandbox_mod.INTERNET
    assert_the_offline_build(tmp_path, fake.calls, tried[-1])
    kept = json.loads((tmp_path / "out" / "debian-13" / "sandbox.json").read_text())
    assert kept["networks"] == ["r-aaaaaaaaaaaa", "r-bbbbbbbbbbbb"]
    assert fake.restarts == 3  # before the snapshot, in resume, after the uninstall
    assert any("--step-seconds" in c for c in fake.calls)
    record = "/srv/pinka/platforms/refplatb/state/ctl/records/datasets.json"
    assert scripts.index(f"rm -f {record}") < scripts.index(f"test -s {record}")
    assert not any("set-host-vars" in c or "enable-platform" in c for c in fake.calls)


@pytest.mark.parametrize(
    ("behaviour", "stage", "message"),
    [
        ({"agent_reached": ["outside tcp"]}, "isolation", "untrusted-agent reached outside tcp"),
        ({"leak": ("observer", "prometheus direct")}, "isolation", "observer reached prometheus"),
        ({"leak": ("controller", "inference api")}, "isolation", "controller must reach inference"),
        (
            {"leak": ("inference-broker", "inference api")},
            "isolation",
            "inference-broker must reach inference",
        ),
        ({"models": []}, "platform", "the broker did not get the inference API's models"),
        (
            {
                "image_store": {
                    "bench": store_report(
                        steps=[
                            {"name": n, "rc": 0, "output": ""}
                            for n in [*imagestore.ALLOWED, *imagestore.REFUSED]
                        ]
                    )
                }
            },
            "images",
            "bench: the client deletes the golden alias succeeded",
        ),
        (
            {"build_offline": offline_report(interfaces=["eth0", "lo"])},
            "images",
            "build-offline: the instance's interfaces are ['eth0', 'lo'], not only lo",
        ),
        (
            {"build_offline": None},
            "images",
            "the offline build check failed (exit 1): no offline build report in time",
        ),
        ({"sandbox": None}, "sandbox", "the sandbox check failed (exit 1): no sandbox report"),
        (
            {"sandbox": sandbox_report(left=["network r-aaaaaaaaaaaa"])},
            "sandbox",
            "left behind: network r-aaaaaaaaaaaa",
        ),
        ({"leak": ("observer", "docker socket")}, "isolation", "observer reached docker socket"),
        ({"leak": ("controller", "gpu device")}, "isolation", "controller reached gpu device"),
        (
            {"engines_missing": "/run/incus/unix.socket.user|/var/lib/incus/unix.socket.user\n"},
            "isolation",
            "control: /run/incus/unix.socket.user or /var/lib/incus/unix.socket.user is not a"
            " socket on the VM",
        ),
        (
            {"sandbox": sandbox_report(egress=[{"name": "tried r-aaaaaaaaaaaa", "packets": 1}])},
            "sandbox",
            "the forwarding counters of r-aaaaaaaaaaaa were not read",
        ),
        ({"transitions": ["ok"]}, "resume", "was not suspended and resumed"),
        ({"replaced": False}, "replace", "the active platform is refplat, expected refplatb"),
    ],
)
def test_reference_platform_failures(
    tmp_path: Path, behaviour: dict[str, Any], stage: str, message: str
) -> None:
    test, _ = make_test(tmp_path, "debian-13", keep="never", **behaviour)
    record = test.run()
    assert record["stages"][stage] == "failed"
    assert message in record["error"], record["error"]


def test_the_sandbox_stage_needs_a_pinned_base_image(tmp_path: Path) -> None:
    # An architecture the lock pins no base image for: the stage fails, nothing runs.
    test, fake = make_test(tmp_path, "debian-13", keep="never", arch="riscv64")
    record = test.run()
    assert record["stages"]["sandbox"] == "failed"
    assert "pins no fingerprint of ubuntu-24.04 for riscv64" in record["error"]
    assert not any(c[1] == "exec" and "sandbox" in c for c in fake.calls)


def test_an_offline_build_failure_keeps_the_image_store_problems(tmp_path: Path) -> None:
    # one problem of the image store, then the offline check fails
    steps = [
        {**s, "rc": 0, "output": ""} if s["name"] == "the client deletes the golden alias" else s
        for s in store_report()["steps"]
    ]
    test, _ = make_test(
        tmp_path,
        "debian-13",
        keep="never",
        image_store={"bench": store_report(steps=steps)},
        build_offline=None,
    )
    record = test.run()
    assert record["stages"]["images"] == "failed"
    assert "bench: the client deletes the golden alias succeeded" in record["error"]
    assert "build-offline: the offline build check failed (exit 1)" in record["error"]


def test_the_offline_build_report_names_a_missing_base_image(tmp_path: Path) -> None:
    # No base image pinned for the VM's architecture: the report names it.
    test, _ = make_test(tmp_path, "debian-13", keep="never", arch="riscv64")
    test.dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(
        harness.StageError, match=re.escape("pins no fingerprint of ubuntu-24.04 for riscv64")
    ):
        test._build_offline()
    kept = json.loads((test.dir / "build-offline.json").read_text())
    assert "pins no fingerprint of ubuntu-24.04 for riscv64" in kept["error"]


def test_the_offline_build_report_is_kept_after_a_failed_run(tmp_path: Path) -> None:
    test, _ = make_test(tmp_path, "debian-13", keep="never", build_offline=None)
    record = test.run()
    assert record["stages"]["images"] == "failed"
    kept = json.loads((tmp_path / "out" / "debian-13" / "build-offline.json").read_text())
    assert "no offline build report in time" in kept["error"]


def test_the_image_store_reports_are_kept_after_a_failed_run(tmp_path: Path) -> None:
    test, _ = make_test(tmp_path, "debian-13", keep="never", image_store={"build": None})
    record = test.run()
    assert record["stages"]["images"] == "failed"
    assert "the image store check in build failed" in record["error"]
    stores = json.loads((tmp_path / "out" / "debian-13" / "images.json").read_text())
    assert [(r["projects"], r["project"]) for r in stores] == imagestore.runs(CONTRACT)
    assert (
        "error" not in stores[0] and "the image store check in build failed" in stores[2]["error"]
    )


def test_a_second_run_that_changes_something(tmp_path: Path) -> None:
    changed = "PLAY RECAP\nlocalhost : ok=500 changed=2 unreachable=0 failed=0\n"
    test, fake = make_test(tmp_path, "debian-13", second_log=changed)
    record = test.run()
    assert record["stages"]["idempotent"] == "failed"
    assert record["stages"]["smoke"] == "skipped"
    assert record["changed_on_second_run"] == 2
    assert "changed 2 task(s)" in record["error"]
    assert test.kept  # kept for inspection after a failure
    assert not any(c[1] == "delete" for c in fake.calls)
    # Stopped, so that the next target's VM is the only one running.
    assert fake.calls[-1][1:2] == ("stop",) and "--force" in fake.calls[-1]
    assert results.status(record) == "failed: idempotent"


def test_a_kept_vm_stays_running_only_when_asked(tmp_path: Path) -> None:
    changed = "PLAY RECAP\nlocalhost : ok=500 changed=2 unreachable=0 failed=0\n"
    test, fake = make_test(tmp_path, "debian-13", keep_running=True, second_log=changed)
    test.run()
    assert test.kept
    assert not any(c[1] in ("stop", "delete") for c in fake.calls)


@pytest.mark.parametrize(
    ("target_id", "behaviour", "stage", "message"),
    [
        ("ubuntu-24.04-ufw", {"backend": "nftables"}, "bootstrap", "firewall backend nftables"),
        (
            "fedora-43",
            {"getenforce": "Permissive", "setenforce": 1, "backend": "firewalld"},
            "prepare",
            "SELinux",
        ),
        ("debian-13", {"bootstrap": 2}, "bootstrap", "bootstrap ended"),
        ("debian-13", {"doctor": 1}, "smoke", "doctor --smoke"),
    ],
)
def test_failures(
    tmp_path: Path, target_id: str, behaviour: dict[str, Any], stage: str, message: str
) -> None:
    test, _ = make_test(tmp_path, target_id, keep="never", **behaviour)
    record = test.run()
    assert record["stages"][stage] == "failed"
    assert message in record["error"]
    assert not test.kept


def test_variant_preparation(tmp_path: Path) -> None:
    test, fake = make_test(tmp_path, "fedora-43", backend="firewalld", getenforce="Permissive")
    assert test.run()["stages"]["prepare"] == "passed"
    scripts = fake.scripts()
    assert "dnf install -y firewalld" in scripts
    assert "systemctl enable --now firewalld" in scripts
    assert any(s.startswith("setenforce 1") for s in scripts)


def test_the_access_stage_on_a_ufw_lane(tmp_path: Path) -> None:
    # The owner's services listen and the owner's
    # firewall admits them before the install; the answers close tcp/8080.
    tried: list[tuple[str, int]] = []

    def reachable(address: str, port: int) -> bool:
        tried.append((address, port))
        return port == harness.KEPT_PORT

    test, fake = make_test(tmp_path, "ubuntu-24.04-ufw", backend="ufw", reachable=reachable)
    record = test.run()
    assert record["stages"] == dict.fromkeys(harness.STAGES, "passed"), record["error"]
    scripts = fake.scripts()
    assert scripts.index(harness.OWNER_SERVICES) < scripts.index(harness.OWNER_RULES["ufw"])
    assert scripts.index(harness.OWNER_RULES["ufw"]) < next(
        n for n, s in enumerate(scripts) if "bootstrap.sh" in s
    )
    # Every bootstrap of the lane keeps the consent.
    for answers in [
        fake.pushed["root/pokus-infrastructure/installer-answers/ptd-ubuntu-24-04-ufw-abcdef.yml"][
            0
        ],
        *(
            path.read_text()
            for path in (tmp_path / "out" / "ubuntu-24.04-ufw").glob("*-answers.yml")
        ),
    ]:
        remote = yaml.safe_load(answers)["remote_access"]
        assert remote["close_listeners"] == ["tcp/8080"]
        assert remote["tailscale_login"] == "auth_key"  # the template's own keys stay
    # Before and after the owner's firewall reloads: the guard, the closed and
    # the kept listener, SSH over the tailnet.
    assert scripts.count("ufw reload") == 1
    reload = scripts.index("ufw reload")
    checks = [n for n, s in enumerate(scripts) if s == "nft list table inet pinka_access_guard"]
    assert len(checks) == 2 and checks[0] < reload < checks[1]
    assert sum(s.startswith("ssh -i /root/ci-researcher") for s in scripts) == 2
    assert scripts.count(harness.tailnet_http(harness.CLOSED_PORT)) == 2
    assert scripts.count(harness.tailnet_http(harness.KEPT_PORT)) == 2
    starts = [s for s in scripts if harness.TAILNET_CLIENT_UNIT in s and " up " in s]
    assert len(starts) == 2
    assert all("--socks5-server=localhost:1055" in s for s in starts)
    assert all("tailscale --socket" in s for s in scripts if s.startswith("ssh -i"))
    assert sum("logout; systemctl stop pinka-test-tailnet-client" in s for s in scripts) == 2
    assert tried == [("10.170.0.23", 8081), ("10.170.0.23", 8080)] * 2


@pytest.mark.parametrize(
    ("behaviour", "reachable", "message"),
    [
        ({"guard": ""}, owner_ports, "after the install: the access guard does not drop tcp/8080"),
        ({}, lambda a, p: True, "after the install: the closed listener tcp/8080 is reachable"),
        ({}, lambda a, p: False, "after the install: the kept listener tcp/8081 is not reachable"),
        ({"tailnet_ssh": 255}, owner_ports, "after the install: SSH over the tailnet failed"),
        (
            {"tailnet_closed": 0},
            owner_ports,
            "after the install: the closed listener tcp/8080 is reachable over the tailnet",
        ),
        (
            {"tailnet_kept": 7},
            owner_ports,
            "after the install: the kept listener tcp/8081 is not reachable over the tailnet",
        ),
        ({"tailnet_up": 1}, owner_ports, "starting the tailnet client failed"),
        ({"address": ""}, owner_ports, "the VM has no address on its network"),
    ],
)
def test_access_stage_failures(
    tmp_path: Path, behaviour: dict[str, Any], reachable: Any, message: str
) -> None:
    test, fake = make_test(
        tmp_path, "fedora-44", backend="firewalld", reachable=reachable, **behaviour
    )
    record = test.run()
    assert record["stages"]["access"] == "failed"
    assert record["stages"]["platform"] == "skipped"
    assert message in record["error"], record["error"]
    # The tailnet client leaves again whatever failed.
    if any("pinka-test-tailnet-client" in s for s in fake.scripts()):
        assert any("logout; systemctl stop" in s for s in fake.scripts())


def test_the_access_stage_after_a_firewalld_reload(tmp_path: Path) -> None:
    test, fake = make_test(tmp_path, "almalinux-10", backend="firewalld")
    assert test.run()["stages"]["access"] == "passed"
    scripts = fake.scripts()
    assert harness.OWNER_RULES["firewalld"] in scripts
    assert scripts.count("firewall-cmd --reload") == 1


def test_an_nftables_lane_has_no_owner_firewall_to_reload(tmp_path: Path) -> None:
    test, fake = make_test(tmp_path, "debian-13", reachable=lambda a, p: pytest.fail("no check"))
    assert test.run()["stages"]["access"] == "passed"
    assert not any("example-web" in s or "tailnet-client" in s for s in fake.scripts())
    answers = yaml.safe_load(
        fake.pushed["root/pokus-infrastructure/installer-answers/ptd-debian-13-abcdef.yml"][0]
    )
    assert "close_listeners" not in answers["remote_access"]


def test_a_failed_launch_leaves_nothing_to_clean(tmp_path: Path) -> None:
    test, fake = make_test(tmp_path, "archlinux", launch=1)
    record = test.run()
    assert record["stages"]["launch"] == "failed"
    assert record["image_fingerprint"] is None
    assert [c[1] for c in fake.calls] == ["launch"]


# --- the uninstall lane ------------------------------------------------------


def changed(**sections: list[str]) -> dict[str, list[str]]:
    """SNAPSHOT with some sections replaced."""
    return {**SNAPSHOT, **sections}


def test_the_uninstall_lane(tmp_path: Path) -> None:
    after = changed(
        files=[
            *SNAPSHOT["files"],
            "/srv/pinka",
            "/var/log/pinka-uninstall/x.json",
            "/var/lib/pinka",
            "/var/lib/pinka/kept-accounts.json",
        ],
        users=[
            *SNAPSHOT["users"],
            "pinka-postgres:981:/var/lib/pinka/pinka-postgres:/usr/sbin/nologin",
            "researcher1:1001:/home/researcher1:/usr/sbin/nologin",
        ],
        groups=[*SNAPSHOT["groups"], "_chrony:991:", "pinka-postgres:975:", "pinka:989:"],
        packages=["bash 5.3", *SNAPSHOT["packages"][1:]],
    )
    test, fake = make_test(tmp_path, "debian-13", after=after)
    record = test.run()
    assert record["error"] is None
    assert record["stages"]["snapshot"] == record["stages"]["uninstall"] == "passed"
    scripts = fake.scripts()
    # The snapshot is taken after a reboot and before the install; the second
    # one after the uninstall and another reboot.
    snapshots = [i for i, x in enumerate(scripts) if x.startswith(f"echo '{snapshot.MARK}")]
    runs = [i for i, x in enumerate(scripts) if "bootstrap.sh" in x]
    assert snapshots[0] < runs[0] and snapshots[1] > runs[-1]
    settles = [i for i, x in enumerate(scripts) if x == snapshot.SETTLE]
    assert settles[0] < snapshots[0] and runs[-1] < settles[-1] < snapshots[1]
    assert "fs.inotify.max_user_watches" in scripts[snapshots[0]]
    # The harness removes its own stand-in first.
    removal = scripts.index(refplat.standin_removal())
    assert (
        runs[-2]
        > removal
        > max(i for i, x in enumerate(scripts) if refplat.STANDIN_UNIT in x and "enable" in x)
    )
    # The kept data is marked before the uninstall and checked after the
    # reboot, with the backups opened by the kept key, before the snapshot.
    mark = scripts.index(harness.mark_kept_data("kept-ptd-debian-13-abcdef"))
    check = scripts.index(
        harness.check_kept_data(["/srv/pinka", "/var/lib/docker"], "kept-ptd-debian-13-abcdef")
    )
    assert removal < mark < runs[-2] and runs[-1] < settles[-1] < check < snapshots[1]
    # Then the note of the kept accounts, their lock and the lab root's.
    assert scripts.index(f"cat {harness.KEPT_NOTE}") == check + 1
    assert scripts.index(harness.check_kept_locked(KEPT_NOTE)) == check + 2
    assert scripts.index(harness.KEPT_BACKUP) == check + 3
    out = tmp_path / "out" / "debian-13"
    assert (out / "snapshot-before.txt").read_text() == snapshot_text(SNAPSHOT)
    assert json.loads((out / "uninstall-report.json").read_text())["items"]
    differences = (out / "uninstall-differences.txt").read_text().splitlines()
    assert [d.split(" (kept: ")[0] for d in differences] == [
        "kept: packages: ~bash 5.2 -> 5.3",
        "kept: users: +pinka-postgres:981:/var/lib/pinka/pinka-postgres:/usr/sbin/nologin",
        "kept: users: +researcher1:1001:/home/researcher1:/usr/sbin/nologin",
        "kept: groups: +_chrony:991:",
        "kept: groups: +pinka-postgres:975:",
        "kept: groups: +pinka:989:",
        "kept: files: +/srv/pinka",
        "kept: files: +/var/lib/pinka",
        "kept: files: +/var/lib/pinka/kept-accounts.json",
        "kept: files: +/var/log/pinka-uninstall/x.json",
    ]
    assert f"(kept: {snapshot.KEPT_ACCOUNT})" in differences[1]
    assert json.loads((out / "kept-accounts.json").read_text()) == KEPT_NOTE


@pytest.mark.parametrize(
    ("behaviour", "message"),
    [
        (
            {
                "uninstall": 81,
                "report_items": [
                    {"name": "/etc/pinka", "result": "removed", "reason": "pinka's path"},
                    {"name": "incus", "result": "failed", "reason": "dpkg: busy"},
                ],
            },
            "uninstall ended with exit 81; could not remove or lock incus: dpkg: busy",
        ),
        ({"uninstall": 80, "report_items": []}, "uninstall ended with exit 80"),
        ({"kept_check": 1}, "the kept data failed (exit 1)"),
        ({"kept_locked": 1}, "the kept accounts and the lab root locked failed (exit 1)"),
        ({"kept_note": ""}, "reading the note of the kept accounts failed (exit 1)"),
        ({"kept_note": "{"}, "the note of the kept accounts is not JSON"),
        ({"kept_note": json.dumps({**KEPT_NOTE, "lock": None})}, "has no lock or no accounts"),
        (
            {"kept_note": json.dumps({**KEPT_NOTE, "accounts": KEPT_NOTE["accounts"][1:]})},
            "names no pinka-postgres with its IDs",
        ),
        (
            # Kept, but not with the lock's shell: not as uninstall noted it.
            {
                "after": changed(
                    users=[
                        *SNAPSHOT["users"],
                        "pinka-postgres:981:/var/lib/pinka/pinka-postgres:/bin/bash",
                    ]
                )
            },
            "users: +pinka-postgres:981",
        ),
        (
            {"after": changed(groups=[*SNAPSHOT["groups"], "pinka:988:"])},
            "groups: +pinka:988:",
        ),
        ({"kept_backup": 1}, "opening the backups with the kept key failed (exit 1)"),
        ({"again": "uninstall: 1 removed"}, "a second uninstall still found something"),
        (
            {"after": changed(units=[*SNAPSHOT["units"], "pinka-core.service enabled"])},
            "unlike before the install: units: +pinka-core.service enabled",
        ),
        (
            {
                "after": changed(
                    users=[*SNAPSHOT["users"], "pinka-build:998:/var/lib/pinka:/bin/false"]
                )
            },
            "users: +pinka-build:998",
        ),
        (
            {"after": changed(users=[*SNAPSHOT["users"], "refplatb-api:997:/:/bin/false"])},
            "users: +refplatb-api:997",
        ),
        (
            {"after": changed(listening=[*SNAPSHOT["listening"], "tcp 127.0.0.1:5432"])},
            "listening: +tcp 127.0.0.1:5432",
        ),
    ],
)
def test_uninstall_lane_failures(tmp_path: Path, behaviour: dict[str, Any], message: str) -> None:
    test, _ = make_test(tmp_path, "debian-13", keep="never", **behaviour)
    record = test.run()
    assert record["stages"]["uninstall"] == "failed"
    assert message in record["error"], record["error"]


def preexisting_reachable(address: str, port: int) -> bool:
    return port == preexisting.WORKLOAD_PORT


def test_the_preexisting_variant(tmp_path: Path) -> None:
    tried: list[int] = []

    def reachable(address: str, port: int) -> bool:
        tried.append(port)
        return preexisting_reachable(address, port)

    test, fake = make_test(tmp_path, "ubuntu-24.04-preexisting", reachable=reachable)
    record = test.run()
    assert record["error"] is None, record["error"]
    scripts = fake.scripts()
    docker = next(x for x in scripts if "docker.io" in x and "docker run" in x)
    assert "docker.io docker-compose-v2 docker-buildx" in docker
    assert preexisting.workload_image() in docker and "@sha256:" in docker
    tailscale = next(x for x in scripts if "tailscale up" in x)
    pins = preexisting.tailscale_pins("ubuntu", "24.04", "noble")
    assert pins.fingerprint in tailscale and f"tailscale={pins.version}" in tailscale
    assert "--hostname=ptd-ubuntu-24-04-preexisting-abcdef-owner" in tailscale
    assert "--advertise-tags=tag:pinka-qa,tag:pinka-qa-owner" in tailscale
    # Both before pinka: the first bootstrap comes after them.
    first = next(i for i, x in enumerate(scripts) if "bootstrap.sh" in x)
    assert scripts.index(docker) < scripts.index(tailscale) < first
    # The workload is reached before the install, after it and after the uninstall.
    assert tried == [preexisting.WORKLOAD_PORT] * 3
    assert scripts.count(preexisting.workload_egress()) == 3
    assert all(AUTHKEY not in " ".join(c) for c in fake.calls)


@pytest.mark.parametrize(
    ("behaviour", "reachable", "stage", "message"),
    [
        ({"workload": 1}, preexisting_reachable, "snapshot", "before the install: the workload"),
        ({}, owner_ports, "snapshot", "is not reachable from the harness host"),
        ({"egress": 1}, preexisting_reachable, "snapshot", "does not reach pkgs.tailscale.com:443"),
        (
            {"before": changed(tailscale=["state NeedsLogin"])},
            preexisting_reachable,
            "snapshot",
            "the owner's Tailscale node is not running",
        ),
        (
            {
                "tailscale_now": [
                    "state Running",
                    "node n1 ptd-ubuntu-24-04-preexisting-abcdef",
                    "tags tag:pinka-qa",
                ]
            },
            preexisting_reachable,
            "access",
            "after the install: the Tailscale node changed: -node n1",
        ),
        (
            {
                "versions_now": [
                    "containerd 1.7.28",
                    "docker-buildx 0.14.1",
                    "docker-compose-v2 2.27.1",
                    "docker.io 27.0",
                    "runc 1.3.0",
                    "tailscale 1.104.1",
                ]
            },
            preexisting_reachable,
            "access",
            "after the install: docker.io 26.1.3-0ubuntu1 -> 27.0",
        ),
        (
            {"after": changed(packages=[*SNAPSHOT["packages"][:-1], "tailscale 1.106.0"])},
            preexisting_reachable,
            "uninstall",
            "packages: ~tailscale 1.104.1 -> 1.106.0",
        ),
    ],
)
def test_preexisting_variant_failures(
    tmp_path: Path, behaviour: dict[str, Any], reachable: Any, stage: str, message: str
) -> None:
    test, _ = make_test(
        tmp_path, "ubuntu-24.04-preexisting", keep="never", reachable=reachable, **behaviour
    )
    record = test.run()
    assert record["stages"][stage] == "failed"
    assert message in record["error"], record["error"]


def test_snapshot_script_and_parse() -> None:
    keys = snapshot.sysctl_keys()
    assert "net.ipv4.ip_forward" in keys
    text = snapshot.script(keys)
    marks = [x.split("'")[1] for x in text.splitlines() if x.startswith(f"echo '{snapshot.MARK}")]
    assert marks == [f"{snapshot.MARK}{name}" for name in snapshot.SECTIONS]
    assert subprocess.run(["bash", "-n"], input=text, text=True, check=False).returncode == 0
    nft = next(line for line in text.splitlines() if "nft list ruleset" in line)
    assert "sort" not in nft  # the ruleset's order means something
    parsed = snapshot.parse(snapshot_text(SNAPSHOT) + "\n")
    assert parsed == SNAPSHOT
    with pytest.raises(ValueError, match="lacks docker"):
        snapshot.parse(snapshot_text({k: v for k, v in SNAPSHOT.items() if k != "docker"}))


def test_the_lock_check_script() -> None:
    script = harness.check_kept_locked(KEPT_NOTE)
    # Every noted account: its UID and the lock's shell, its password locked and expired.
    assert (
        'n=pinka-postgres; got=$(getent passwd "$n" | cut -d: -f3,7);'
        ' test "$got" = 981:/usr/sbin/nologin || { echo "$n is $got" >&2; exit 1; };'
    ) in script
    assert 'n=researcher1; got=$(getent passwd "$n" | cut -d: -f3,7);' in script
    assert (
        'got=$(getent shadow "$n" | cut -d: -f2,8); case $got in "!"*:1) ;;'
        ' *) echo "$n is not locked" >&2; exit 1;; esac;'
    ) in script
    # The lab root: root:root 0700 without ACL entries, and "Permission denied"
    # for PostgreSQL's kept account below it; any other failure fails.
    assert 'got=$(stat -c "%u:%g %a" /srv/pinka); test "$got" = "0:0 700"' in script
    assert "! ls -ld /srv/pinka | cut -c11 | grep -q +" in script
    assert "setpriv --reuid=981 --regid=975 --clear-groups cat" in script
    assert 'case $out in *"Permission denied"*) ;;' in script
    assert "*) echo" in script and "exit 1;; esac; done" in script
    # Names are quoted for the shell.
    odd = {**KEPT_NOTE, "accounts": [*KEPT_NOTE["accounts"], {"name": "a b", "uid": "5"}]}
    assert "n='a b';" in harness.check_kept_locked(odd)
    assert subprocess.run(["bash", "-n"], input=script, text=True, check=False).returncode == 0


def test_snapshot_differences() -> None:
    before = changed(listening=["tcp 0.0.0.0:22", "tcp 100.64.0.1:41234"])
    after = changed(
        listening=["tcp 0.0.0.0:22", "tcp 100.64.0.1:52344", "tcp 0.0.0.0:8080"],
        users=[
            *SNAPSHOT["users"],
            "_apt:105:/nonexistent:/usr/sbin/nologin",
            "researcher1:1001:/home/researcher1:/bin/bash",
        ],
        groups=[*SNAPSHOT["groups"], "pinka:989:", "refplat-db:988:"],
        packages=[*SNAPSHOT["packages"][:5], "runc 1.3.1", "tailscale 1.104.1", "jq 1.7"],
        files=["/srv/pinka/models", "/var/log/pinka-bootstrap"],
    )
    failing, kept = snapshot.differences(SNAPSHOT | before, after, ["refplat"], ["runc"])
    assert failing == [
        "packages: +jq 1.7",
        "packages: ~runc 1.3.0 -> 1.3.1",
        "users: +researcher1:1001:/home/researcher1:/bin/bash",
        "groups: +pinka:989:",
        "groups: +refplat-db:988:",
        "listening: +tcp 0.0.0.0:8080",
        "files: -/etc/ssh/sshd_config",
    ]
    assert [k.split(" (kept: ")[0] for k in kept] == [
        "users: +_apt:105:/nonexistent:/usr/sbin/nologin",
        "files: +/srv/pinka/models",
        "files: +/var/log/pinka-bootstrap",
    ]
    _, kept = snapshot.differences(
        SNAPSHOT, changed(packages=["bash 5.3", *SNAPSHOT["packages"][1:]])
    )
    assert kept == [f"packages: ~bash 5.2 -> 5.3 (kept: {snapshot.VERSION_CHANGE})"]
    # With uninstall's note: only what it names, with its ID (an account with
    # the lock's shell too), is kept.
    after = changed(
        users=[
            *SNAPSHOT["users"],
            "researcher1:1001:/home/researcher1:/usr/sbin/nologin",
            "pinka-postgres:982:/var/lib/pinka/pinka-postgres:/usr/sbin/nologin",
        ],
        groups=[*SNAPSHOT["groups"], "pinka:989:researcher1", "pinka-admin:987:"],
    )
    failing, kept = snapshot.differences(SNAPSHOT, after, ["refplat"], [], KEPT_NOTE)
    assert failing == [
        "users: +pinka-postgres:982:/var/lib/pinka/pinka-postgres:/usr/sbin/nologin",
        "groups: +pinka-admin:987:",
    ]
    assert kept == [
        f"users: +researcher1:1001:/home/researcher1:/usr/sbin/nologin "
        f"(kept: {snapshot.KEPT_ACCOUNT})",
        f"groups: +pinka:989:researcher1 (kept: {snapshot.KEPT_GROUP})",
    ]
    # A line that is gone, or no account at all, is never the note's.
    assert (
        snapshot.kept_account("users", "-researcher1:1001:/h:/usr/sbin/nologin", KEPT_NOTE) is None
    )
    assert snapshot.kept_account("files", "+researcher1:1001", KEPT_NOTE) is None
    assert snapshot.kept_account("users", "+researcher1:1001:/h:/usr/sbin/nologin", None) is None


def test_the_configuration_of_packages_removed_not_purged_is_kept() -> None:
    # Debian's family: dpkg keeps the configuration of a package removed, not
    # purged; only the files it still lists for such a package are excused,
    # and not for a package already left so before the install.
    left = ["docker-ce /etc/docker/key.json", "docker-ce /etc/default/docker"]
    old = ["owner-tool /etc/owner-tool.conf"]
    files = ["/etc/docker/key.json", "/etc/owner-tool.conf", "/etc/sysctl.d/99-other.conf"]
    after = changed(files=[*SNAPSHOT["files"], *files], config_left=[*left, *old])
    failing, kept = snapshot.differences(changed(config_left=old), after)
    assert failing == ["files: +/etc/owner-tool.conf", "files: +/etc/sysctl.d/99-other.conf"]
    assert kept == [
        f"files: +/etc/docker/key.json (kept: {snapshot.CONFIG_LEFT})",
        f"config_left: +{left[1]} (kept: {snapshot.CONFIG_LEFT})",
        f"config_left: +{left[0]} (kept: {snapshot.CONFIG_LEFT})",
    ]
    assert snapshot.CONFIG_LEFT == "kept on purpose: a purge is not checked against the rule"


def test_the_lane_matches_bootstrap() -> None:
    stages_sh = (INFRA / "bootstrap" / "lib" / "stages.sh").read_text()
    assert f'log_info "{harness.NOTHING_LEFT}"' in stages_sh
    assert f"UNINSTALL_REPORT_DIR={harness.UNINSTALL_REPORTS}" in stages_sh
    # The uninstall module keeps the logs and the data the snapshot excuses.
    module = (
        INFRA / "ansible" / "roles" / "uninstall" / "library" / "pinka_uninstall.py"
    ).read_text()
    for path in ("/srv/pinka", "/var/log/pinka-bootstrap", "/var/log/pinka-uninstall"):
        assert f'"{path}"' in module
        assert any(k.matches("files", path) for k in snapshot.KEPT)
    # Its note of the kept accounts, which the lane reads, and the lock's shell.
    assert f'"kept_accounts": "{harness.KEPT_NOTE}"' in module
    assert any(k.matches("files", harness.KEPT_NOTE) for k in snapshot.KEPT)
    assert f'"pinka_root": "{harness.LOCKED_TOP}"' in module
    assert f'"{harness.PROBE_ACCOUNT}",' in module


def test_tailscale_pins(tmp_path: Path) -> None:
    pins = preexisting.tailscale_pins("ubuntu", "24.04", "noble")
    assert pins.key_url == "https://pkgs.tailscale.com/stable/ubuntu/noble.asc"
    assert pins.repository == "https://pkgs.tailscale.com/stable/ubuntu noble main"
    script = preexisting.tailscale_script(
        harness.INSTALL["debian"], pins, "vm-owner", ["tag:a"], "/root/s.env"
    )
    assert subprocess.run(["bash", "-n"], input=script, text=True, check=False).returncode == 0
    assert f'if [ "$found" != {pins.fingerprint} ]' in script
    with pytest.raises(preexisting.PinError, match="no Tailscale key URL for ubuntu plucky"):
        preexisting.tailscale_pins("ubuntu", "25.04", "plucky")
    with pytest.raises(preexisting.PinError, match=r"no Tailscale version for ubuntu-20\.04"):
        preexisting.tailscale_pins("ubuntu", "20.04", "noble")
    lock = tmp_path / "lock.yml"
    locked = yaml.safe_load(preexisting.LOCK.read_text())
    locked["packages"]["tailscale"]["ubuntu-24.04"] = {
        "tailscale": {"x86_64": "1.104.1", "aarch64": "1.104.2"}
    }
    lock.write_text(yaml.safe_dump(locked))
    with pytest.raises(preexisting.PinError, match=r"per architecture for ubuntu-24\.04"):
        preexisting.tailscale_pins("ubuntu", "24.04", "noble", lock=lock)
    sources = tmp_path / "sources.yml"
    data = yaml.safe_load(preexisting.SOURCES.read_text())
    data["repositories"]["tailscale-deb"]["verify"] = "the base URL is not checked yet"
    sources.write_text(yaml.safe_dump(data))
    with pytest.raises(preexisting.PinError, match="not verified"):
        preexisting.tailscale_pins("ubuntu", "24.04", "noble", sources=sources)


def test_the_preexisting_targets() -> None:
    variants = [t for t in target_file().targets if t.preexisting]
    assert [(t.id, t.preexisting) for t in variants] == [
        ("ubuntu-24.04-preexisting", ("docker", "tailscale"))
    ]
    # The variant is a full lane of its own release.
    assert all(t.firewall == "nftables" for t in variants)


# --- results and the command line ---------------------------------------------------------------


def record(target: str, stages: dict[str, str], day: str = "2026-01-01") -> dict[str, Any]:
    return {"target": target, "tested_on": day, "stages": stages}


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"tested_on": "2026-01-01"}, "result 1 names no target"),
        ({"target": "a"}, r"result 1 \(a\) has no tested_on date .*None"),
        ({"target": "a", "tested_on": None}, "has no tested_on date"),
        ({"target": "a", "tested_on": "2026-1-1"}, "has no tested_on date"),
        ({"target": "a", "tested_on": "2026-02-30"}, "has no tested_on date"),
        # Forms Python reads as dates that would not sort with the others.
        ({"target": "a", "tested_on": "20260101"}, "has no tested_on date"),
        ({"target": "a", "tested_on": "2026-W01-1"}, "has no tested_on date"),
    ],
)
def test_results_file_refuses_a_record_without_target_or_date(
    tmp_path: Path, bad: dict[str, Any], message: str
) -> None:
    path = tmp_path / "results.yml"
    path.write_text(yaml.safe_dump({"schema_version": 1, "results": [bad]}), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        results.load(path)
    # Unquoted, YAML reads a date: the harness always writes it quoted.
    path.write_text("schema_version: 1\nresults:\n- {target: a, tested_on: 2026-01-01}\n")
    with pytest.raises(ValueError, match="has no tested_on date"):
        results.load(path)


def test_results_file(tmp_path: Path) -> None:
    path = tmp_path / "results.yml"
    passed = dict.fromkeys(harness.STAGES, "passed")
    results.update(path, [record("b", passed)])
    results.update(path, [record("a", {**passed, "smoke": "failed"})])
    # Every run is kept, oldest first; a later run of a target adds to it.
    results.update(path, [record("b", {**passed, "smoke": "failed"}, "2026-02-01")])
    loaded = results.load(path)
    assert [(r["target"], r["tested_on"]) for r in loaded] == [
        ("b", "2026-01-01"),
        ("a", "2026-01-01"),
        ("b", "2026-02-01"),
    ]
    assert path.read_text().startswith("# Managed by pinka (tests/distros/results.yml).")
    assert results.status(loaded[0]) == "passed"
    assert results.status(loaded[1]) == "failed: smoke"
    assert results.status(None) == "not tested"
    assert results.valid_until(loaded[0]) == "2026-04-01"
    # The latest run of each target decides.
    latest = results.latest(loaded)
    assert results.status(latest["b"]) == "failed: smoke"
    assert results.status(latest["a"]) == "failed: smoke"
    # By date, also in a file whose order a merge changed; of runs on the same
    # day, the one written last.
    assert results.latest([loaded[2], loaded[0]])["b"] is loaded[2]
    # Runs on aarch64 (experimental) are kept but do not count; a record
    # without arch ran on x86_64.
    arm = {**record("b", passed, "2026-03-01"), "arch": "aarch64"}
    assert results.latest([*loaded, arm])["b"] is loaded[2]
    assert results.latest([*loaded, arm], arch="aarch64") == {"b": arm}
    x86 = {**record("b", passed, "2026-03-01"), "arch": "x86_64"}
    assert results.latest([*loaded, arm, x86])["b"] is x86
    same_day = record("b", passed, "2026-02-01")
    assert results.latest([*loaded, same_day])["b"] is same_day
    assert results.latest([same_day, loaded[2]])["b"] is loaded[2]
    committed = results.load(INFRA / "tests" / "distros" / "results.yml")
    ids = {t.id for t in target_file().targets}
    assert {r["target"] for r in committed} <= ids


def run_cli(argv: list[str], runner: Callable[..., Result] | None = None) -> int:
    return cli.main(argv, run=runner or (lambda argv, timeout=None: Result(tuple(argv), 1, "", "")))


def test_cli_refusals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(cli.AUTHKEY_ENV, raising=False)
    monkeypatch.setattr(cli, "host_arch", lambda: "x86_64")
    assert run_cli(["run", "--target", "debian-13"]) == 2
    assert cli.AUTHKEY_ENV in capsys.readouterr().err
    assert run_cli(["run", "--target", "nope"]) == 2
    assert "unknown target" in capsys.readouterr().err
    # Without image_aliases (or with a verify note) the aliases are unverified.
    doc = yaml.safe_load(cli.TARGETS.read_text(encoding="utf-8"))
    del doc["image_aliases"]
    unverified = tmp_path / "targets.yml"
    unverified.write_text(yaml.safe_dump(doc), encoding="utf-8")
    monkeypatch.setattr(cli, "TARGETS", unverified)
    assert run_cli(["run", "--target", "debian-13"]) == 2
    assert "VM image aliases are not verified" in capsys.readouterr().err
    assert run_cli(["run", "--target", "debian-13", "--accept-unverified-images"]) == 2
    assert cli.AUTHKEY_ENV in capsys.readouterr().err


def test_the_targets_file_has_verified_aliases_and_no_verify_note() -> None:
    # The harness runs without --accept-unverified-images.
    file = target_file()
    assert file.unverified is None
    assert file.verified_on and file.source == aliases.INDEX["images"]
    doc = yaml.safe_load((INFRA / "tests" / "distros" / "targets.yml").read_text())
    assert "verify" not in doc
    assert "TODO" + "(verify)" not in (INFRA / "tests" / "distros" / "targets.yml").read_text()


@pytest.mark.parametrize(("arch", "tier"), [("x86_64", "supported"), ("aarch64", "experimental")])
def test_a_targets_tier_on_the_vm_host(arch: str, tier: str) -> None:
    debian = next(t for t in target_file().targets if t.id == "debian-13")
    assert cli.tier(debian, arch) == tier


def test_cli_refuses_an_experimental_target_without_consent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(cli.AUTHKEY_ENV, raising=False)
    monkeypatch.setattr(cli, "host_arch", lambda: "aarch64")
    assert run_cli(["run", "--target", "debian-13"]) == 2
    err = capsys.readouterr().err
    assert "on this aarch64 host, the experimental tier holds: debian-13;" in err
    assert "--accept-experimental" in err
    # With the consent the run goes on to its next check.
    assert run_cli(["run", "--target", "debian-13", "--accept-experimental"]) == 2
    assert cli.AUTHKEY_ENV in capsys.readouterr().err


def test_cli_runs_an_experimental_target_with_consent_and_records_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from pinka_lockcheck import bundle  # noqa: PLC0415 - the package builder

    seen: list[tuple[str, str, str]] = []

    class Test:
        def __init__(self, target: Any, incus: Any, settings: Any, tier: str) -> None:
            self.target, self.settings, self.tier, self.kept = target, settings, tier, False

        def run(self) -> dict[str, Any]:
            seen.append((self.target.id, self.tier, self.settings.arch))
            return {
                "target": self.target.id,
                "arch": self.settings.arch,
                "tier": self.tier,
                "accept_experimental": self.tier == "experimental",
                "tested_on": "2026-12-03",
                "stages": dict.fromkeys(harness.STAGES, "passed"),
            }

    monkeypatch.setenv(cli.AUTHKEY_ENV, AUTHKEY)
    monkeypatch.setattr(cli, "host_arch", lambda: "aarch64")
    monkeypatch.setattr(cli, "lab_running", lambda run: False)
    monkeypatch.setattr(cli, "repo_archive", lambda directory: directory / "pinka.tar")
    monkeypatch.setattr(bundle, "build", lambda *_a, **_k: tmp_path / "package.tar.gz")
    monkeypatch.setattr(bundle, "check_package", lambda _package: [])
    monkeypatch.setattr(harness, "Test", Test)
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(results, "update", lambda _path, records: recorded.extend(records))
    monkeypatch.setattr(Incus, "ensure_project", lambda self: None)
    argv = ["run", "--target", "debian-13", "--target", "almalinux-9", "--accept-experimental"]
    argv += ["--out", str(tmp_path / "out")]
    # almalinux-9 has no VM image for aarch64: not run, so the run did not pass.
    assert run_cli(argv) == 1
    out = capsys.readouterr().out
    assert seen == [("debian-13", "experimental", "aarch64")]
    assert "== almalinux-9: not run: the remote has no VM image of" in out
    assert "for aarch64 (arches, verified on " in out
    assert [r["target"] for r in recorded] == ["debian-13"]
    # On an x86_64 host the same consent leaves a supported target supported.
    seen.clear()
    monkeypatch.setattr(cli, "host_arch", lambda: "x86_64")
    argv = ["run", "--target", "debian-13", "--accept-experimental", "--out", str(tmp_path / "o")]
    assert run_cli(argv) == 0
    assert seen == [("debian-13", "supported", "x86_64")]


def test_cli_with_only_imageless_targets_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(cli.AUTHKEY_ENV, raising=False)
    monkeypatch.setattr(cli, "host_arch", lambda: "x86_64")
    assert run_cli(["run", "--target", "opensuse-leap-15.6"]) == 1
    out = capsys.readouterr().out
    assert "opensuse-leap-15.6: not run: the remote has no VM image" in out


def test_cli_list(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli(["list"]) == 0
    out = capsys.readouterr().out
    assert "fedora-43" in out and "SELinux enforcing" in out


def test_cli_list_shows_each_targets_latest_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "results.yml"
    passed = dict.fromkeys(harness.STAGES, "passed")
    # The newest run is neither the first nor the last in the file: the list
    # orders by date, not by place.
    results.update(path, [record("debian-13", passed, "2026-11-01")])
    results.update(path, [record("debian-13", {**passed, "smoke": "failed"}, "2026-11-03")])
    results.update(path, [record("debian-13", passed, "2026-11-02")])
    # A later aarch64 run shows only on an aarch64 host.
    results.update(path, [{**record("debian-13", passed, "2026-11-04"), "arch": "aarch64"}])
    monkeypatch.setattr(cli, "RESULTS", path)
    monkeypatch.setattr(cli, "host_arch", lambda: "x86_64")
    assert run_cli(["list"]) == 0
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("debian-13 ")]
    assert line.endswith("failed: smoke (2026-11-03)"), line
    monkeypatch.setattr(cli, "host_arch", lambda: "aarch64")
    assert run_cli(["list"]) == 0
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("debian-13 ")]
    assert line.endswith("passed (2026-11-04)"), line


def test_lab_running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    active = lambda argv, timeout=None: Result(tuple(argv), 0, "", "")  # noqa: E731
    assert cli.lab_running(active) is Path("/etc/pinka/lab.json").exists()


# --- the CI fast lane -----------------------------------------------------------------------------


NO_SLEEP = lambda _seconds: None  # noqa: E731
PROFILE_OS = {
    "id": "debian",
    "version_id": "13",
    "codename": "trixie",
    "parent_release": "",
    "arch": "x86_64",
}
PROFILE = {
    "schema_version": 1,
    "provider": None,
    "family": "debian",
    "release_model": "fixed",
    "os": PROFILE_OS,
    "outcome": "unsupported",
    "overrides": {"force_unsupported": False},
}


class FakeDocker:
    """Answers docker and ansible-playbook for one fast-lane run."""

    def __init__(
        self,
        profile: dict[str, Any] | None = None,
        ansible_rc: int = 0,
        preflight_crash: str = "",
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.profile = PROFILE if profile is None else profile
        self.ansible_rc = ansible_rc
        self.preflight_crash = preflight_crash
        self.boot = iter(["starting", "", "degraded"])

    def __call__(self, argv: Sequence[str], *, timeout: float | None = None) -> Result:
        args = tuple(argv)
        self.calls.append(args)
        out, rc = "", 0
        if args[0] == "ansible-playbook":
            rc, out = self.ansible_rc, "localhost : ok=10 changed=4 unreachable=0 failed=0"
        elif args[1] == "exec" and "is-system-running" in args:
            out = next(self.boot)
        elif args[1] == "exec" and args[3] == "sh":
            out = "/usr/bin/python3\n"
        elif args[1] == "exec" and "pinka_preflight" in args:
            if self.preflight_crash:
                return Result(args, 1, "", self.preflight_crash)
            rc, out = 20, json.dumps(self.profile)
        return Result(args, rc, out, "")


def test_check_mode_run(tmp_path: Path) -> None:
    """The required run: the provider-agnostic roles, nothing skipped."""
    fake = FakeDocker()
    printed: list[str] = []
    rc = checkmode.main("debian_13", fake, tmp_path, write=printed.append, sleep=NO_SLEEP)
    assert rc == 0
    verbs = [c[1] if c[0] == "docker" else c[0] for c in fake.calls]
    assert verbs[:3] == ["build", "rm", "run"]
    assert verbs[-2:] == ["ansible-playbook", "rm"]
    build = fake.calls[0]
    lock = yaml.safe_load((INFRA / "versions.lock.yml").read_text())
    pinned = lock["containers"]["ci_images"]["debian_13"]
    assert f"BASE={pinned['image']}@{pinned['digest']}" in build
    play = next(c for c in fake.calls if c[0] == "ansible-playbook")
    assert "--check" in play and play[-1].endswith("ansible/check-mode.yml")
    # The trees the play reads on the target go to the same paths as on the controller,
    # outside /tmp, a tmpfs that docker cp cannot write into.
    mkdir = next(i for i, c in enumerate(fake.calls) if c[1:2] == ("exec",) and c[3] == "mkdir")
    assert {"/opt/pinka-ci", str(INFRA / "tools")} <= set(fake.calls[mkdir][4:])
    copies = [c[-1] for c in fake.calls if c[:2] == ("docker", "cp")]
    assert copies == [
        f"pinka-ci-debian-13:{INFRA / 'preflight'}",
        f"pinka-ci-debian-13:{INFRA / 'tools' / 'pinka-lab'}",
        "pinka-ci-debian-13:/opt/pinka-ci/host-profile.json",
    ]
    assert verbs.index("cp") > mkdir
    preflight = next(c for c in fake.calls if "pinka_preflight" in c)
    assert preflight[preflight.index("--srv-path") + 1] == "/srv/pinka" and "--offline" in preflight
    assert preflight[preflight.index("--nvidia-driver") + 1] == "auto"  # example-machine's
    stored = json.loads((tmp_path / "debian_13-host-profile.json").read_text())
    assert stored == PROFILE  # preflight_gate compares its own run with this file
    variables = json.loads((tmp_path / "debian_13-vars.json").read_text())
    profile = variables["host_profile"]
    assert profile["provider"] == "baremetal"  # treated like bare metal
    assert profile["overrides"]["force_unsupported"] is True  # a container is unsupported
    assert variables["ansible_python_interpreter"] == "/usr/bin/python3"
    assert "pinka_python" not in variables  # bootstrap's CPython path, linked to the container's
    link = next(c for c in fake.calls if c[1:2] == ("exec",) and c[3] == "ln")
    assert link[-2:] == ("/usr/bin/python3", "/opt/pinka/python/bin/python3")
    assert variables["machine"] == "example-machine"
    bootstrap = variables["pinka_bootstrap"]
    assert bootstrap["profile_path"] == "/opt/pinka-ci/host-profile.json"
    assert bootstrap["offline"] is True and bootstrap["refresh_profile"] is False
    vault = json.loads((tmp_path / "debian_13-vault.json").read_text())
    assert vault["vault_restic_repository"] == "/var/backups/pinka-restic"
    assert set(vault) == set(yaml.safe_load(checkmode.VAULT_EXAMPLE.read_text()))
    assert "platform" not in json.loads((tmp_path / "debian_13-vars.json").read_text())
    inventory = (tmp_path / "debian_13-inventory.ini").read_text()
    assert inventory.split() == [
        "localhost",
        "ansible_connection=community.docker.docker",
        "ansible_host=pinka-ci-debian-13",
    ]
    assert play[play.index("--inventory") + 1] == str(tmp_path / "debian_13-inventory.ini")
    assert "--skip-tags" not in play  # the required run skips nothing
    assert printed[0].startswith("== debian_13 (required): docker.io/library/debian@sha256:")
    assert not [line for line in printed if line.startswith("-- skipping")]
    assert not list(tmp_path.glob("*-extended-summary.md"))


def test_required_play_is_the_provider_agnostic_roles() -> None:
    """The roles base, users_groups, ssh and layout, in check mode only."""
    plays = yaml.safe_load(checkmode.REQUIRED_PLAYBOOK.read_text())
    assert len(plays) == 1
    roles = [task["ansible.builtin.import_role"]["name"] for task in plays[0]["tasks"]]
    assert roles == ["platform_facts", *checkmode.REQUIRED_ROLES]
    # First the control-character check (it changes nothing), then the
    # check-mode assertion, before any role.
    assert plays[0]["pre_tasks"][0]["pinka_input_check"] == {}
    assert "ansible_check_mode" in plays[0]["pre_tasks"][1]["ansible.builtin.assert"]["that"]
    assert not set(checkmode.REQUIRED_ROLES) & set(checkmode.SOURCED_ROLES)


FEDORA_PROFILE: dict[str, Any] = {
    **PROFILE,
    "family": "redhat",
    "os": {
        "id": "fedora",
        "version_id": "44",
        "codename": "",
        "parent_release": "",
        "arch": "x86_64",
    },
}
ALMALINUX_PROFILE = {
    **FEDORA_PROFILE,
    "os": {**FEDORA_PROFILE["os"], "id": "almalinux", "version_id": "9.6"},
}


def test_check_mode_extended_skips_nothing_where_every_source_is_verified() -> None:
    # make lock-pins verified Tailscale and Incus on the apt releases, every
    # sourced component on Fedora.
    assert checkmode.unverified_roles(PROFILE) == {}
    assert checkmode.unverified_roles(FEDORA_PROFILE) == {}
    noble = {"id": "ubuntu", "version_id": "24.04", "codename": "noble"}
    for arch in ("x86_64", "aarch64"):
        assert checkmode.unverified_roles({**PROFILE, "os": {**noble, "arch": arch}}) == {}


def test_check_mode_refuses_a_package_without_a_version_for_the_architecture() -> None:
    # Zabbly's Incus has a version per architecture, Docker's one version serves any.
    riscv = {**PROFILE, "os": {**PROFILE_OS, "arch": "riscv64"}}
    refused = checkmode.unverified_roles(riscv)
    assert set(refused) == {"incus"}
    assert "for aarch64, x86_64 only, not for this host's riscv64" in refused["incus"]
    without = {**PROFILE, "os": {k: v for k, v in PROFILE_OS.items() if k != "arch"}}
    with pytest.raises(checkmode.CheckModeError, match=r"no architecture \(os\.arch\)"):
        checkmode.unverified_roles(without)


@pytest.mark.parametrize("ansible_rc", [0, 2])
def test_check_mode_extended(tmp_path: Path, ansible_rc: int) -> None:
    """The extended run: the whole play; skipped components are listed as not tested."""
    fake = FakeDocker(profile=ALMALINUX_PROFILE, ansible_rc=ansible_rc)
    printed: list[str] = []
    step_summary = tmp_path / "step-summary.md"
    step_summary.write_text("earlier step\n")
    out = tmp_path / "out"
    rc = checkmode.main(
        "almalinux_9",
        fake,
        out,
        extended=True,
        commit="0" * 40,
        summary=step_summary,
        write=printed.append,
        sleep=NO_SLEEP,
    )
    assert rc == ansible_rc
    play = next(c for c in fake.calls if c[0] == "ansible-playbook")
    assert "--check" in play and play[-1].endswith("ansible/site.yml")
    # The reference platform is enabled as in the test VMs, with placeholder secrets.
    variables = json.loads((out / "almalinux_9-vars.json").read_text())
    assert variables["platform"] == {
        "path": "tests/reference-platform",
        "ref": "0" * 40,
        "repo": "file:///root/pinka",
    }
    assert variables["content"]["cases"]["path"] == "tests/reference-platform-cases"
    vault = json.loads((out / "almalinux_9-vault.json").read_text())
    assert {"refplat_ctl", "refplat_migrator"} <= set(vault["vault_postgres_passwords"])
    assert vault["vault_platform_secrets"] == {"ctl": {"api-token": checkmode.PLACEHOLDER}}
    refused = checkmode.unverified_roles(ALMALINUX_PROFILE)
    assert set(refused) == {"incus"}  # no Incus build for EL 9 (a known limit)
    skipped = play[play.index("--skip-tags") + 1].split(",")
    assert skipped == sorted(refused)
    assert printed[0].startswith("== almalinux_9 (extended): ")
    assert [line.split()[2] for line in printed if line.startswith("-- skipping")] == [
        f"{role}," for role in skipped
    ]
    text = (out / "almalinux_9-extended-summary.md").read_text()
    assert step_summary.read_text() == "earlier step\n" + text + "\n"  # appended
    assert printed[-1] == text
    assert "non-blocking" in text
    for role in skipped:
        rows = [line for line in text.splitlines() if line.startswith(f"| `{role}` |")]
        assert len(rows) == 1 and "| SKIPPED, not tested |" in rows[0]
        assert "pass" not in rows[0].lower()  # never reported as passing
    assert f"Components skipped, not tested: **{len(skipped)}**" in text
    expected = (
        "passed" if ansible_rc == 0 else f"failed (ansible-playbook exit status {ansible_rc})"
    )
    assert f"Roles that ran: **{expected}**" in text


def test_extended_summary_escapes_table_cells() -> None:
    text = checkmode.extended_summary("x", {"incus": "a | b"}, 0)
    assert "| `incus` | SKIPPED, not tested | a \\| b |" in text
    assert "Components skipped, not tested: **0**" in checkmode.extended_summary("x", {}, 0)


def test_unverified_roles() -> None:
    """The fast lane skips exactly the roles the play would refuse on the release."""
    refused = checkmode.unverified_roles(PROFILE)
    assert set(refused) <= set(checkmode.SOURCED_ROLES)
    sources = yaml.safe_load((INFRA / "ansible" / "component-sources.yml").read_text())
    for role, component in checkmode.SOURCED_ROLES.items():
        entry = (
            sources["components"][component].get("debian")
            or sources["components"][component]["default"]
        )
        repo = sources["repositories"].get(entry.get("repo", ""), {})
        if "verify" in entry or "verify" in repo:
            assert role in refused, role
    rolling = {
        **PROFILE,
        "family": "archlinux",
        "release_model": "rolling",
        "os": {"id": "arch", "arch": "x86_64"},
    }
    assert all("pins" not in reason for reason in checkmode.unverified_roles(rolling).values())
    with pytest.raises(checkmode.CheckModeError, match="no release identity"):
        checkmode.unverified_roles({**PROFILE, "os": {"id": "debian", "codename": "nope"}})
    with pytest.raises(checkmode.CheckModeError, match="no supported family"):
        checkmode.unverified_roles({**PROFILE, "family": "gentoo"})


def test_check_mode_failures(tmp_path: Path) -> None:
    printed: list[str] = []
    assert (
        checkmode.main(
            "no_such_image", FakeDocker(), tmp_path, write=printed.append, sleep=NO_SLEEP
        )
        == 2
    )
    assert "no containers.ci_images.no_such_image" in printed[-1]
    broken = FakeDocker(profile={"error": "x"})
    assert checkmode.main("debian_13", broken, tmp_path, write=printed.append, sleep=NO_SLEEP) == 2
    assert "no host profile" in printed[-1]
    assert broken.calls[-1][:2] == ("docker", "rm")  # removed although it failed
    crash = FakeDocker(preflight_crash="No module named pinka_preflight")
    assert checkmode.main("debian_13", crash, tmp_path, write=printed.append, sleep=NO_SLEEP) == 2
    assert "exit status 1" in printed[-1] and "No module named pinka_preflight" in printed[-1]
    assert (
        checkmode.main(
            "debian_13", FakeDocker(ansible_rc=2), tmp_path, write=printed.append, sleep=NO_SLEEP
        )
        == 2
    )


def test_every_family_has_a_ci_image() -> None:
    lock = yaml.safe_load((INFRA / "versions.lock.yml").read_text())
    images = lock["containers"]["ci_images"]
    families = {
        "debian": {"ubuntu_2604", "ubuntu_2404", "debian_13"},
        "redhat": {"fedora_44", "almalinux_9"},
        "suse": {"opensuse_leap_156"},
        "archlinux": {"archlinux"},
    }
    assert set(images) == set().union(*families.values())
    for name in ("ci.yml", "check-mode-extended.yml"):
        workflow = (INFRA / ".github" / "workflows" / name).read_text()
        for key in images:
            assert f"image: {key}" in workflow, (name, key)


def test_cli_refuses_without_a_release_package(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The VMs bootstrap from a release package of HEAD; no package, no test.
    from pinka_lockcheck import bundle  # noqa: PLC0415 - the package builder

    def refused(*_args: object, **_kwargs: object) -> Path:
        raise bundle.PackageError("ansible.posix 2.2.2: download failed: HTTP 503")

    monkeypatch.setenv(cli.AUTHKEY_ENV, AUTHKEY)
    monkeypatch.setattr(cli, "lab_running", lambda run: False)
    monkeypatch.setattr(cli, "host_arch", lambda: "x86_64")
    monkeypatch.setattr(bundle, "build", refused)
    argv = ["run", "--target", "debian-13"]
    assert run_cli(argv) == 2
    assert "refused: the release package of HEAD: ansible.posix 2.2.2" in capsys.readouterr().err


@pytest.mark.parametrize(
    "target", ["test-distros", "test-distros-images", "check-mode", "check-mode-extended"]
)
def test_every_make_target_finds_the_packages_the_cli_imports(target: str) -> None:
    # The CI of e525a1e: check-mode's PYTHONPATH lacked tools/lockcheck, which
    # the CLI imports. Each target's own command line must import it.
    dry = subprocess.run(
        ["make", "-n", target, "CI_IMAGE=debian_13"],
        cwd=INFRA,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    line = next(x for x in dry.splitlines() if "-m pinka_test_distros" in x)
    path = next(w for w in shlex.split(line) if w.startswith("PYTHONPATH="))
    env = {**os.environ, "PYTHONPATH": path.removeprefix("PYTHONPATH=")}
    done = subprocess.run(
        [sys.executable, "-c", "import pinka_test_distros.cli"],
        cwd=INFRA,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


# Sizes as Incus writes them (``10GiB``), in GiB.
SIZE_UNITS = {"GiB": 1.0, "TiB": 1024.0, "MiB": 1 / 1024}
# The guest's MemTotal is below the assigned memory by what the kernel reserves
# (its own image, page tables, a crash kernel); preflight compares MemTotal.
KERNEL_RESERVE_GIB = 2
# The system's own files on the root disk besides /var/lib and /srv/pinka.
SYSTEM_GIB = 20


def _gib(size: str) -> float:
    number, unit = size[:-3], size[-3:]
    return float(number) * SIZE_UNITS[unit]


def test_every_target_meets_the_requirement_of_what_it_installs(tmp_path: Path) -> None:
    # The VMs are sized to the requirement preflight
    # computes for the CI answers, never below its minimums
    # (preflight's thresholds are never lowered for tests).
    matrix = yaml.safe_load((INFRA / "preflight" / "support-matrix.yml").read_text())
    data = requirements.load_requirements()
    ci = answers_mod.Answers.from_dict(yaml.safe_load((INFRA / "tests/answers/ci.yml").read_text()))
    # The researchers go to group_vars (the installer writes them there).
    variables = {
        **hostvars.host_vars(ci),
        "researchers": [{"name": r.name} for r in ci.researchers],
    }
    plan = plan_mod.plan(data["defaults"], variables, {"models": []})
    for path in ("var/lib", "srv"):
        (tmp_path / path).mkdir(parents=True)
    df = f"Mounted on Type 1B-blocks Avail\n/ ext4 {2**50} {2**45}\n"
    runner = FixtureRunner(
        {
            "commands": {
                f"df --output=target,fstype,size,avail -B1 {path}": {"stdout": df}
                for path in ("/", "/var/lib", "/srv")
            }
        }
    )
    needed = requirements.compute(
        data,
        plan,
        "ci",
        minimums=matrix["minimums"],
        features={"gpu_inference": False, "gpu_training": False, "vm_targets": True},
        memory_gib=None,
        fs=FileSystem(str(tmp_path)),
        runner=runner,
        machine="x86_64",
    )
    (disk,) = needed.disks  # one file system in a VM
    threads = matrix["minimums"]["cpu_threads"]["required"]
    for target in targets.load(cli.TARGETS).targets:
        assert target.cpus >= threads, target.id
        assert _gib(target.memory) >= needed.required_gib + KERNEL_RESERVE_GIB, target.id
        assert _gib(target.disk) >= disk.required_gib + SYSTEM_GIB, target.id
    # The defaults sit at these values: a change of the estimates shows here.
    assert (needed.required_gib, disk.required_gib) == (8.0, 177.2)
    # The Incus pool: bench 40.98 (2 VM targets with probe clients) + build 32.98
    # (2 build instances with their VM state) + one researcher's 20 + one image
    # volume of 3 GiB + 2 + 1 + 20, rounded up.
    assert needed.pool["required_gib"] == 120
    # The CPU-only training flow runs: its job fits the computed cap's floor.
    assert (needed.switches.serves, needed.switches.runs) == (False, "cpu")
    assert needed.switches.memory_max_gib == data["training_cap"]["floor_gib"] == 4
