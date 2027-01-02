"""Tests for the pinka_uninstall module.

The module runs on the target's Python, which is 3.9 in the check-mode
containers of the Red Hat family, so these tests are unittest-style and also
run on CPython 3.9 (``make test-py39``). Each test builds a host: files below
a temporary root and the commands' answers.
"""

from __future__ import annotations

import ast
import itertools
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, ClassVar, Union
from unittest import mock

import pinka_uninstall as mod

# The Debian family's commands (roles/uninstall/vars/debian.yml; test_uninstall.py
# checks that this copy equals the file, which plain CPython 3.9 cannot read).
DEBIAN: dict[str, Any] = {
    "list": ["dpkg-query", "-W", "-f", "${Package}\t${Version}\t${db:Status-Status}\n"],
    "test_remove": ["dpkg", "--dry-run", "--purge"],
    "remove": ["dpkg", "--purge"],
    "remove_keeping_config": ["dpkg", "--remove"],
    "conffiles": ["dpkg-query", "-W", "-f", "${Conffiles}\n"],
    "purge_deletes": {
        "incus-base": [
            "/var/lib/incus",
            "/var/cache/incus",
            "/var/log/incus",
            "/var/lib/incus-lxcfs",
        ],
        "tailscale": ["/var/lib/tailscale"],
    },
    "masked_on_remove": {"tailscale": ["tailscaled.service"]},
    "blocked": r"dependency problems prevent removal of (?P<package>[^\s:]+)",
    "provides": [],
    "unneeded": ["apt-get", "--simulate", "autoremove"],
    "unneeded_none": 0,
    "unneeded_line": r"^Remv (?P<package>\S+)",
    "hold_method": "apt_preferences",
    "hold_file": "/etc/apt/preferences.d/pinka-pins",
    "holds_list": [],
    "unhold": [],
    "lock_file": "",
    "repo_globs": ["/etc/apt/sources.list.d/pinka-*", "/etc/apt/keyrings/pinka-*"],
    "rpm_keys": False,
    "initramfs": ["update-initramfs", "-u", "-k", "all"],
    "sshd": "/usr/sbin/sshd",
    "ssh_service": "ssh",
}
Answer = Union["tuple[int, str, str]", Callable[[Sequence[str]], "tuple[int, str, str]"]]


class FakeHost:
    """Files below a root and the answers of the commands; records every call."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.answers: list[tuple[tuple[str, ...], Answer]] = []
        self.calls: list[list[str]] = []
        self.commands = {"systemctl", "docker", "incus", "nft", "iptables", "tailscale", "ip"}
        self.file("etc/passwd", "root:x:0:0:root:/root:/bin/bash\n")
        self.file("etc/group", "root:x:0:\n")

    @staticmethod
    def parents(path: Path) -> None:
        """Create a path's missing parents 0755, whatever the process's umask."""
        old = os.umask(0o022)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        finally:
            os.umask(old)

    def file(self, name: str, text: str = "", mode: int = 0o644) -> Path:
        path = self.root / name.lstrip("/")
        self.parents(path)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def link(self, name: str, target: str) -> None:
        path = self.root / name.lstrip("/")
        self.parents(path)
        path.symlink_to(target)

    def answer(self, *prefix: str, rc: int = 0, out: str = "", err: str = "") -> None:
        self.answers.insert(0, (prefix, (rc, out, err)))

    def answer_with(
        self, *prefix: str, call: Callable[[Sequence[str]], tuple[int, str, str]]
    ) -> None:
        self.answers.insert(0, (prefix, call))

    def run(self, argv: Sequence[str]) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        for prefix, answer in self.answers:
            if tuple(argv[: len(prefix)]) == prefix:
                return answer(argv) if callable(answer) else answer
        return 1, "", f"{argv[0]}: not answered in this test"

    def ran(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if tuple(c[: len(prefix)]) == prefix]


def answer_the_guard(fake: FakeHost) -> set[str]:
    """Answer the guard's bind mounts and stops; returns the paths mounted read-only now."""
    readonly: set[str] = set()

    def remount(argv: Sequence[str]) -> tuple[int, str, str]:
        readonly.add(argv[-1])
        return 0, "", ""

    def umount(argv: Sequence[str]) -> tuple[int, str, str]:
        readonly.discard(argv[-1])
        return 0, "", ""

    fake.answer("mount", "--bind", rc=0)
    fake.answer_with("mount", "-o", "remount,bind,ro", call=remount)
    fake.answer_with("umount", call=umount)
    fake.answer("systemctl", "stop", rc=0)
    return readonly


class FakeDpkg:
    """dpkg with maintainer scripts that delete data paths, as some packages' scripts do.

    ``scripts`` names, per package, what its script deletes on ``--remove``
    (and so on ``--purge`` too) and on ``--purge`` only. A path below a
    read-only mount survives, as on a host. As the real dpkg it refuses to
    remove a package that a package staying installed requires (``REQUIRES``),
    and lists a removed package that has configuration files or a purge script
    as config-files until it is purged.
    """

    REQUIRES: ClassVar[dict[str, str]] = {"incus": "incus-base", "incus-base": "incus-client"}

    def __init__(
        self,
        fake: FakeHost,
        installed: set[str],
        scripts: dict[str, dict[str, list[str]]],
        readonly: set[str],
        conffiles: dict[str, list[str]] | None = None,
    ) -> None:
        self.fake, self.installed, self.scripts, self.readonly = fake, installed, scripts, readonly
        self.conffiles = conffiles or {}
        self.configured: set[str] = set()
        fake.answer_with("dpkg-query", call=self.listing)
        fake.answer_with("dpkg-query", "-W", "-f", "${Conffiles}\n", call=self.conffile_lines)
        fake.answer_with("dpkg", "--dry-run", "--purge", call=self.dry_run)
        fake.answer_with("dpkg", "--purge", call=self.remove)
        fake.answer_with("dpkg", "--remove", call=self.remove)
        fake.answer("apt-get", "--simulate", "autoremove", rc=0)

    def listing(self, argv: Sequence[str]) -> tuple[int, str, str]:
        states = dict.fromkeys(self.configured, "config-files")
        states.update(dict.fromkeys(self.installed, "installed"))
        return 0, "".join(f"{n}\t1\t{s}\n" for n, s in sorted(states.items())), ""

    def required(self, names: Sequence[str]) -> list[str]:
        """The given packages that one staying installed requires."""
        going = set(names) & self.installed
        blocked: list[str] = []
        while True:
            more = [
                needs
                for name, needs in self.REQUIRES.items()
                if name in self.installed - going and needs in going
            ]
            if not more:
                return blocked
            blocked += more
            going -= set(more)

    def problems(self, blocked: Sequence[str]) -> tuple[int, str, str]:
        message = "dpkg: dependency problems prevent removal of {}:\n"
        return int(bool(blocked)), "", "".join(message.format(n) for n in blocked)

    def dry_run(self, argv: Sequence[str]) -> tuple[int, str, str]:
        return self.problems(self.required(argv[3:]))

    def conffile_lines(self, argv: Sequence[str]) -> tuple[int, str, str]:
        """dpkg-query's Conffiles field: " <path> <md5>[ obsolete]" per file."""
        return 0, "".join(f" {line}\n" for line in self.conffiles.get(argv[-1], [])), ""

    def remove(self, argv: Sequence[str]) -> tuple[int, str, str]:
        purge = argv[1] == "--purge"
        blocked = self.required(argv[2:])
        for name in argv[2:]:
            if name in blocked or name not in self.installed | self.configured:
                continue
            script = self.scripts.get(name, {})
            for path in script.get("remove", []) + (script.get("purge", []) if purge else []):
                real = str(self.fake.root / path.lstrip("/"))
                if not any(real == r or real.startswith(r + "/") for r in self.readonly):
                    shutil.rmtree(real, ignore_errors=True)
            self.installed.discard(name)
            self.configured.discard(name)
            if not purge and (self.conffiles.get(name) or script.get("purge")):
                self.configured.add(name)
        return self.problems(blocked)


def make_host(fake: FakeHost) -> mod.Host:
    host = mod.Host(fake.run, str(fake.root))
    host.has = lambda command: command in fake.commands  # type: ignore[method-assign]
    return host


def record(**added: Any) -> dict[str, Any]:
    """An install record as the install_record module writes it."""
    base: dict[str, Any] = {
        "components": {},
        "changed": {},
        "packages": [],
        "holds": [],
        "accounts": [],
        "groups": [],
        "tailscale_serve": [],
        "repo_keys": [],
        "incus_objects": [],
        "closed_access": [],
        "memberships": [],
        "keys": [],
    }
    base.update(added)
    return {
        "schema_version": 1,
        "created_at": "2026-10-01T00:00:00Z",
        "legacy": False,
        "preexisting": {
            "components": {},
            "access": {},
            "packages": {"bash": "5.2", "openssh-server": "9.6"},
            "units_enabled": ["ssh.service"],
            "units_masked": [],
            "users": ["root", "owner1"],
            "groups": {"root": [], "owner1": [], "docker": []},
            "files": {"/etc/ssh/sshd_config": "Port 22\n"},
            "file_modes": {
                "/etc/ssh/sshd_config": {"mode": "0600", "owner": "root", "group": "root"}
            },
        },
        "added": base,
    }


def params(fake: FakeHost, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "state": "plan",
        "root": str(fake.root),
        "machine": "lab1",
        "purge_data": False,
        "remove_components": [],
        "family": DEBIAN,
        "component_packages": {
            "docker": ["docker-ce", "containerd.io"],
            "tailscale": ["tailscale"],
        },
        "session": {},
        "opt_existed": True,
        "plan_file": "/run/pinka-uninstall/plan.json",
        "plan_text": "/run/pinka-uninstall/plan.txt",
        "report_file": "/var/log/pinka-uninstall/r.json",
        "results": [],
        "started_at": "2026-10-22T10:00:00Z",
        "log_file": "/var/log/pinka-bootstrap/x.log",
    }
    base.update(overrides)
    return base


def plan_of(fake: FakeHost, **overrides: Any) -> dict[str, Any]:
    ctx = mod.Context(make_host(fake), params(fake, **overrides))
    return mod.build_plan(ctx)


def named(plan: dict[str, Any], kind: str) -> dict[str, dict[str, Any]]:
    return {i["name"]: i for i in plan["items"] if i["kind"] == kind}


def home_line(fake: FakeHost, action: str, home: str = "/home/researcher1") -> str:
    """The follow-up that names researcher1's home, which stays: no command."""
    owner = (fake.root / home.lstrip("/")).lstat().st_uid
    look = "uninstall never deletes a home. Look inside it before you remove it by hand"
    if action == "remove":
        return (
            f"The home {home} of the removed account researcher1 stays (owner UID {owner}; the "
            f"account's UID was 1001): {look}. Until it is gone, an account given UID 1001 "
            "later owns it."
        )
    return (
        f"The home {home} of researcher1 stays with the locked account (owner UID {owner}): {look}."
    )


def full_install(fake: FakeHost) -> None:
    """A full lab pinka installed whole: its Docker, Incus and tailnet node, a platform."""
    fake.file(
        "var/lib/pinka/install-record.json",
        json.dumps(
            record(
                components={"docker": True, "incus": True, "tailscale": True},
                packages=[
                    "docker-ce",
                    "containerd.io",
                    "incus",
                    "tailscale",
                    "jq",
                    "/usr/bin/curl",
                ],
                holds=["docker-ce"],
                accounts=["pinka-build", "researcher1"],
                groups=["pinka", "pinka-admin"],
                memberships=[{"user": "owner1", "group": "pinka"}],
                keys=[{"user": "owner1", "key": "ssh-ed25519 AAAAC3Nz example-key-1"}],
                tailscale_serve=["https:443"],
                closed_access=["tcp/8080"],
                changed={"timezone": "Europe/Example", "sysctl:net.ipv4.ip_forward": "0"},
            )
        ),
        0o600,
    )
    fake.file(
        "etc/pinka/lab.json",
        json.dumps(
            {
                "pinka_root": "/srv/pinka",
                "containers": {"pinka-postgres": "docker.io/library/postgres@sha256:" + "1" * 64},
                "gpu": {"image": "docker.io/nvidia/cuda@sha256:" + "2" * 64},
                "backup": {"configured": True},
                "accounts": {"researchers": ["researcher1"]},
            }
        ),
    )
    fake.file(
        "etc/pinka/platform/active.json",
        json.dumps(
            {
                "name": "refplat",
                "names": {
                    "accounts_groups": ["refplat-api", "refplat-migrate", "refplat-db"],
                    "units": ["refplat-api"],
                    "commands": ["refplat"],
                },
            }
        ),
    )
    fake.file(
        "etc/passwd",
        "root:x:0:0:root:/root:/bin/bash\n"
        "owner1:x:1000:1000::/home/owner1:/bin/bash\n"
        "researcher1:x:1001:1001::/home/researcher1:/bin/bash\n"
        "pinka-build:x:990:990::/var/lib/pinka/pinka-build:/usr/sbin/nologin\n"
        "refplat-api:x:60578:985:service api:/var/lib/pinka/refplat-api:/usr/sbin/nologin\n",
    )
    fake.file(
        "etc/group",
        "root:x:0:\nowner1:x:1000:\nresearcher1:x:1001:\npinka:x:1002:owner1,researcher1\n"
        "pinka-admin:x:1003:researcher1\npinka-build:x:990:\nrefplat-api:x:985:\nrefplat-db:x:984:\n"
        "docker:x:983:\n",
    )
    fake.file(
        "etc/shadow",
        "root:*:20000:0:99999:7:::\n"
        "owner1:$6$example$hash:20000:0:99999:7:::\n"
        "researcher1:$6$example$hash1:20000:0:99999:7:::\n"
        "pinka-build:!:20000::::::\n"
        "refplat-api:!:20000::::::\n",
        0o600,
    )
    fake.file("home/researcher1/.profile", "")
    fake.file(
        "home/owner1/.ssh/authorized_keys",
        "ssh-ed25519 AAAAC3Nz owner-key\nssh-ed25519 AAAAC3Nz example-key-1\n",
        0o600,
    )
    for unit in (
        "pinka-lab.target",
        "pinka-platform.target",
        "pinka-core.service",
        "pinka-backup.timer",
        "pinka-services.slice",
        "pinka-gpu-job@.service",
        "refplat-api.service",
    ):
        fake.file(f"etc/systemd/system/{unit}", "[Unit]\n")
    fake.link(
        "etc/systemd/system/pinka-lab.target.wants/pinka-core.service",
        "/etc/systemd/system/pinka-core.service",
    )
    fake.file("etc/systemd/system/nvidia-cdi-refresh.service.d/50-pinka.conf", "[Service]\n")
    fake.file(
        "etc/ssh/sshd_config.d/10-pinka.conf", "Match Group pinka\n  PasswordAuthentication no\n"
    )
    fake.file("etc/ssh/sshd_config", "Include /etc/ssh/sshd_config.d/*.conf\nPort 22\n")
    fake.file("etc/sudoers.d/90-pinka-admin", "%pinka-admin ALL=(ALL:ALL) ALL\n", 0o440)
    fake.file(
        "etc/apt/preferences.d/pinka-pins",
        "# BEGIN pinka docker\nPackage: docker-ce\nPin: version 29\n"
        "Pin-Priority: 1001\n# END pinka docker\n",
    )
    fake.file("etc/apt/sources.list.d/pinka-docker-deb.sources", "Types: deb\n")
    fake.file("etc/apt/keyrings/pinka-docker-deb.asc", "key\n")
    fake.file("usr/local/bin/pinka", "#!/bin/sh\n")
    fake.link("usr/local/bin/restic", "/opt/pinka/restic/0.18.0/restic")
    fake.link("usr/local/bin/refplat", "/usr/local/lib/pinka/platform/cli/refplat")
    fake.file("usr/local/lib/pinka/x.py", "")
    fake.file("var/lib/pinka/git/deploy_key.pub", "ssh-ed25519 AAAA deploy\n")
    fake.file("var/lib/pinka/preflight/x.json", "{}")
    fake.file("srv/pinka/state/postgres/PG_VERSION", "18\n")
    fake.file("opt/pinka/bin/uv", "")
    fake.file("var/log/pinka-bootstrap/x.log", "")
    fake.answer(
        "dpkg-query",
        out="bash\t5.2\nopenssh-server\t9.6\ndocker-ce\t29\ncontainerd.io\t2\nincus\t6\ntailscale\t1.9\njq\t1.7\n",
    )
    fake.answer("docker", "info", out="ID\n")
    fake.answer(
        "docker",
        "ps",
        out=json.dumps(
            {
                "ID": "id-pinka-postgres",
                "Names": "pinka-postgres",
                "Labels": "com.docker.compose.project=pinka-core",
                "Image": "docker.io/library/postgres@sha256:" + "1" * 64,
            }
        )
        + "\n",
    )
    fake.answer_with(
        "docker", "container", "inspect", call=lambda argv: (0, json.dumps({"Id": argv[5]}), "")
    )
    fake.answer("docker", "volume", "ls", out="")
    fake.answer(
        "docker",
        "network",
        "ls",
        out=json.dumps(
            {"Name": "pinka-core_default", "Labels": "com.docker.compose.project=pinka-core"}
        )
        + "\n"
        + json.dumps({"Name": "bridge", "Labels": ""})
        + "\n",
    )
    fake.answer_with(
        "docker",
        "image",
        "inspect",
        call=lambda argv: (
            (0, "sha256:cafe\n", "") if "cuda" in argv[-1] else (0, "sha256:beef\n", "")
        ),
    )
    incus = {
        "/1.0": {"config": {}},
        "/1.0/projects?recursion=1": [
            {"name": "default"},
            {"name": "main", "description": "pinka official benchmark runs"},
            {"name": "user-1001"},
        ],
        "/1.0/instances?all-projects=true&recursion=1": [
            {"name": "t1", "project": "main"},
        ],
        "/1.0/images?all-projects=true&recursion=1": [
            {
                "fingerprint": "a" * 64,
                "project": "default",
                "properties": {"pinka.recipe_commit": "x"},
                "aliases": [{"name": "base/1"}],
            },
            {"fingerprint": "b" * 64, "project": "default", "properties": {}, "aliases": []},
        ],
        "/1.0/storage-pools?recursion=1": [
            {"name": "default"},
            {"name": "pool0", "description": "pinka instances"},
        ],
        "/1.0/storage-pools/default/volumes?all-projects=true&recursion=1": [],
        "/1.0/storage-pools/pool0/volumes?all-projects=true&recursion=1": [],
        "/1.0/profiles?project=main&recursion=1": [
            {"name": "default"},
            {"name": "target-container"},
        ],
        "/1.0/profiles?project=user-1001&recursion=1": [{"name": "default"}],
        "/1.0/networks?recursion=1": [
            {"name": "pinka-build0", "managed": True},
            {"name": "incusbr-1001", "managed": True},
            {
                "name": "r-abc",
                "managed": True,
                "description": "pinka run network (created by pinka-run-network)",
            },
            {"name": "eth0", "managed": False},
        ],
        "/1.0/network-acls?recursion=1": [
            {"name": "pinka-run-default", "used_by": ["/1.0/networks/r-abc"]}
        ],
        "/1.0/certificates?recursion=1": [
            {"name": "pinka-metrics", "fingerprint": "f" * 64},
            {"name": "owner-laptop", "fingerprint": "e" * 64},
        ],
    }
    for url, answer in incus.items():
        fake.answer("incus", "query", url, out=json.dumps(answer))
    fake.answer(
        "nft",
        "list",
        "tables",
        out="table inet pinka_filter\ntable inet pinka_access_guard\ntable inet owner_table\n",
    )
    fake.answer(
        "iptables",
        "-S",
        "DOCKER-USER",
        out="-N DOCKER-USER\n"
        "-A DOCKER-USER -i r-+ -j ACCEPT\n"
        "-A DOCKER-USER -o r-+ -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT\n"
        "-A DOCKER-USER -i owner0 -j ACCEPT\n"
        "-A DOCKER-USER -j RETURN\n",
    )
    fake.answer("ip", "-o", "link", "show", rc=1, err="Device does not exist")
    fake.answer("systemctl", "is-enabled", out="disabled\n")
    fake.answer("systemctl", "is-enabled", "docker.service", out="enabled\n")
    fake.answer("systemctl", "is-enabled", "ssh.service", out="enabled\n")


INSPECT = ("docker", "container", "inspect", "--format", "{{json .}}")


def other_containers(fake: FakeHost, *names: str, **details: Any) -> None:
    """Containers of somebody else's next to pinka's, each of the image ``cuda``."""
    _, out, _ = fake.run(["docker", "ps"])
    own = [line for line in out.splitlines() if "pinka-postgres" in line]
    other = [
        json.dumps({"ID": f"id-{n}", "Names": n, "Labels": "", "Image": "nginx"}) for n in names
    ]
    fake.answer("docker", "ps", out="\n".join([*own, *other]))
    for name in names:
        answer = json.dumps({"Name": name, "Image": "sha256:cafe", **details})
        fake.answer(*INSPECT, f"id-{name}", out=answer)


class StrangersTest(unittest.TestCase):
    """What is not pinka's in a Docker or an Incus pinka installed keeps that component."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)
        for path in ("var/lib/docker/volumes/metadata.db", "var/lib/incus/database/x"):
            self.fake.file(path)
        self.record = self.fake.root / "var/lib/pinka/install-record.json"
        self.recorded = json.loads(self.record.read_text())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def incus(self, url: str, answer: object) -> None:
        self.fake.answer("incus", "query", url, out=json.dumps(answer))

    def plans(self, **options: Any) -> list[dict[str, Any]]:
        """The plan without and with --purge-data."""
        options["component_packages"] = {
            **params(self.fake)["component_packages"],
            "incus": ["incus"],
        }
        options["component_repos"] = {"docker": ["docker-deb"], "incus": ["zabbly-incus-lts"]}
        return [plan_of(self.fake, purge_data=purge, **options) for purge in (False, True)]

    def stays(self, component: str, *named_in_it: str, **options: Any) -> None:
        """The component stays whole, with and without --purge-data, and the plan says for what."""
        title, data, package = {
            "docker": ("Docker Engine", "/var/lib/docker", "docker-ce"),
            "incus": ("Incus", "/var/lib/incus", "incus"),
        }[component]
        for plan in self.plans(**options):
            self.assertEqual(set(plan["keep_for_data"]), {component})
            why = plan["keep_for_data"][component]
            for words in named_in_it:
                self.assertIn(words, why)
            self.assertEqual(named(plan, "component")[title]["action"], "keep")
            self.assertEqual(named(plan, "component")[title]["reason"], why)
            self.assertNotIn(data, named(plan, "data"))
            self.assertEqual(named(plan, "package")[package]["action"], "keep")
            # The other component goes all the same.
            other = {"docker": "incus", "incus": "docker-ce"}[component]
            self.assertEqual(named(plan, "package")[other]["action"], "remove")

    def goes(self, component: str, data: str, **options: Any) -> None:
        plain, purged = self.plans(**options)
        self.assertEqual((plain["keep_for_data"], purged["keep_for_data"]), ({}, {}), component)
        self.assertEqual(named(purged, "data")[data]["action"], "remove")

    # Incus

    def test_a_lab_alone_in_its_incus_and_docker_goes(self) -> None:
        self.goes("incus", "/var/lib/incus")
        self.goes("docker", "/var/lib/docker")

    def test_a_project_of_somebody_elses_keeps_incus(self) -> None:
        projects = [{"name": "default"}, {"name": "webshop"}, {"name": "user-1001"}]
        self.incus("/1.0/projects?recursion=1", projects)
        self.incus("/1.0/instances?all-projects=true&recursion=1", [])
        # Also one without an instance: it may hold images, networks or profiles.
        self.stays(
            "incus",
            "the project webshop (no instance or volume)",
            "delete that yourself",
            "also with --purge-data",
        )
        self.incus(
            "/1.0/instances?all-projects=true&recursion=1",
            [{"name": n, "project": "webshop"} for n in ("shop2", "shop1")],
        )
        self.incus(
            "/1.0/storage-pools/default/volumes?all-projects=true&recursion=1",
            [{"name": "orders", "type": "custom", "project": "webshop"}],
        )
        self.stays("incus", "the project webshop (instances shop1, shop2; volume default/orders). ")
        # Pinka's own objects in it go all the same.
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(named(plan, "project")["user-1001"]["action"], "remove")
        self.assertNotIn("webshop", named(plan, "project"))

    def test_what_somebody_put_into_the_project_default_keeps_incus(self) -> None:
        instances = "/1.0/instances?all-projects=true&recursion=1"
        volumes = "/1.0/storage-pools/pool0/volumes?all-projects=true&recursion=1"
        pools = "/1.0/storage-pools?recursion=1"
        pool = {"name": "pool0", "description": "pinka instances"}
        self.incus(instances, [{"name": "mine", "project": "default"}])
        self.stays("incus", "the project default (instance mine)")
        self.incus(instances, [])
        image = {"name": "f" * 64, "type": "image", "project": "default"}
        self.incus(volumes, [image])
        self.goes("incus", "/var/lib/incus")
        self.incus(volumes, [image, {"name": "v", "type": "custom", "project": "default"}])
        self.stays("incus", "the project default (volume pool0/v)")
        self.incus(volumes, [])
        for url in ("/1.0/storage-pools/pool0/buckets/b", "/1.0/storage-pools/pool0/buckets/b?x=1"):
            self.incus(pools, [{"name": "default"}, {**pool, "used_by": [url]}])
            self.stays("incus", "the project default (bucket pool0/b)")
        # A profile of Incus's own is no work of anybody's.
        profile = "/1.0/profiles/default"
        self.incus(pools, [{"name": "default", "used_by": [profile]}, pool])
        self.goes("incus", "/var/lib/incus")

    def test_a_personal_project_is_pinkas_only_for_an_account_of_the_labs(self) -> None:
        # Anyone in the group incus gets one: owner1 (1000) is no researcher.
        for uid, whose in (("1000", "the host's"), ("4242", "nobody's")):
            projects = [{"name": "default"}, {"name": "user-1001"}, {"name": f"user-{uid}"}]
            self.incus("/1.0/projects?recursion=1", projects)
            networks = [{"name": f"incusbr-{u}", "managed": True} for u in ("1001", uid)]
            self.incus("/1.0/networks?recursion=1", networks)
            self.incus("/1.0/instances?all-projects=true&recursion=1", [])
            self.stays("incus", f"the project user-{uid} (no instance or volume)")
            plan = plan_of(self.fake, purge_data=True)
            going = {i["name"] for i in plan["items"] if i["action"] == "remove"}
            self.assertTrue({"user-1001", "incusbr-1001"} <= going, whose)
            self.assertFalse({f"user-{uid}", f"incusbr-{uid}"} & going, whose)
        # A host account that is a researcher of the lab has pinka's.
        lab = json.loads((self.fake.root / "etc/pinka/lab.json").read_text())
        lab["accounts"]["researchers"].append({"name": "owner1"})
        self.fake.file("etc/pinka/lab.json", json.dumps(lab))
        projects = [{"name": "default"}, {"name": "user-1000"}]
        self.incus("/1.0/projects?recursion=1", projects)
        self.incus("/1.0/profiles?project=user-1000&recursion=1", [])
        self.goes("incus", "/var/lib/incus")

    def test_without_a_record_the_named_incus_stays_for_others_too(self) -> None:
        self.record.unlink()
        self.incus("/1.0/projects?recursion=1", [{"name": "default"}, {"name": "webshop"}])
        self.incus("/1.0/instances?all-projects=true&recursion=1", [])
        for plan in self.plans(remove_components=["incus"]):
            self.assertIn("the project webshop (", plan["keep_for_data"]["incus"])
            self.assertEqual(named(plan, "package"), {"incus": named(plan, "package")["incus"]})
            self.assertEqual(named(plan, "package")["incus"]["action"], "keep")

    def test_a_network_and_an_acl_that_something_uses_stay(self) -> None:
        mark = mod.NAMES["incus"]["run_network_description"]
        shop = "/1.0/instances/shop?project=webshop"
        self.incus("/1.0/projects?recursion=1", [{"name": "default"}, {"name": "webshop"}])
        rules = [f"-A DOCKER-USER -i {n} -j ACCEPT" for n in ("r-+", "pinka-build0", "incusbr-+")]
        self.fake.answer("iptables", "-S", "DOCKER-USER", out="\n".join(rules))

        def planned(build: list[str], run: list[str], acl: list[str]) -> tuple[dict[str, str], int]:
            self.incus(
                "/1.0/networks?recursion=1",
                [
                    {"name": "pinka-build0", "managed": True, "used_by": build},
                    {"name": "r-abc", "managed": True, "description": mark, "used_by": run},
                ],
            )
            self.incus(
                "/1.0/network-acls?recursion=1", [{"name": "pinka-run-default", "used_by": acl}]
            )
            plan = plan_of(self.fake)
            found = {
                i["name"]: i["action"]
                for i in plan["items"]
                if i["phase"] == "incus" and i["kind"] in ("network", "acl")
            }
            return found, len(named(plan, "docker_user_rule"))

        names = ("pinka-build0", "r-abc", "pinka-run-default")
        own = ["/1.0/instances/t1?project=main"]
        run = ["/1.0/networks/r-abc"]
        self.incus("/1.0/projects?recursion=1", [*PINKAS, {"name": "webshop"}])
        for used, actions, rules_going in (
            ((own, own, run), ("remove", "remove", "remove"), 3),
            (([shop], [], run), ("keep", "remove", "remove"), 2),
            (([], [shop], run), ("remove", "keep", "keep"), 2),
            (([], [], [*run, shop]), ("remove", "remove", "keep"), 3),
        ):
            found, rules_planned = planned(*used)
            self.assertEqual(tuple(found[n] for n in names), actions, used)
            self.assertEqual(rules_planned, rules_going, used)

    # Docker

    def test_a_container_of_somebody_elses_keeps_docker(self) -> None:
        other_containers(self.fake, "owner-web", "owner-db")
        self.fake.file("etc/docker/daemon.json", "{}\n")
        self.stays("docker", "the containers owner-db, owner-web. ", "also with --purge-data")
        for plan in self.plans():
            # Pinka's own container goes, and its pin and repository stay with Docker.
            self.assertEqual(named(plan, "container")["pinka-postgres"]["action"], "remove")
            self.assertNotIn("owner-web", named(plan, "container"))
            self.assertEqual(named(plan, "hold")["docker"]["action"], "keep")
            self.assertEqual(set(a["action"] for a in named(plan, "repo_file").values()), {"keep"})
            self.assertNotEqual(
                named(plan, "file").get("/etc/docker/daemon.json", {}).get("action"), "remove"
            )
            self.assertNotIn("docker.service", named(plan, "unit_state"))

    def test_a_volume_of_somebody_elses_keeps_docker(self) -> None:
        volume = {"Name": "shopdata", "Labels": "", "Driver": "local"}
        self.fake.answer("docker", "volume", "ls", out=json.dumps(volume))
        self.stays("docker", "the volume shopdata. ")
        # Pinka's: of its Compose project, or used by its container.
        own = {**volume, "Labels": "com.docker.compose.project=pinka-core"}
        self.fake.answer("docker", "volume", "ls", out=json.dumps(own))
        self.goes("docker", "/var/lib/docker")
        self.fake.answer("docker", "volume", "ls", out=json.dumps(volume))
        mounts = [{"Type": "volume", "Name": "shopdata"}]
        self.fake.answer(*INSPECT, "id-pinka-postgres", out=json.dumps({"Mounts": mounts}))
        self.goes("docker", "/var/lib/docker")
        mounts[0]["Type"] = "bind"
        self.fake.answer(*INSPECT, "id-pinka-postgres", out=json.dumps({"Mounts": mounts}))
        self.stays("docker", "the volume shopdata. ")

    def test_a_network_another_container_is_attached_to_stays(self) -> None:
        networks: dict[str, Any] = {"Networks": {"pinka-core_default": {}}}
        other_containers(self.fake, "owner-web", NetworkSettings=networks)
        network = named(plan_of(self.fake), "network")["pinka-core_default"]
        self.assertEqual(network["action"], "keep")
        self.assertIn("the container owner-web, which is not pinka's", network["reason"])

    def docker_stays_unread(self, why: str, keeps: bool, **options: Any) -> None:
        for plan in self.plans(**options):
            (entry,) = (i for i in plan["items"] if i["phase"] == "compose")
            self.assertEqual((entry["name"], entry["action"]), ("Docker Engine", "keep"), why)
            self.assertIn(why, entry["reason"])
            self.assertTrue(any(w.startswith(why) for w in plan["warnings"]), plan["warnings"])
            self.assertEqual("docker" in plan["keep_for_data"], keeps)
            self.assertNotIn("/var/lib/docker", named(plan, "data"))

    def test_a_docker_listing_that_fails_never_counts_as_empty(self) -> None:
        other_containers(self.fake, "owner-web")
        before = list(self.fake.answers)
        adopted = json.loads(json.dumps(self.recorded))
        adopted["added"]["components"] = {"incus": True}
        for text, keeps in ((self.recorded, True), (adopted, False)):
            self.record.write_text(json.dumps(text))
            self.fake.calls.clear()
            plan_of(self.fake)
            asked = [
                tuple(c[:3]) if c[1] not in ("container",) else tuple(c)
                for c in self.fake.ran("docker")
                if c[1] != "info"
            ]
            self.assertEqual(
                {a[1] for a in asked}, {"ps", "network", "volume", "image", "container"}
            )
            for question in sorted(set(asked)):
                answers: list[dict[str, Any]] = [{"rc": 1, "err": "Cannot connect"}]
                if question[1] != "image":
                    answers += [{"out": "not json\n"}, {"out": "[]\n"}]
                for answer in answers:
                    self.fake.answers = list(before)
                    self.fake.answer(*question, **answer)
                    self.docker_stays_unread("Docker did not list its ", keeps)
            self.fake.answers = list(before)

    def test_an_image_that_is_not_there_is_no_failure(self) -> None:
        self.fake.answer(
            "docker",
            "image",
            "inspect",
            rc=1,
            out="\n",
            err="Error response from daemon: No such image: x:1\n",
        )
        plan = plan_of(self.fake)
        images = [i for i in plan["items"] if i["phase"] == "compose" and i["kind"] == "image"]
        self.assertEqual((images, plan["warnings"]), ([], []))

    def test_a_docker_that_does_not_answer_stays_with_its_data(self) -> None:
        self.fake.answer("docker", "info", rc=1)
        self.docker_stays_unread("Docker does not answer", keeps=True)
        why = plan_of(self.fake)["keep_for_data"]["docker"]
        self.assertIn("sudo systemctl start docker.socket docker.service", why)
        self.assertIn("(/var/lib/docker, /var/lib/containerd)", why)
        # Its configuration says where the data is when it does not.
        self.fake.file("etc/docker/daemon.json", '{"data-root": "/srv/pinka/docker"}\n')
        why = plan_of(self.fake)["keep_for_data"]["docker"]
        self.assertIn("(/srv/pinka/docker, /var/lib/containerd)", why)

    def test_the_data_of_a_docker_that_is_gone_goes_only_without_containers_and_volumes(
        self,
    ) -> None:
        self.record.unlink()
        self.fake.commands.discard("docker")
        self.goes("docker", "/var/lib/docker", remove_components=["docker"])
        # A later run without a record: the directories tell what Docker held.
        for path, what in (
            ("var/lib/docker/volumes/shopdata/_data/x", "1 volume,"),
            ("var/lib/docker/containers/0123/config.v2.json", "1 container and 1 volume,"),
        ):
            self.fake.file(path)
            plan = plan_of(self.fake, purge_data=True, remove_components=["docker"])
            self.assertIn(f"still holds {what}", plan["keep_for_data"]["docker"])
            self.assertNotIn("/var/lib/docker", named(plan, "data"))
            # Without --purge-data the data stays anyway.
            self.assertEqual(plan_of(self.fake, remove_components=["docker"])["keep_for_data"], {})

    # Data of a component that stays, inside what goes

    def test_the_lab_root_stays_while_it_holds_the_data_of_what_stays(self) -> None:
        self.fake.file("srv/pinka/docker/volumes/shopdata/_data/x")
        root = ("docker", "info", "--format", "{{.DockerRootDir}}")
        self.fake.answer(*root, out="/srv/pinka/docker\n")
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(named(plan, "data")["/srv/pinka"]["action"], "remove")
        other_containers(self.fake, "owner-web")
        plan = plan_of(self.fake, purge_data=True)
        lab = named(plan, "data")["/srv/pinka"]
        self.assertEqual(lab["action"], "keep")
        self.assertIn("it holds docker's data (/srv/pinka/docker), which stays", lab["reason"])
        # So it does for a Docker that was there before pinka.
        adopted = json.loads(json.dumps(self.recorded))
        adopted["added"]["components"] = {"incus": True}
        self.record.write_text(json.dumps(adopted))
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(named(plan, "data")["/srv/pinka"]["action"], "keep")

    def test_the_lab_root_stays_while_it_holds_a_storage_pool_of_somebody_elses(self) -> None:
        self.fake.file("srv/pinka/theirs/x")
        pools = [
            {"name": "default", "config": {"source": "/srv/pinka/theirs"}},
            {"name": "pool0", "description": "pinka instances"},
        ]
        self.incus("/1.0/storage-pools?recursion=1", pools)
        self.incus("/1.0/projects?recursion=1", [*PINKAS, {"name": "webshop"}])
        lab = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(lab["action"], "keep")
        self.assertIn("the data of a storage pool in Incus (/srv/pinka/theirs)", lab["reason"])

    def test_a_lab_root_that_lies_beside_or_in_the_data_of_what_stays_goes(self) -> None:
        # Only what is or holds that data stays: an empty pool directory of pinka's goes.
        self.recorded["added"]["components"] = {"docker": True}
        self.recorded["added"]["paths"] = ["/var/lib/incus/disks"]
        self.record.write_text(json.dumps(self.recorded))
        (self.fake.root / "var/lib/incus/disks").mkdir()
        made = named(plan_of(self.fake), "created_dir")["/var/lib/incus/disks"]
        ctx = mod.Context(make_host(self.fake), params(self.fake))
        self.assertEqual(mod.apply_created_dir(ctx, made), ("removed", ""))

    def test_a_pool_is_known_also_when_incus_fails_to_list_something(self) -> None:
        # In pinka's state directory: the deletion rule itself keeps it, not only the lab root.
        for path in ("srv/pinka/theirs/x", "var/lib/pinka/theirs/x"):
            self.fake.file(path)
            source = f"/{path[:-2]}"
            pools = [
                {"name": "default", "config": {"source": source}},
                {"name": "pool0", "description": "pinka instances"},
            ]
            self.incus("/1.0/storage-pools?recursion=1", pools)
            self.fake.answer("incus", "query", "/1.0/instances?all-projects=true&recursion=1", rc=1)
            plan = plan_of(self.fake, purge_data=True)
            self.assertIn("Incus did not list its instances", plan["keep_for_data"]["incus"])
            self.assertIn(("the data of a storage pool in Incus", source), plan["kept_data"])
            ctx = mod.Context(make_host(self.fake), params(self.fake, purge_data=True))
            ctx.kept_data = plan["kept_data"]
            self.assertIn(f"({source}), which stays", ctx.delete(str(Path(source).parent)))
            self.assertTrue((self.fake.root / path).exists())

    def test_the_lab_root_stays_while_nobody_knows_whose_pool_is_in_it(self) -> None:
        adopted = json.loads(json.dumps(self.recorded))
        adopted["added"]["components"] = {"docker": True}
        before = list(self.fake.answers)
        for recorded in (self.recorded, adopted):
            self.record.write_text(json.dumps(recorded))
            for question in ("/1.0", "/1.0/projects?recursion=1", "/1.0/storage-pools?recursion=1"):
                self.fake.answers = [
                    (("incus", "query", question), (1, "", "no answer")),
                    *(a for a in before if a[0] != ("incus", "query", question)),
                ]
                if question == "/1.0":
                    self.fake.answer("incus", rc=1)
                plan = plan_of(self.fake, purge_data=True)
                lab = named(plan, "data")["/srv/pinka"]
                self.assertEqual(lab["action"], "keep", question)
                self.assertIn("somebody's storage pool may be", lab["reason"])
                # It is the lab's own data: guarded while packages go.
                guard = named(plan_of(self.fake), "guard")["the kept data"]["paths"]
                self.assertIn("/srv/pinka", guard)
                self.assertTrue(any("so does the lab root" in w for w in plan["warnings"]))
        # Only the client, or a server never started: no pool is on this host.
        (self.fake.root / "var/lib/incus/database/x").unlink()
        (self.fake.root / "var/lib/incus/database").rmdir()
        lab = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(lab["action"], "remove")
        # An Incus that is gone says nothing any more, and keeps the lab root no longer.
        self.fake.file("var/lib/incus/database/x")
        self.fake.commands.discard("incus")
        lab = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(lab["action"], "remove")

    def run_phases(self, *phases: str, **options: Any) -> dict[str, dict[str, Any]]:
        """Plan with the module, then carry out phases; every command of theirs is in ``calls``."""
        commands = mock.patch.object(mod.Host, "has", lambda _, name: name in self.fake.commands)
        commands.start()
        self.addCleanup(commands.stop)
        base = params(self.fake, **options)
        mod.run_module(base, run=self.fake.run)
        self.fake.calls.clear()
        found: list[dict[str, Any]] = []
        for phase in phases:
            step = {**base, "state": "apply", "phase": phase, "results": found}
            found = found + mod.run_module(step, run=self.fake.run)["results"]
        return {r["name"]: r for r in found}

    def test_what_stays_for_others_is_left_alone_when_the_plan_is_carried_out(self) -> None:
        data = ("srv/pinka/docker/volumes/shopdata/_data/x", "var/lib/containerd/x")
        for path in (*data, "srv/pinka/models/m1/weights.bin"):
            self.fake.file(path)
        self.fake.file("etc/docker/daemon.json", '{"data-root": "/srv/pinka/docker"}\n')
        root = ("docker", "info", "--format", "{{.DockerRootDir}}")
        self.fake.answer(*root, out="/srv/pinka/docker\n")
        other_containers(self.fake, "owner-web")
        self.fake.answer("docker", "rm", rc=0)
        self.fake.answer("systemctl", rc=0)
        for purge in (True, False):
            readonly = answer_the_guard(self.fake)
            installed = {"bash", "openssh-server", *SCRIPTS, "incus"}
            dpkg = FakeDpkg(self.fake, installed, {}, readonly)
            results = self.run_phases("compose", "packages", "dropins", "paths", purge_data=purge)
            self.assertEqual(self.fake.ran("docker", "rm")[0][-1], "id-pinka-postgres")
            self.assertTrue({"docker-ce", "containerd.io"} <= dpkg.installed)
            self.assertNotIn("incus", dpkg.installed)
            stopped = {u for c in self.fake.ran("systemctl", "stop") for u in c[2:]}
            touched = stopped | {c[-1] for c in self.fake.ran("systemctl", "disable")}
            self.assertFalse(touched & set(mod.NAMES["component_units"]["docker"]))
            for path in data:
                self.assertTrue((self.fake.root / path).exists(), (path, purge))
            self.assertEqual(results["/srv/pinka"]["result"], "kept")
            self.assertTrue((self.fake.root / "etc/docker/daemon.json").exists())
            self.assertEqual(self.fake.ran("sysctl", "-w"), [])
            self.record.parent.mkdir(exist_ok=True)
            self.record.write_text(json.dumps(self.recorded))

    def test_the_plans_kept_data_counts_when_it_is_carried_out(self) -> None:
        self.fake.file("srv/pinka/theirs/x")
        pools = [
            {"name": "default", "config": {"source": "/srv/pinka/theirs"}},
            {"name": "pool0", "description": "pinka instances"},
        ]
        self.incus("/1.0/storage-pools?recursion=1", pools)
        self.incus("/1.0/projects?recursion=1", [*PINKAS, {"name": "webshop"}])
        self.run_phases(purge_data=True)
        plan_file = self.fake.root / "run/pinka-uninstall/plan.json"
        plan = json.loads(plan_file.read_text())
        for entry in plan["items"]:
            if entry["name"] == "/srv/pinka" and entry["kind"] == "data":
                entry["action"] = "remove"
        plan_file.write_text(json.dumps(plan))
        step = {**params(self.fake), "state": "apply", "phase": "paths"}
        results = mod.run_module(step, run=self.fake.run)["results"]
        (lab,) = (r for r in results if r["name"] == "/srv/pinka")
        self.assertEqual(lab["result"], "kept")
        self.assertIn("the data of a storage pool in Incus (/srv/pinka/theirs)", lab["reason"])
        self.assertTrue((self.fake.root / "srv/pinka/theirs/x").exists())

    def test_the_guard_leaves_out_the_data_of_what_goes_on_running(self) -> None:
        for path in ("docker/volumes/x", "models/m1", "state/postgres/PG_VERSION", "top"):
            self.fake.file(f"srv/pinka/{path}")
        root = ("docker", "info", "--format", "{{.DockerRootDir}}")
        self.fake.answer(*root, out="/srv/pinka/docker\n")
        guard = named(plan_of(self.fake), "guard")["the kept data"]["paths"]
        self.assertTrue({"/srv/pinka", "/srv/pinka/docker"} <= set(guard))
        other_containers(self.fake, "owner-web")
        guard = named(plan_of(self.fake), "guard")["the kept data"]["paths"]
        self.assertEqual(guard[:2], ["/srv/pinka/models", "/srv/pinka/state"])
        self.assertFalse([p for p in guard if "docker" in p or "containerd" in p])
        # A lab root inside somebody's pool is the lab's own there.
        pools = [
            {"name": "default", "config": {"source": "/srv"}},
            {"name": "pool0", "description": "pinka instances"},
        ]
        self.incus("/1.0/storage-pools?recursion=1", pools)
        self.incus("/1.0/projects?recursion=1", [*PINKAS, {"name": "webshop"}])
        self.fake.answer(*root, out="/var/lib/docker\n")
        guard = named(plan_of(self.fake), "guard")["the kept data"]["paths"]
        self.assertIn("/srv/pinka", guard)

    def test_forwarding_stays_on_for_what_stays(self) -> None:
        setting = "net.ipv4.ip_forward"
        self.assertEqual(named(plan_of(self.fake), "sysctl")[setting]["action"], "restore")
        other_containers(self.fake, "owner-web")
        kept = named(plan_of(self.fake), "sysctl")[setting]
        self.assertEqual(kept["action"], "keep")
        self.assertIn("Docker and what runs in it need it", kept["reason"])
        # A Docker that was there before set it itself: back to that value, as before.
        self.recorded["added"]["components"] = {"incus": True}
        self.recorded["added"]["changed"][f"sysctl:{setting}"] = "1"
        self.record.write_text(json.dumps(self.recorded))
        self.assertEqual(named(plan_of(self.fake), "sysctl")[setting]["action"], "restore")

    def test_the_hosts_own_settings_do_not_turn_forwarding_off_below_what_stays(self) -> None:
        drop = {"reload": "sysctl"}
        for others, value, again in ((True, "1", 1), (True, "0", 0), (False, "1", 0)):
            ctx = mod.Context(make_host(self.fake), params(self.fake))
            ctx.keep_for_data = {"docker": "why"} if others else {}
            self.fake.answer("sysctl", rc=0)
            self.fake.answer("sysctl", "-n", "net.ipv4.ip_forward", out=f"{value}\n")
            self.fake.calls.clear()
            self.assertEqual(mod.reload_after(ctx, str(drop["reload"]))[0], True)
            set_again = self.fake.ran("sysctl", "-w", "net.ipv4.ip_forward=1")
            self.assertEqual(len(set_again), again, (others, value))
            self.assertIn(["sysctl", "--system"], self.fake.calls)

    def test_a_container_is_asked_for_by_its_id_and_shown_by_its_own_name(self) -> None:
        # A link gives the container the other's name too.
        listed = {"ID": "77", "Names": "web/pinka-db,shop-db", "Labels": "", "Image": "x"}
        self.fake.answer("docker", "ps", out=json.dumps(listed))
        self.stays("docker", "the container shop-db. ")
        self.assertIn([*INSPECT, "77"], self.fake.calls)
        # Gone between the two questions: that is an answer.
        gone = "error: no such container: 77\n"
        self.fake.answer(*INSPECT, "77", rc=1, err=gone)
        self.stays("docker", "the container shop-db. ")
        self.fake.answer(*INSPECT, "77", rc=1, err=f"{gone}error: i/o timeout\n")
        self.docker_stays_unread("Docker did not list its container shop-db", keeps=True)

    def test_the_personal_project_of_a_removed_researcher_is_pinkas(self) -> None:
        projects = [*PINKAS, {"name": "user-1077"}]
        self.incus("/1.0/projects?recursion=1", projects)
        self.incus("/1.0/profiles?project=user-1077&recursion=1", [])
        self.stays("incus", "the project user-1077 (")
        gone = {"name": "left1", "uid": 1077, "gid": 1077, "home": "/home/left1", "run": "x"}
        self.fake.file(
            "var/lib/pinka-kept/removed-accounts.json", json.dumps({"accounts": [gone]}), 0o600
        )
        self.fake.commands.add("getent")
        self.fake.answer("getent", "passwd", rc=2)
        with mock.patch.object(mod, "untrusted", return_value=""):
            self.goes("incus", "/var/lib/incus")
            self.fake.answer("getent", "passwd", rc=1)  # nobody can tell
            self.stays("incus", "the project user-1077 (")
            # Its UID belongs to an account of a directory service, or of the host's, now.
            self.fake.answer("getent", "passwd", "1077", out="far:x:1077:1077::/home/far:/bin/sh")
            self.stays("incus", "the project user-1077 (")
            self.fake.answer("getent", "passwd", rc=2)
            passwd = self.fake.root / "etc/passwd"
            passwd.write_text(passwd.read_text() + "other:x:1077:1077::/home/other:/bin/bash\n")
            self.stays("incus", "the project user-1077 (")

    def test_without_a_record_what_is_not_named_keeps_its_pin_and_its_repository(self) -> None:
        self.record.unlink()
        for plan in self.plans(remove_components=["incus"]):
            self.assertEqual(named(plan, "hold")["docker"]["action"], "keep")
            self.assertEqual({i["action"] for i in named(plan, "repo_file").values()}, {"keep"})
        for plan in self.plans(remove_components=["docker"]):
            self.assertEqual(named(plan, "hold"), {})
            self.assertEqual({i["action"] for i in named(plan, "repo_file").values()}, {"remove"})
        self.fake.commands.discard("docker")
        for plan in self.plans():
            self.assertEqual({i["action"] for i in named(plan, "repo_file").values()}, {"remove"})

    def test_what_only_incus_itself_still_uses_ends_with_it(self) -> None:
        profile = ["/1.0/profiles/default"]
        networks = [{"name": "pinka-build0", "managed": True, "used_by": profile}]
        self.incus("/1.0/networks?recursion=1", networks)
        acls = [{"name": "pinka-run-default", "used_by": profile}]
        self.incus("/1.0/network-acls?recursion=1", acls)
        for plan in self.plans():
            self.assertEqual(plan["keep_for_data"], {})
            for entry in (
                named(plan, "network")["pinka-build0"],
                named(plan, "acl")["pinka-run-default"],
            ):
                self.assertEqual(entry["action"], "keep")
                self.assertIn("so it goes with Incus", entry["reason"])

    def test_an_unread_docker_of_before_pinka_is_named_once(self) -> None:
        self.recorded["added"]["components"] = {"incus": True}
        self.record.write_text(json.dumps(self.recorded))
        self.fake.answer("docker", "info", rc=1)
        plan = plan_of(self.fake)
        entries = [i for i in plan["items"] if i["name"] == "Docker Engine"]
        self.assertEqual([i["phase"] for i in entries], ["compose"])

    def test_the_data_of_an_incus_that_goes_says_what_a_later_purge_does(self) -> None:
        plan = plan_of(self.fake)
        self.assertIn(
            "--purge-data would remove it with Incus now; once Incus is gone, nobody can tell",
            named(plan, "data")["/var/lib/incus"]["reason"],
        )


PINKAS = [
    {"name": "default"},
    {"name": "main", "description": "pinka official benchmark runs"},
]


class PlanTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def full_plan(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        full_install(self.fake)
        plan = plan_of(self.fake)
        return plan, plan["items"]

    def test_the_plan_of_a_full_install_follows_the_removal_order(self) -> None:
        plan, items = self.full_plan()
        phases = [mod.PHASES.index(i["phase"]) for i in items]
        self.assertEqual(phases, sorted(phases))
        self.assertEqual(items[0]["name"], "pinka stop")
        self.assertIn("drain the platform refplat", items[0]["reason"])
        units = [i["name"] for i in items if i["kind"] == "unit"]
        self.assertEqual(units[:2], ["pinka-lab.target", "pinka-platform.target"])
        self.assertEqual(units[-1], "pinka-services.slice")
        self.assertIn("refplat-api.service", units)
        self.assertTrue(named(plan, "unit")["pinka-gpu-job@.service"]["template"])

    def test_docker_keeps_what_another_container_uses(self) -> None:
        full_install(self.fake)
        other_containers(self.fake, "owner-web")
        plan = plan_of(self.fake)
        # Docker: pinka's container, network and images; an image another
        # container uses stays.
        self.assertEqual(list(named(plan, "container")), ["pinka-postgres"])
        self.assertIn("pinka-core_default", named(plan, "network"))
        images = named(plan, "image")
        cuda = next(i for n, i in images.items() if "cuda" in n)
        self.assertEqual(cuda["action"], "keep")
        self.assertIn("owner-web", cuda["reason"])

    def test_incus_objects_go_in_order_the_pool_last(self) -> None:
        _plan, items = self.full_plan()
        # Incus: pinka installed it, so its personal projects go too; the
        # owner's certificate and the default pool stay; the pool goes last.
        incus = [i for i in items if i["phase"] == "incus"]
        self.assertEqual(incus[0]["name"], "main/t1")
        self.assertEqual(incus[-1]["name"], "pool0")
        removed = {i["name"] for i in incus if i["action"] == "remove"}
        self.assertTrue({"main", "user-1001", "main/target-container", "pinka-metrics"} <= removed)
        self.assertFalse({"default", "owner-laptop", "default/mine"} & removed)
        networks = [i["name"] for i in incus if i["kind"] == "network"]
        self.assertEqual(networks[0], "r-abc")

    def test_the_firewall_goes_back_to_how_it_was(self) -> None:
        plan, _items = self.full_plan()
        # Firewall: the access guard reopens what was closed with consent.
        tables = named(plan, "nft_table")
        self.assertEqual(set(tables), {"inet pinka_filter", "inet pinka_access_guard"})
        # The listeners the record says were closed with consent are named.
        self.assertEqual(
            tables["inet pinka_access_guard"]["reason"],
            "the access guard: tcp/8080, closed with consent, reachable again",
        )
        rules = named(plan, "docker_user_rule")
        self.assertEqual(len(rules), 2)
        # Tailscale: pinka joined the node.
        self.assertIn("https:443", named(plan, "serve"))
        self.assertIn("the tailnet node", named(plan, "logout"))

    def test_the_guard_names_the_install_path(self) -> None:
        recorded = type("Recorded", (), {})()
        recorded.added = {"closed_access": ["install_path", "tcp/8080"]}
        self.assertEqual(
            mod.guard_reason(recorded),
            "the access guard: the install's access path, tcp/8080, closed with consent,"
            " reachable again",
        )

    def test_packages_go_after_their_holds_and_repositories(self) -> None:
        plan, _items = self.full_plan()
        # Packages: the hold, the repository, the packages, then the dependencies.
        packages = named(plan, "package")
        self.assertEqual(packages["/usr/bin/curl"]["action"], "keep")
        self.assertEqual(
            {n for n, i in packages.items() if i["action"] == "remove"},
            {"containerd.io", "docker-ce", "incus", "jq", "tailscale"},
        )
        self.assertIn("/etc/apt/preferences.d/pinka-pins", named(plan, "hold_file"))
        self.assertTrue(
            named(plan, "hold_file")["/etc/apt/preferences.d/pinka-pins"]["delete_if_empty"]
        )
        self.assertEqual(
            set(named(plan, "repo_file")),
            {
                "/etc/apt/sources.list.d/pinka-docker-deb.sources",
                "/etc/apt/keyrings/pinka-docker-deb.asc",
            },
        )
        self.assertIn("dependencies of pinka's packages", named(plan, "dependencies"))

    def test_accounts_and_what_pinka_added_to_the_owners(self) -> None:
        plan, _items = self.full_plan()
        # Accounts: what pinka added to the owner's account, the platform's,
        # pinka's; the researcher's home stays; docker's group goes with Docker.
        self.assertEqual(named(plan, "membership")["owner1 in pinka"]["action"], "remove")
        self.assertEqual(len(named(plan, "key")), 1)
        accounts = named(plan, "account")
        self.assertEqual(set(accounts), {"pinka-build", "refplat-api", "researcher1"})
        # Without --purge-data every account stays, locked; every group stays.
        self.assertEqual({a["action"] for a in accounts.values()}, {"lock"})
        self.assertIn("kept with the lab's data, locked", accounts["researcher1"]["reason"])
        self.assertEqual(
            accounts["researcher1"]["before"],
            {"shell": "/bin/bash", "expire": "", "password_locked": True},
        )
        self.assertEqual(
            accounts["pinka-build"]["before"],
            {"shell": "/usr/sbin/nologin", "expire": "", "password_locked": False},
        )
        self.assertEqual(
            (accounts["refplat-api"]["uid"], accounts["refplat-api"]["gid"]), ("60578", "985")
        )
        groups = named(plan, "group")
        self.assertTrue(
            {"pinka", "pinka-admin", "refplat-api", "refplat-db", "pinka-build", "researcher1"}
            <= set(groups)
        )
        self.assertEqual({g["action"] for g in groups.values()}, {"keep"})
        self.assertEqual(groups["refplat-db"]["gid"], "984")
        self.assertNotIn("docker", groups)  # it existed before pinka
        # The lab root's lock and the note of what is kept come first in the phase.
        phase = [i for i in plan["items"] if i["phase"] == "accounts"]
        self.assertEqual([i["kind"] for i in phase[:2]], ["lab_root", "kept_accounts"])
        noted = phase[1]["entries"]
        self.assertEqual(noted["lab_root"], "/srv/pinka")
        self.assertEqual(noted["lock"], {"shell": "/usr/sbin/nologin", "expire": "1"})
        self.assertEqual(
            {a["name"]: (a["uid"], a["shell"], a["password_locked"]) for a in noted["accounts"]},
            {
                "pinka-build": ("990", "/usr/sbin/nologin", False),
                "refplat-api": ("60578", "/usr/sbin/nologin", False),
                "researcher1": ("1001", "/bin/bash", True),
            },
        )
        self.assertEqual(
            {g["name"]: g["gid"] for g in noted["groups"]},
            {n: g["gid"] for n, g in groups.items()},
        )
        self.assertEqual(plan["follow_ups"][-1], mod.KEPT_FOLLOW_UP)
        # With --purge-data they go, the groups too, and nothing is noted or locked.
        purged = plan_of(self.fake, purge_data=True)
        self.assertEqual({a["action"] for a in named(purged, "account").values()}, {"remove"})
        self.assertEqual({g["action"] for g in named(purged, "group").values()}, {"remove"})
        self.assertEqual(named(purged, "kept_accounts"), {})
        self.assertEqual(named(purged, "lab_root"), {})
        self.assertNotIn(mod.KEPT_FOLLOW_UP, purged["follow_ups"])

    def test_the_primary_group_of_an_account_that_stays_stays(self) -> None:
        # Incus's package makes both, and uninstall removes no account of it: groupdel
        # would refuse its primary group.
        full_install(self.fake)
        for name, line in (
            ("etc/passwd", "incus:x:969:969:Incus user:/var/lib/incus:/usr/bin/nologin\n"),
            ("etc/group", "incus:x:969:incus\nincus-admin:x:968:\n"),
        ):
            target = self.fake.root / name
            target.write_text(target.read_text() + line)
        plan = plan_of(self.fake, purge_data=True)
        groups = named(plan, "group")
        self.assertEqual(groups["incus"]["action"], "keep")
        self.assertIn(
            "stays: it is the primary group of incus, which stays", groups["incus"]["reason"]
        )
        self.assertEqual(
            {n: g["action"] for n, g in groups.items() if n != "incus"},
            dict.fromkeys(set(groups) - {"incus"}, "remove"),
        )
        self.assertIn("incus-admin", groups)

    def persistenced(self, *, pinkas: bool, component: bool = True) -> dict[str, Any]:
        """A full install with the account nvidia-persistenced's package created."""
        full_install(self.fake)
        path = self.fake.root / "var/lib/pinka/install-record.json"
        data = json.loads(path.read_text())
        data["added"]["components"]["nvidia_driver"] = component
        if pinkas:
            data["added"]["packages"].append("nvidia-persistenced")
        path.write_text(json.dumps(data))
        for name, line in (
            (
                "etc/passwd",
                "nvidia-persistenced:x:977:977::/var/run/nvidia-persistenced:/sbin/nologin\n",
            ),
            ("etc/group", "nvidia-persistenced:x:977:\n"),
            ("etc/shadow", "nvidia-persistenced:!!:20000::::::\n"),
        ):
            target = self.fake.root / name
            target.write_text(target.read_text() + line)
        return plan_of(self.fake, purge_data=True)

    def test_the_account_a_pinka_package_created_goes_with_it(self) -> None:
        plan = self.persistenced(pinkas=True)
        account = named(plan, "account")["nvidia-persistenced"]
        self.assertEqual(account["action"], "remove")
        self.assertTrue(
            account["reason"].startswith(
                "its package nvidia-persistenced created it; pinka installed the package"
            ),
            account["reason"],
        )
        self.assertEqual(named(plan, "group")["nvidia-persistenced"]["action"], "remove")
        # After the packages: the accounts phase comes later.
        phases = [i["phase"] for i in plan["items"]]
        self.assertLess(phases.index("packages"), phases.index("accounts"))

    def assert_named_not_removed(self, plan: dict[str, Any]) -> None:
        account = named(plan, "account")["nvidia-persistenced"]
        self.assertEqual(account["action"], "keep")
        self.assertIn("the install record does not name the package", account["reason"])
        self.assertNotIn("nvidia-persistenced", named(plan, "group"))

    def test_the_account_of_a_package_pinka_did_not_install_is_named_not_removed(self) -> None:
        self.assert_named_not_removed(self.persistenced(pinkas=False))

    def test_the_account_of_a_driver_that_stays_is_named_not_removed(self) -> None:
        self.assert_named_not_removed(self.persistenced(pinkas=True, component=False))

    def test_drop_ins_and_settings_come_back(self) -> None:
        plan, _items = self.full_plan()
        # Drop-ins: the SSH Match block's file goes, the Include line pinka
        # added goes with the original mode, the settings come back.
        files = named(plan, "file")
        self.assertEqual(files["/etc/ssh/sshd_config.d/10-pinka.conf"]["action"], "remove")
        self.assertEqual(files["/etc/ssh/sshd_config.d/10-pinka.conf"]["reload"], "sshd")
        self.assertEqual(files["/etc/sudoers.d/90-pinka-admin"]["reload"], "sudoers")
        self.assertIn("/etc/systemd/system/nvidia-cdi-refresh.service.d/50-pinka.conf", files)
        edited = named(plan, "edited_line")["/etc/ssh/sshd_config"]
        self.assertEqual((edited["action"], edited["mode"]), ("restore", "0600"))
        self.assertEqual(named(plan, "timezone")["the time zone"]["value"], "Europe/Example")
        self.assertEqual(named(plan, "sysctl")["net.ipv4.ip_forward"]["value"], "0")
        states = named(plan, "unit_state")
        self.assertEqual(states["docker.service"]["action"], "restore")
        self.assertNotIn("ssh.service", states)  # enabled before pinka

    def test_paths_go_last_the_data_stays(self) -> None:
        plan, items = self.full_plan()
        # Paths: uninstall's own records last, the data and the logs kept,
        # /opt/pinka to bootstrap.
        paths = [i for i in items if i["phase"] == "paths"]
        self.assertEqual(
            [(p["kind"], p["name"]) for p in paths[-4:]],
            [
                ("state_dir", "/var/lib/pinka"),
                ("config", "/etc/pinka"),
                ("record", "/var/lib/pinka/install-record.json"),
                ("tooling", "/opt/pinka"),
            ],
        )
        self.assertEqual(
            paths[-4]["keep"],
            ["/var/lib/pinka/install-record.json", "/var/lib/pinka/kept-accounts.json"],
        )
        # The note is named once: by the accounts phase, which writes it.
        self.assertEqual(named(plan, "kept_accounts")[NOTE_PATH]["action"], "keep")
        self.assertNotIn(NOTE_PATH, named(plan, "kept"))
        self.assertNotIn("/etc/pinka", named(plan, "path"))
        self.assertEqual(paths[-1]["reason"], mod.PENDING_REASON)
        self.assertIn("/usr/local/bin/restic", named(plan, "path"))
        self.assertIn("/usr/local/bin/refplat", named(plan, "path"))
        self.assertEqual(named(plan, "data")["/srv/pinka"]["action"], "keep")
        self.assertEqual(named(plan, "log")["/var/log/pinka-bootstrap"]["action"], "keep")
        self.assertEqual(
            set(named(plan, "remote")), {"the restic repository", "the platform's deploy key"}
        )
        self.assertTrue(plan["backup"])
        self.assertEqual(plan["record"], "present")
        self.assertEqual(plan["refusal"], "")
        # What bootstrap counts: what goes, comes back or is locked; the lab
        # root too, since its lock would change it (0755 here).
        acting = [i for i in items if i["action"] != "keep" or i["kind"] == "lab_root"]
        self.assertEqual(plan["to_remove"], len(acting))
        self.assertTrue(named(plan, "lab_root")["/srv/pinka"]["counted"])
        text_lines = mod.plan_text(plan).splitlines()
        self.assertIn(" to restore, 4 to lock, ", text_lines[-1])
        # Counted once: a lock line in its phase, not in the kept list.
        kept = sum(1 for i in items if i["action"] == "keep") - 1
        self.assertTrue(text_lines[-1].endswith(f", {kept} kept."))
        lab_lines = [x for x in text_lines if x.split()[1:2] == ["/srv/pinka"]]
        self.assertEqual([x.split()[0] for x in lab_lines], ["lock", "keep"])  # the lock, the data
        text = mod.plan_text(plan)
        self.assertTrue(
            text.startswith(
                "Uninstall plan for lab1 (install record: present; the lab's data: kept)"
            )
        )
        self.assertIn("\nKept:\n", text)
        self.assertIn("firewall: firewall\n", text)

    def test_components_that_existed_before_pinka_stay(self) -> None:
        full_install(self.fake)
        rec = record(
            incus_objects=[
                "project:main",
                "network:pinka-build0",
                "pool:pool0",
                "certificate:pinka-metrics",
            ],
            changed={"incus:config:core.https_address": "192.0.2.10:8443"},
            packages=["jq"],
        )
        self.fake.file("var/lib/pinka/install-record.json", json.dumps(rec))
        plan = plan_of(self.fake)
        components = named(plan, "component")
        self.assertEqual(components["Docker Engine"]["action"], "keep")
        self.assertIn("logged in before pinka", components["Tailscale"]["reason"])
        self.assertEqual(components["Incus"]["action"], "keep")
        self.assertNotIn("the tailnet node", named(plan, "logout"))
        # Only what the record names, the run networks, and pinka's images.
        removed = {
            i["name"] for i in plan["items"] if i["phase"] == "incus" and i["action"] == "remove"
        }
        self.assertTrue({"main", "pinka-build0", "r-abc", "pool0", "pinka-metrics"} <= removed)
        self.assertFalse({"user-1001", "incusbr-1001"} & removed)
        config = named(plan, "incus_config")["core.https_address"]
        self.assertEqual((config["action"], config["value"]), ("restore", "192.0.2.10:8443"))
        self.assertNotIn("docker-ce", named(plan, "package"))
        self.assertNotIn("/etc/docker/daemon.json", named(plan, "file"))

    def test_without_a_record_only_pinka_names_go(self) -> None:
        full_install(self.fake)
        (self.fake.root / "var/lib/pinka/install-record.json").unlink()
        self.fake.file("etc/docker/daemon.json", "{}\n")
        plan = plan_of(self.fake)
        self.assertEqual(plan["record"], "missing")
        components = named(plan, "component")
        self.assertIn("--remove-component docker", components["Docker Engine"]["reason"])
        self.assertIn("origin unknown", components["Tailscale"]["reason"])
        self.assertEqual(named(plan, "package"), {})
        self.assertEqual(named(plan, "dependencies"), {})
        # Reserved names go; incus-user's names stay.
        incus = {i["name"]: i["action"] for i in plan["items"] if i["phase"] == "incus"}
        self.assertEqual(incus["main"], "remove")
        self.assertEqual(incus["user-1001"], "keep")
        self.assertEqual(incus["incusbr-1001"], "keep")
        self.assertEqual(incus["pool0"], "remove")
        accounts = named(plan, "account")
        self.assertEqual(accounts["pinka-build"]["action"], "lock")
        self.assertEqual(accounts["researcher1"]["action"], "keep")
        self.assertIn("origin unknown", accounts["researcher1"]["reason"])
        self.assertEqual(named(plan, "edited_line")["/etc/ssh/sshd_config"]["action"], "keep")
        self.assertNotIn("/etc/docker/daemon.json", named(plan, "file"))
        # --remove-component docker: its packages go, from every source group.
        plan = plan_of(self.fake, remove_components=["docker"])
        self.assertEqual(set(named(plan, "package")), {"docker-ce", "containerd.io"})
        self.assertEqual(named(plan, "file")["/etc/docker/daemon.json"]["action"], "keep")
        self.assertEqual(plan["refusal"], "")

    def used_pool(self, *urls: str) -> None:
        self.fake.answer(
            "incus",
            "query",
            "/1.0/storage-pools?recursion=1",
            out=json.dumps(
                [{"name": "pool0", "description": "pinka instances", "used_by": list(urls)}]
            ),
        )

    def kept_pool(self, plan: dict[str, Any]) -> tuple[str, str, object]:
        """The pool's action and reason, and the pool the kept-accounts note names."""
        (pool,) = (i for i in plan["items"] if i["kind"] == "pool")
        (note,) = named(plan, "kept_accounts").values()
        (noted,) = note["entries"].get("incus_objects") or [None]
        return pool["action"], pool["reason"], noted

    def test_a_pool_that_something_else_uses_stays_and_is_noted(self) -> None:
        full_install(self.fake)
        ours = (
            "/1.0/images/" + "a" * 64,
            "/1.0/instances/t1?project=main",
            "/1.0/profiles/target-container?project=main",
        )
        theirs = "/1.0/profiles/default?project=user-1001"
        record_path = self.fake.root / "var/lib/pinka/install-record.json"
        record = json.loads(record_path.read_text())
        # The Incus an uninstall kept for a researcher, adopted again: the
        # personal project was there before, the pool is known from the note.
        record["added"]["components"] = {}
        record["added"]["incus_objects"] = ["pool:pool0", "project:main", "project:build"]
        for usable in (True, False):
            if usable:
                record_path.write_text(json.dumps(record))
            else:
                record_path.unlink()
            self.used_pool(*ours)
            action, _, note = self.kept_pool(plan_of(self.fake))
            self.assertEqual((action, note), ("remove", None), usable)
            self.used_pool(*ours, theirs, "/1.0/storage-pools/pool0/volumes/custom/v")
            action, reason, note = self.kept_pool(plan_of(self.fake))
            self.assertEqual((action, note), ("keep", "pool:pool0"), usable)
            self.assertIn("projects that stay use it (default, user-1001)", reason)

    def test_pinkas_own_incus_stays_with_a_pool_that_something_else_uses(self) -> None:
        full_install(self.fake)  # the record says that pinka installed Incus
        (self.fake.root / "var/lib/incus").mkdir(parents=True, exist_ok=True)
        # An empty personal project goes too, so its profile does not keep the pool.
        self.used_pool("/1.0/profiles/default?project=user-1001", "/1.0/images/" + "a" * 64)
        plan = plan_of(self.fake)
        action, _, noted = self.kept_pool(plan)
        self.assertEqual((action, noted), ("remove", None))
        self.assertEqual(plan["keep_for_data"], {})
        (note,) = named(plan, "kept_accounts").values()
        self.assertIs(note["entries"]["incus_data"], True)
        self.used_pool("/1.0/instances/own?project=default")
        plan = plan_of(self.fake)
        action, _, noted = self.kept_pool(plan)
        self.assertEqual((action, noted), ("keep", "pool:pool0"))
        self.assertIn("(default)", plan["keep_for_data"]["incus"])
        (note,) = named(plan, "kept_accounts").values()
        self.assertIs(note["entries"]["incus_data"], False)
        # All of it goes with Incus's data.
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(plan["keep_for_data"], {})
        (pool,) = (i for i in plan["items"] if i["kind"] == "pool")
        self.assertEqual(pool["action"], "remove")

    def test_what_is_kept_of_incus_is_noted_while_it_does_not_answer(self) -> None:
        full_install(self.fake)
        record_path = self.fake.root / "var/lib/pinka/install-record.json"
        record = json.loads(record_path.read_text())
        everything = ["pool:pool0", "project:main", "project:build"]
        record["added"]["incus_objects"] = [*everything, "project:user-1001", "network:n0"]
        record_path.write_text(json.dumps(record))
        self.fake.answer("incus", "query", "/1.0", rc=1)
        for there in (False, True):
            if there:
                (self.fake.root / "var/lib/incus").mkdir(parents=True, exist_ok=True)
            (note,) = named(plan_of(self.fake), "kept_accounts").values()
            self.assertEqual(
                (note["entries"]["incus_data"], note["entries"].get("incus_objects")),
                # Incus stays, so its data is not that of an Incus that is gone.
                (False, everything if there else None),
            )

    def test_the_form_of_a_run_networks_name_makes_nothing_pinkas(self) -> None:
        full_install(self.fake)
        query = ("incus", "query")
        everything = "all-projects=true&recursion=1"
        r = "r-analysis"
        answers: dict[str, list[Any]] = {
            "/1.0/projects?recursion=1": [{"name": r}],
            "/1.0/storage-pools?recursion=1": [{"name": r}],
            f"/1.0/storage-pools/{r}/volumes?{everything}": [
                {"name": "v", "type": "custom", "project": r}
            ],
            f"/1.0/instances?{everything}": [{"name": "i", "project": r}],
            f"/1.0/images?{everything}": [
                {"fingerprint": "d" * 64, "project": r, "properties": {}}
            ],
            f"/1.0/profiles?project={r}&recursion=1": [{"name": "p"}],
            "/1.0/networks?recursion=1": [
                {"name": r, "managed": True, "description": "mine"},
                {"name": "r-none", "managed": True},
            ],
            "/1.0/network-acls?recursion=1": [{"name": r}],
            "/1.0/certificates?recursion=1": [{"name": r, "fingerprint": "e" * 64}],
        }
        for url, answer in answers.items():
            self.fake.answer(*query, url, out=json.dumps(answer))
        record_path = self.fake.root / "var/lib/pinka/install-record.json"
        adopted = json.loads(record_path.read_text())
        adopted["added"]["components"] = {}
        for text in (None, json.dumps(adopted), ""):
            if text:
                record_path.write_text(text)
            elif text is not None:
                record_path.unlink()
            plan = plan_of(self.fake)
            incus = [i for i in plan["items"] if i["phase"] == "incus" and i["action"] == "remove"]
            self.assertEqual(incus, [], text)

    def incus_stays(self, why: str, **options: Any) -> dict[str, Any]:
        """Plan: nothing in Incus goes, and Incus and its data stay because of ``why``."""
        plan = plan_of(self.fake, **options)
        (entry,) = (i for i in plan["items"] if i["phase"] == "incus")
        self.assertEqual((entry["name"], entry["action"]), ("Incus", "keep"), why)
        self.assertIn(why, entry["reason"])
        self.assertTrue(any(w.startswith(why) for w in plan["warnings"]), plan["warnings"])
        self.assertNotIn("/var/lib/incus", named(plan, "data"))
        if "guard" in {i["kind"] for i in plan["items"]}:
            self.assertNotIn("/var/lib/incus", named(plan, "guard")["the kept data"]["paths"])
        return plan

    def test_a_listing_that_fails_never_counts_as_empty(self) -> None:
        full_install(self.fake)
        self.fake.file("var/lib/incus/database/global/db.bin")
        record_path = self.fake.root / "var/lib/pinka/install-record.json"
        saved = record_path.read_text()
        adopted = json.loads(saved)
        adopted["added"]["components"] = {"docker": True}
        adopted["added"]["incus_objects"] = ["project:main"]
        adopted["preexisting"]["components"] = {"incus": {"version": "6.0.7"}}
        answers = [(1, ""), (0, ""), (0, "null"), (0, "{}"), (0, "[null]")]
        hosts: list[tuple[str | None, dict[str, Any], bool]] = [
            (saved, {}, True),
            (json.dumps(adopted), {}, False),
            (None, {}, False),
            (None, {"remove_components": ["incus"]}, True),
        ]
        before = list(self.fake.answers)
        for text, options, removes in hosts:
            record_path.unlink(missing_ok=True)
            if text is not None:
                record_path.write_text(text)
            self.fake.calls.clear()
            plan_of(self.fake, **options)
            asked = {c[2] for c in self.fake.ran("incus", "query")} - {"/1.0"}
            kinds = {url.split("?")[0].split("/")[2] for url in asked}
            self.assertEqual(
                kinds,
                {"projects", "storage-pools", "instances", "images", "profiles", "networks"}
                | {"network-acls", "certificates"},
            )
            self.assertGreaterEqual(len(asked), 10)
            for url, (rc, out), purge in itertools.product(asked, answers, (False, True)):
                self.fake.answers = list(before)
                self.fake.answer("incus", "query", url, rc=rc, out=out)
                plan = self.incus_stays("Incus did not list its ", purge_data=purge, **options)
                self.assertEqual("incus" in plan["keep_for_data"], removes, (url, out))
            self.fake.answers = list(before)
        record_path.write_text(saved)
        # With every answer it goes again, data included.
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual((plan["keep_for_data"], plan["warnings"]), ({}, []))
        self.assertEqual(named(plan, "data")["/var/lib/incus"]["action"], "remove")

    def test_an_incus_that_does_not_answer_stays_with_its_data(self) -> None:
        full_install(self.fake)
        self.fake.file("var/lib/incus/database/global/db.bin")
        rules = [f"-A DOCKER-USER -i {n} -j ACCEPT" for n in ("r-+", "pinka-build0", "incusbr-+")]
        self.fake.answer("iptables", "-S", "DOCKER-USER", out="\n".join(rules))
        for answer in ({"rc": 1}, {"out": "starting"}):
            self.fake.answer("incus", "query", "/1.0", **answer)
            for purge in (False, True):
                plan = self.incus_stays("Incus does not answer", purge_data=purge)
                why = plan["keep_for_data"]["incus"]
                self.assertIn("sudo systemctl start incus.socket incus.service", why)
                self.assertIn("remove them yourself afterwards", why)
                # What runs on a personal network keeps its way out.
                self.assertFalse([r for r in named(plan, "docker_user_rule") if "incusbr" in r])

    def test_the_data_of_an_incus_that_is_gone_is_never_purged_unseen(self) -> None:
        full_install(self.fake)
        self.fake.commands.discard("incus")
        # Nothing was there to ask, and there is no data: nothing to say.
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual((plan["keep_for_data"], plan["warnings"]), ({}, []))
        self.fake.file("var/lib/incus/database/global/db.bin")
        self.incus_stays("Incus is not installed any more", purge_data=True)
        # Without --purge-data it stays anyway, and the plan promises no more than that.
        plan = plan_of(self.fake)
        self.assertEqual((plan["keep_for_data"], plan["warnings"]), ({}, []))
        data = named(plan, "data")["/var/lib/incus"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("--purge-data keeps it too", data["reason"])
        (note,) = named(plan, "kept_accounts").values()
        self.assertIs(note["entries"]["incus_data"], True)

    def test_pinkas_incus_data_stays_known_over_an_install_that_stopped_early(self) -> None:
        full_install(self.fake)
        (self.fake.root / "var/lib/incus").mkdir(parents=True, exist_ok=True)
        record_path = self.fake.root / "var/lib/pinka/install-record.json"
        record = json.loads(record_path.read_text())
        record["added"]["components"] = {}
        self.fake.commands.discard("incus")
        self.fake.answer("incus", "query", "/1.0", rc=1)
        note_path = "var/lib/pinka/kept-accounts.json"
        for kept_data, note, known in (
            (False, None, False),
            (True, None, True),
            (False, {"incus_data": True}, True),
            (False, {"lab_root": "/srv/pinka"}, True),
            (False, {"incus_data": False}, False),
        ):
            record["kept_incus_data"] = kept_data
            record_path.write_text(json.dumps(record))
            if note is not None:
                self.fake.file(note_path, json.dumps(note), mode=0o600)
            (planned,) = named(plan_of(self.fake), "kept_accounts").values()
            self.assertIs(planned["entries"]["incus_data"], known, (kept_data, note))

    def test_the_note_of_a_kept_pool_is_carried_on_while_incus_does_not_answer(self) -> None:
        full_install(self.fake)
        self.fake.file(
            "var/lib/pinka/kept-accounts.json",
            json.dumps({"incus_objects": ["pool:pool0"]}),
            mode=0o600,
        )
        self.fake.answer("incus", "query", "/1.0", rc=1)
        for there in (False, True):
            if there:
                (self.fake.root / "var/lib/incus/storage-pools/pool0").mkdir(parents=True)
            (note,) = named(plan_of(self.fake), "kept_accounts").values()
            noted = note["entries"].get("incus_objects")
            self.assertEqual(noted, ["pool:pool0"] if there else None)

    def test_a_name_alone_makes_nothing_in_incus_pinkas(self) -> None:
        full_install(self.fake)
        record_path = self.fake.root / "var/lib/pinka/install-record.json"
        saved = record_path.read_text()
        record_path.unlink()
        query = ("incus", "query")
        everything = "all-projects=true&recursion=1"
        self.fake.answer(
            *query,
            f"/1.0/instances?{everything}",
            out=json.dumps([{"name": n, "project": n} for n in ("main", "build")]),
        )
        self.fake.answer(
            *query,
            f"/1.0/images?{everything}",
            out=json.dumps([{"fingerprint": "c" * 64, "project": "main", "properties": {}}]),
        )
        self.fake.answer(
            *query,
            f"/1.0/storage-pools/pool0/volumes?{everything}",
            out=json.dumps([{"name": "data", "type": "custom", "project": "build"}]),
        )
        self.fake.answer(
            *query, "/1.0/profiles?project=build&recursion=1", out=json.dumps([{"name": "p"}])
        )
        self.fake.answer(*query, f"/1.0/storage-pools/mine/volumes?{everything}", out="[]")
        marks = mod.NAMES["incus"]["descriptions"]

        def planned(marked: set[str], more: str = "", **options: Any) -> dict[str, str]:
            for kind, listing in (("project", "projects"), ("pool", "storage-pools")):
                entries = [
                    {"name": name, "description": marks[ident] if ident in marked else more}
                    for ident in marks
                    for name in [ident.partition(":")[2]]
                    if ident.startswith(f"{kind}:")
                ]
                # Pinka's description alone does not make an object pinka's either.
                entries.append({"name": "mine", "description": marks["pool:pool0"]})
                self.fake.answer(*query, f"/1.0/{listing}?recursion=1", out=json.dumps(entries))
            plan = plan_of(self.fake, **options)
            kinds = ("pool", "project", "instance", "image", "volume", "profile")
            return {
                f"{i['kind']}:{i['name']}": i["action"]
                for i in plan["items"]
                if i["phase"] == "incus" and i["kind"] in kinds
            }

        theirs = dict.fromkeys(marks, "keep")
        for more in ("", "my instances", "pinka"):
            self.assertEqual(planned(set(), more), theirs, more)
        main = {
            "project:main": "remove",
            "instance:main/main": "remove",
            f"image:main/{'c' * 12}": "remove",
            "profile:main/target-container": "remove",
        }
        self.assertEqual(planned({"project:main"}), {**theirs, **main})
        build = {
            "project:build": "remove",
            "instance:build/build": "remove",
            "volume:build/pool0/data": "remove",
            "profile:build/p": "remove",
        }
        self.assertEqual(planned({"project:build"}), {**theirs, **build})
        self.assertEqual(planned({"pool:pool0"}), {**theirs, "pool:pool0": "remove"})
        # A pool that is not pinka's is not noted for the next install either.
        plan = plan_of(self.fake)
        self.assertNotIn("incus_objects", named(plan, "kept_accounts").popitem()[1]["entries"])
        # Nor with a record, which says what pinka was about to create, not that
        # it did: an Incus of pinka's own, or one it adopted.
        for components, objects in (({"incus": True}, []), ({}, list(marks))):
            record = json.loads(saved)
            record["added"]["components"] = components
            record["added"]["incus_objects"] = objects
            record_path.write_text(json.dumps(record))
            self.assertEqual(planned(set()), theirs, components)
            self.assertEqual(planned({"project:build"}), {**theirs, **build}, components)
            # Incus stays for what is not pinka's, also when all data is to go.
            self.assertEqual(planned(set(), purge_data=True), theirs, components)
            plan = plan_of(self.fake, purge_data=True)
            self.assertEqual("incus" in plan["keep_for_data"], bool(components))
            self.assertNotIn("/var/lib/incus", named(plan, "data"))
        record_path.unlink()
        # Nor when Incus is to go with its data: it stays for what is not pinka's.
        for purge in (False, True):
            chosen: dict[str, Any] = {"remove_components": ["incus"], "purge_data": purge}
            self.assertEqual(planned(set(), **chosen), theirs)
            plan = plan_of(self.fake, **chosen)
            why = plan["keep_for_data"]["incus"]
            self.assertIn("the storage pool pool0; the project build (instance build; ", why)
            self.assertEqual(named(plan, "data").get("/var/lib/incus"), None)
            self.assertEqual(planned(set(marks), **chosen)["pool:pool0"], "remove")
            # Then only somebody else's project is left to keep it.
            why = plan_of(self.fake, **chosen)["keep_for_data"]["incus"]
            self.assertIn("pinka's: the project mine (no instance or volume). Incus and", why)

    def test_remove_component_is_refused_where_the_record_decides(self) -> None:
        full_install(self.fake)
        plan = plan_of(self.fake, remove_components=["docker"])
        self.assertIn("applies only on a host without a usable install record", plan["refusal"])
        self.assertIn("Refused: ", mod.plan_text(plan))

    def test_a_legacy_record_decides_nothing(self) -> None:
        full_install(self.fake)
        rec = record(components={"docker": True}, packages=["docker-ce"])
        rec["legacy"] = True
        self.fake.file("var/lib/pinka/install-record.json", json.dumps(rec))
        plan = plan_of(self.fake)
        self.assertEqual(plan["record"], "legacy")
        self.assertEqual(named(plan, "package"), {})

    def test_purge_data_removes_the_data_and_keeps_the_researchers_homes(self) -> None:
        full_install(self.fake)
        self.fake.file("var/lib/docker/volumes/x", "")
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(named(plan, "data")["/srv/pinka"]["action"], "remove")
        self.assertEqual(named(plan, "data")["/var/lib/docker"]["action"], "remove")
        researcher = named(plan, "account")["researcher1"]
        self.assertEqual(researcher["action"], "remove")
        self.assertEqual(researcher["reason"], f"pinka created it; {mod.HOME_STAYS}")
        self.assertNotIn("remove_home", researcher)
        # pinka's own account homes go with the lab's data, and say nothing.
        self.assertEqual(named(plan, "account")["pinka-build"]["reason"], "pinka created it")
        self.assertEqual(plan["follow_ups"][-1], home_line(self.fake, "remove"))
        self.assertIn(f"  - {home_line(self.fake, 'remove')}", mod.plan_text(plan))
        self.assertIn("removed (--purge-data)", mod.plan_text(plan))

    def test_warnings_for_the_session_and_the_reboot(self) -> None:
        full_install(self.fake)
        plan = plan_of(self.fake, session={"via": "ssh", "tailnet": True})
        self.assertTrue(any("logs the node out" in w for w in plan["warnings"]))

    def test_a_host_without_pinka_has_nothing_to_remove_but_the_tooling(self) -> None:
        self.fake.commands = {"systemctl"}
        plan = plan_of(self.fake, opt_existed=False)
        self.assertEqual(plan["to_remove"], 0)
        self.assertEqual([i["kind"] for i in plan["items"]], ["tooling"])


class ApplyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def apply(
        self, phase: str, kinds: Sequence[str] = (), **overrides: Any
    ) -> dict[str, dict[str, Any]]:
        p = params(self.fake, **overrides)
        mod.run_module(p, run=self.fake.run)
        result = mod.run_module({**p, "state": "apply", "phase": phase}, run=self.fake.run)
        return {r["name"]: r for r in result["results"] if not kinds or r["kind"] in kinds}

    def test_pinkas_own_incus_gets_its_settings_back(self) -> None:
        # Recorded with the value before on the Incus pinka installed: set back,
        # since uninstall can keep Incus (the researchers' work) and keeps its data.
        path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(path.read_text())
        rec["added"]["changed"].update(
            {
                "incus:project:default:images.auto_update_interval": "",
                "incus:project:default:limits.instances": "5",
                "incus:project:default:images.compression_algorithm": "-1",
                "incus:project:": "",
                "incus:project:default:": "",
                "incus:config:core.https_address": "192.0.2.10:8443",
            }
        )
        path.write_text(json.dumps(rec))
        plan = plan_of(self.fake)
        config = named(plan, "incus_config")
        self.assertEqual(list(config), ["core.https_address"])
        self.assertEqual(config["core.https_address"]["value"], "192.0.2.10:8443")
        projects = named(plan, "incus_project_config")
        # A key without a project or a setting names nothing to set back.
        self.assertEqual(
            sorted(projects),
            [
                "default images.auto_update_interval",
                "default images.compression_algorithm",
                "default limits.instances",
            ],
        )
        interval = projects["default images.auto_update_interval"]
        self.assertEqual(
            (interval["action"], interval["project"], interval["setting"], interval["value"]),
            ("restore", "default", "images.auto_update_interval", ""),
        )
        self.assertEqual(interval["reason"], "unset, as before pinka")
        self.assertEqual(
            projects["default limits.instances"]["reason"],
            "set back to '5', its value before pinka",
        )
        self.fake.answer("incus", "config", rc=0)
        self.fake.answer("incus", "project", rc=0)
        ctx = mod.Context(make_host(self.fake), params(self.fake))
        applied = mod.apply_phase(ctx, mod.build_plan(ctx), "incus")
        results = {r["name"]: r for r in applied if r["kind"] == "incus_project_config"}
        self.assertEqual(results["default images.auto_update_interval"]["result"], "restored")
        self.assertIn(
            ["incus", "project", "unset", "default", "images.auto_update_interval"], self.fake.calls
        )
        # One key=value argument: a value such as -1 would be read as an option.
        self.assertIn(["incus", "project", "set", "default", "limits.instances=5"], self.fake.calls)
        self.assertIn(
            ["incus", "project", "set", "default", "images.compression_algorithm=-1"],
            self.fake.calls,
        )
        self.assertIn(
            ["incus", "config", "set", "core.https_address=192.0.2.10:8443"], self.fake.calls
        )
        self.assertFalse(
            any(
                arg.startswith("-")
                for call in self.fake.calls
                for arg in call[1:]
                if call[:2] == ["incus", "project"]
            )
        )

    def test_without_a_record_no_setting_is_set_back(self) -> None:
        (self.fake.root / "var/lib/pinka/install-record.json").unlink()
        self.assertEqual(named(plan_of(self.fake), "incus_config"), {})
        self.assertEqual(named(plan_of(self.fake), "incus_project_config"), {})

    def test_units_go_with_their_links_and_a_second_run_finds_them_gone(self) -> None:
        self.fake.answer("systemctl", rc=0)
        results = self.apply("units")
        self.assertEqual(results["pinka-core.service"]["result"], "removed")
        self.assertFalse((self.fake.root / "etc/systemd/system/pinka-core.service").exists())
        self.assertFalse(
            (
                self.fake.root / "etc/systemd/system/pinka-lab.target.wants/pinka-core.service"
            ).is_symlink()
        )
        self.assertTrue(self.fake.ran("systemctl", "stop", "pinka-gpu-job@*.service"))
        self.assertTrue(self.fake.ran("systemctl", "daemon-reload"))
        again = mod.run_module(
            {**params(self.fake), "state": "apply", "phase": "units"}, run=self.fake.run
        )
        self.assertEqual({r["result"] for r in again["results"]}, {"already_gone"})

    def test_drop_ins_are_restored_and_put_back_when_sshd_refuses(self) -> None:
        self.fake.answer("systemctl", rc=0)
        self.fake.answer(
            "/usr/sbin/sshd",
            "-t",
            rc=255,
            err="/etc/ssh/sshd_config line 3: Bad configuration option",
        )
        self.fake.answer("visudo", rc=0)
        self.fake.answer("timedatectl", rc=0)
        self.fake.answer("sysctl", rc=0)
        results = self.apply("dropins")
        sshd = self.fake.root / "etc/ssh/sshd_config"
        # sshd -t failed: both SSH files are as they were, the item failed.
        self.assertEqual(results["/etc/ssh/sshd_config"]["result"], "failed")
        self.assertIn("put back as it was", results["/etc/ssh/sshd_config"]["reason"])
        self.assertEqual(sshd.read_text(), "Include /etc/ssh/sshd_config.d/*.conf\nPort 22\n")
        self.assertTrue((self.fake.root / "etc/ssh/sshd_config.d/10-pinka.conf").exists())
        self.assertEqual(results["/etc/sudoers.d/90-pinka-admin"]["result"], "removed")
        self.assertEqual(results["the time zone"]["result"], "restored")
        self.assertIn(["sysctl", "-w", "net.ipv4.ip_forward=0"], self.fake.calls)
        # sshd accepts it now: the line pinka added goes, with the mode before pinka.
        self.fake.answer("/usr/sbin/sshd", "-t", rc=0)
        results = self.apply("dropins")
        self.assertEqual(results["/etc/ssh/sshd_config"]["result"], "restored")
        self.assertEqual(sshd.read_text(), "Port 22\n")
        self.assertEqual(sshd.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.fake.root / "etc/ssh/sshd_config.d/10-pinka.conf").exists())

    def test_packages_never_take_one_another_package_needs(self) -> None:
        installed = {
            "docker-ce",
            "containerd.io",
            "incus",
            "tailscale",
            "jq",
            "bash",
            "openssh-server",
            "libfoo",
        }

        def listing(argv: Sequence[str]) -> tuple[int, str, str]:
            return 0, "".join(f"{n}\t1\n" for n in sorted(installed)), ""

        def test_remove(argv: Sequence[str]) -> tuple[int, str, str]:
            if "jq" in argv:
                return (
                    1,
                    "",
                    "dpkg: dependency problems prevent removal of jq:\n"
                    " owner-tool depends on jq.\n",
                )
            return 0, "", ""

        def remove(argv: Sequence[str]) -> tuple[int, str, str]:
            installed.difference_update(argv[2:])
            return 0, "", ""

        def autoremove(argv: Sequence[str]) -> tuple[int, str, str]:
            names = ["libfoo", "bash"] if "libfoo" in installed else []
            return 0, "".join(f"Remv {n} [1]\n" for n in names), ""

        self.fake.answer_with("dpkg-query", call=listing)
        self.fake.answer_with("dpkg", "--dry-run", "--purge", call=test_remove)
        self.fake.answer_with("dpkg", "--purge", call=remove)
        self.fake.answer_with("dpkg", "--remove", call=remove)
        self.fake.answer_with("apt-get", "--simulate", "autoremove", call=autoremove)
        answer_the_guard(self.fake)
        results = self.apply("packages")
        self.assertEqual(results["jq"]["result"], "kept")
        self.assertEqual(results["docker-ce"]["result"], "removed")
        self.assertEqual(results["/usr/bin/curl"]["result"], "kept")
        # libfoo came with pinka's packages; bash was there before pinka.
        self.assertEqual(results["dependencies of pinka's packages"]["result"], "removed")
        self.assertIn("libfoo", results["dependencies of pinka's packages"]["reason"])
        self.assertIn("bash", installed)
        self.assertIn("jq", installed)
        self.assertFalse((self.fake.root / "etc/apt/preferences.d/pinka-pins").exists())
        self.assertFalse(
            (self.fake.root / "etc/apt/sources.list.d/pinka-docker-deb.sources").exists()
        )

    def test_purge_data_removes_accounts_and_reports_a_logged_in_one(self) -> None:
        self.fake.answer("gpasswd", rc=0)
        self.fake.answer("userdel", rc=0)
        self.fake.answer(
            "userdel",
            "researcher1",
            rc=8,
            err="userdel: user researcher1 is currently used by process 4242",
        )
        self.fake.answer("groupdel", rc=0)
        results = self.apply("accounts", kinds=("account", "membership"), purge_data=True)
        self.assertEqual(results["researcher1"]["result"], "failed")
        self.assertIn("logged in", results["researcher1"]["reason"])
        self.assertEqual(results["pinka-build"]["result"], "removed")
        self.assertIn(["gpasswd", "-d", "owner1", "pinka"], self.fake.calls)
        keys = (self.fake.root / "home/owner1/.ssh/authorized_keys").read_text()
        self.assertEqual(keys, "ssh-ed25519 AAAAC3Nz owner-key\n")
        self.assertTrue((self.fake.root / "home/researcher1").exists())
        # Nothing is locked or noted: accounts, groups and data go together.
        self.assertEqual(self.fake.ran("usermod"), [])
        self.assertTrue(self.fake.ran("groupdel"))
        self.assertFalse((self.fake.root / "var/lib/pinka/kept-accounts.json").exists())

    def test_paths_keep_the_record_to_the_end_and_leave_the_tooling_to_bootstrap(self) -> None:
        results = self.apply("paths")
        self.assertEqual(results["/var/lib/pinka"]["result"], "removed")
        record = results["/var/lib/pinka/install-record.json"]
        self.assertEqual(record["result"], "removed")
        # Without --purge-data the locked kept accounts' homes lie below it: it stays, empty.
        self.assertEqual(list((self.fake.root / "var/lib/pinka").iterdir()), [])
        self.assertEqual(
            record["reason"],
            f"/var/lib/pinka {mod.RULE_KEEPS}it holds the home of pinka-build "
            f"(/var/lib/pinka/pinka-build): {mod.HOMES_NEVER}",
        )
        self.assertFalse((self.fake.root / "etc/pinka").exists())
        self.assertFalse((self.fake.root / "usr/local/bin/restic").is_symlink())
        self.assertEqual(results["/srv/pinka"]["result"], "kept")
        self.assertTrue((self.fake.root / "srv/pinka/state/postgres/PG_VERSION").exists())
        self.assertEqual(results["/opt/pinka"]["result"], "pending")
        self.assertTrue((self.fake.root / "opt/pinka/bin/uv").exists())

    def test_an_item_that_raises_fails_alone(self) -> None:
        self.fake.answer(
            "docker", "rm", rc=1, err="Error response from daemon: device or resource busy"
        )
        self.fake.answer(
            "docker", "network", "rm", rc=1, err="Error: No such network: pinka-core_default"
        )
        self.fake.answer("docker", "image", "rm", rc=0)
        results = self.apply("compose")
        self.assertEqual(results["pinka-postgres"]["result"], "failed")
        self.assertIn("device or resource busy", results["pinka-postgres"]["reason"])
        self.assertEqual(results["pinka-core_default"]["result"], "already_gone")

    def outcome(self, command: str, err: str, rc: int = 1, done: str = "removed") -> Any:
        """What ``outcome`` makes of a command that failed with this message."""
        argv = command.split()
        self.fake.answer(*argv, rc=rc, err=err)
        return mod.outcome(mod.Host(self.fake.run, str(self.fake.root)), argv, done)

    def test_what_is_gone_already_is_not_failed(self) -> None:
        # What each command says on Ubuntu 24.04 (Docker 29, Incus 6.0.7) of what is not there.
        # A unit takes its tables, interface and network with it when it stops.
        for command, err in (
            (
                "docker network rm x",
                "Error response from daemon: network x not found\nexit status 1\n",
            ),
            ("docker image rm x:1", "Error response from daemon: No such image: x:1\n"),
            (
                "nft delete table inet x",
                "Error: Could not process rule: No such file or directory\n"
                "delete table inet x\n                  ^^^^^^\n",
            ),
            ("ip link delete x", 'Cannot find device "x"\n'),
            ("systemctl stop a b", "Failed to stop a: Unit a not loaded.\n" * 2),
            (
                "incus delete --force x",
                'Error: Failed checking instance exists "local:x": Failed to fetch instance "x" '
                'in project "main": Instance not found\n',
            ),
            ("incus storage delete x", "Error: Storage pool not found\n"),
            ("incus storage volume delete p x", "Error: Storage pool volume not found\n"),
            ("incus storage volume delete p x", "Error: Storage pool not found\n"),
            ("incus image delete x", "Error: Image not found\n"),
            ("incus image delete --project p x", 'Error: Fetch project "p": Project not found\n'),
            ("incus profile delete x", "Error: Profile not found\n"),
            ("incus project delete x", 'Error: Fetch project "x": Project not found\n'),
            ("incus network delete x", "Error: Failed loading network: Network not found\n"),
            ("incus network acl delete x", "Error: Network ACL not found\n"),
            ("incus config trust remove x", "Error: Certificate not found\n"),
            (
                # Another table has a name like it.
                "nft delete table inet x",
                "Error: No such file or directory; did you mean table 'y' in family inet?\n"
                "delete table inet x\n                  ^\n",
            ),
            ("gpasswd -d x y", "gpasswd: user 'x' is not a member of 'y'\n"),
        ):
            self.assertEqual(self.outcome(command, err), ("already_gone", ""), command)

    def test_a_failure_is_never_taken_for_gone(self) -> None:
        dead = (
            "failed to connect to the docker API at unix:///var/run/docker.sock; check if the path "
            "is correct and if the daemon is running: dial unix /var/run/docker.sock: connect: no "
            "such file or directory"
        )
        busy = "Failed to stop a: Unit a not loaded.\nFailed to stop b: Transaction is destructive."
        for command, err, why in (
            ("docker network rm x", f"{dead}\nexit status 1\n", dead),
            ("docker rm --force x", dead, dead),
            (
                "docker rm --force x",
                "Error response from daemon: cannot kill container: x: unknown",
                None,
            ),
            ("incus project delete x", "Error: Only empty projects can be removed.", None),
            # What is not there is not the instance.
            ("incus delete --force x", "Error: Stopping x: Storage volume not found", None),
            ("incus network acl delete x", "Error: Network not found", None),
            ("incus unheard of", "Error: Instance not found", None),
            (
                "incus project delete x",
                "Error: dial unix /var/lib/incus/unix.socket: connect: no such file or directory",
                None,
            ),
            (
                "nft delete table inet x",
                "Error: Operation not permitted\ndelete table inet x\n       ^^^^^\n",
                "Error: Operation not permitted",
            ),
            ("systemctl stop a b", busy, busy.splitlines()[0]),
            ("systemctl stop a", "Failed to connect to bus: No such file or directory", None),
            ("unheard of x", "warning: one\nit does not exist\n", "it does not exist"),
            ("ip link delete x", "", "exit status 1"),
        ):
            expected = f"{' '.join(command.split()[:3])}: {why or err}"
            self.assertEqual(self.outcome(command, err), ("failed", expected), command)
        # A command the host lacks, and one that sets something back, find nothing gone.
        gone = "Cannot find device"
        self.assertEqual(self.outcome("ip link delete x", gone, rc=127)[0], "failed")
        arch = "==> ERROR: module not found: 'nvidia'\n==> WARNING: errors were encountered\n"
        for command, err in (("mkinitcpio -P", arch), ("incus config unset x", "Error: not found")):
            self.assertEqual(self.outcome(command, err, done="restored")[0], "failed", command)

    def test_the_cause_is_named_where_the_error_only_announces_it(self) -> None:
        dpkg = (
            "dpkg: dependency problems prevent removal of b:\n a depends on b.\n\n"
            "dpkg: error processing package b (--remove):\n"
            " dependency problems - not removing\n"
            "dpkg: error processing package c (--remove):\n"
            " installed c package pre-removal script subprocess returned error exit status 1\n"
            "Errors were encountered while processing:\n b\n c\n"
        )
        self.assertEqual(
            mod.error_line(1, "", dpkg, "b"),
            "dpkg: error processing package b (--remove): dependency problems - not removing",
        )
        self.assertIn("package c (--remove): installed c", mod.error_line(1, "", dpkg, "c"))
        rpm = "error: Failed dependencies:\n\tlibx is needed by (installed) y-1.noarch\n"
        self.assertEqual(
            mod.error_line(1, "", rpm),
            "error: Failed dependencies: libx is needed by (installed) y-1.noarch",
        )


# Data a package script could delete, with the script that would.
DATA = {
    "/var/lib/docker/volumes/owner-db/_data/PG_VERSION": "18\n",
    "/var/lib/containerd/io.containerd.content.v1.content/blob": "x",
    "/var/lib/tailscale/tailscaled.state": "{}",
    "/var/lib/incus/database/global/db.bin": "x",
    "/srv/pinka/models/m1/weights.bin": "x",
}
SCRIPTS = {
    # The worst case: Docker's scripts delete nothing, these would on remove.
    "docker-ce": {"remove": ["/var/lib/docker"]},
    "containerd.io": {"remove": ["/var/lib/containerd"]},
    # As the packages' own postrm does on purge (Tailscale's, Zabbly's incus-base).
    "tailscale": {"purge": ["/var/lib/tailscale"]},
    "incus-base": {"purge": ["/var/lib/incus", "/var/cache/incus"]},
    # A broken script that deletes the research space.
    "jq": {"remove": ["/srv/pinka"]},
}


class KeptHomeTest(unittest.TestCase):
    """Uninstall never deletes a home or anything in one, --purge-data included."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)
        self.fake.file("home/researcher1/work/results.csv", "1,2\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_no_phase_removes_a_home_or_anything_in_it(self) -> None:
        for answer in ("userdel", "groupdel", "gpasswd"):
            self.fake.answer(answer, rc=0)
        removed: list[str] = []
        real_remove = mod.Host.remove

        def remove(host: mod.Host, name: str) -> None:
            removed.append(name)
            real_remove(host, name)

        p = params(self.fake, purge_data=True)
        mod.run_module(p, run=self.fake.run)
        with mock.patch.object(mod.Host, "remove", remove):
            for phase in mod.PHASES:
                mod.run_module({**p, "state": "apply", "phase": phase}, run=self.fake.run)
        homes = ["/home/researcher1", "/home/owner1", "/root"]
        touched = [n for n in removed for h in homes if n == h or n.startswith(f"{h}/")]
        self.assertEqual(touched, [])
        self.assertTrue(removed)  # the lab's data went
        self.assertEqual(
            (self.fake.root / "home/researcher1/work/results.csv").read_text(), "1,2\n"
        )
        self.assertTrue((self.fake.root / "home/researcher1/.profile").exists())
        userdels = [call for call in self.fake.calls if call[:1] == ["userdel"]]
        self.assertIn(["userdel", "researcher1"], userdels)
        self.assertTrue(all(len(call) == 2 for call in userdels), userdels)  # no -r, no -f

    def test_no_follow_up_prints_a_command(self) -> None:
        # A plain home, a link, a home with a space, a system directory, a shared home.
        cases = []
        plan = plan_of(self.fake, purge_data=True)
        cases.append(plan["follow_ups"][-1])
        self.assertEqual(plan["follow_ups"][-1], home_line(self.fake, "remove"))
        shutil.rmtree(self.fake.root / "home/researcher1")
        (self.fake.root / "home/researcher1").symlink_to(self.fake.root / "srv")
        cases.append(plan_of(self.fake, purge_data=True)["follow_ups"][-1])
        (self.fake.root / "home/researcher1").unlink()
        self.fake.file("home/research one/.profile", "")
        self.set_home("researcher1", "/home/research one")
        line = plan_of(self.fake, purge_data=True)["follow_ups"][-1]
        self.assertEqual(line, home_line(self.fake, "remove", "/home/research one"))
        cases.append(line)
        self.set_home("researcher1", "/home")
        cases.append(plan_of(self.fake, purge_data=True)["follow_ups"][-1])
        for line in cases:
            self.assertNotIn("rm ", line)
            self.assertIn("Look inside it before you remove it by hand", line)

    def test_a_missing_home_or_one_of_pinkas_own_says_nothing(self) -> None:
        shutil.rmtree(self.fake.root / "home/researcher1")
        (self.fake.root / "var/lib/pinka/pinka-build").mkdir(parents=True)
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(named(plan, "account")["researcher1"]["reason"], "pinka created it")
        self.assertEqual(named(plan, "account")["pinka-build"]["reason"], "pinka created it")
        self.assertFalse(any("/home/researcher1" in f for f in plan["follow_ups"]))
        self.assertFalse(any("/var/lib/pinka/pinka-build" in f for f in plan["follow_ups"]))
        # pinka's own account home goes with its state.
        state = named(plan, "state_dir")["/var/lib/pinka"]
        self.assertNotIn("/var/lib/pinka/pinka-build", state["keep"])

    def test_no_follow_up_and_no_afterwards_when_nothing_stays(self) -> None:
        shutil.rmtree(self.fake.root / "home/researcher1")
        rec_path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(rec_path.read_text())
        rec["added"]["components"]["tailscale"] = False
        rec_path.write_text(json.dumps(rec))
        (self.fake.root / "var/lib/pinka/git/deploy_key.pub").unlink()
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(plan["follow_ups"], [])
        self.assertNotIn("Afterwards:", mod.plan_text(plan))

    def set_home(self, name: str, home: str) -> None:
        lines = []
        for line in (self.fake.root / "etc/passwd").read_text().splitlines():
            fields = line.split(":")
            if fields[0] == name:
                fields[5] = home
            lines.append(":".join(fields))
        (self.fake.root / "etc/passwd").write_text("\n".join(lines) + "\n")

    def test_a_data_path_that_holds_a_home_stays(self) -> None:
        self.fake.file("srv/pinka/users/r1/notes.txt", "x")
        self.set_home("researcher1", "/srv/pinka/users/r1")
        data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("it holds the home of researcher1 (/srv/pinka/users/r1)", data["reason"])
        self.assertIn(f"{mod.RULE_KEEPS}it holds the home", data["reason"])
        self.assertIn(mod.HOMES_NEVER, data["reason"])
        self.assertTrue(data["reason"].endswith("so its files' UIDs become free"))

    def test_a_data_path_inside_a_home_stays(self) -> None:
        self.fake.answer("docker", "info", out="/home/owner1/docker\n")
        (self.fake.root / "home/owner1/docker").mkdir(parents=True)
        data = named(plan_of(self.fake, purge_data=True), "data")["/home/owner1/docker"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("it lies inside the home of owner1 (/home/owner1)", data["reason"])

    def test_a_home_linked_into_a_data_path_keeps_that_path(self) -> None:
        self.fake.file("srv/pinka/users/r1/notes.txt", "x")
        shutil.rmtree(self.fake.root / "home/researcher1")
        (self.fake.root / "home/researcher1").symlink_to(self.fake.root / "srv/pinka/users/r1")
        data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("it holds the home of researcher1 (/home/researcher1)", data["reason"])

    def test_a_home_below_the_state_directory_stays_there(self) -> None:
        self.fake.file("var/lib/pinka/r1home/notes.txt", "x")
        self.set_home("researcher1", "/var/lib/pinka/r1home")
        plan = plan_of(self.fake, purge_data=True)
        self.assertIn("/var/lib/pinka/r1home", named(plan, "state_dir")["/var/lib/pinka"]["keep"])
        self.assertIn("/var/lib/pinka/r1home", plan["follow_ups"][-1])

    def test_an_account_locked_earlier_has_its_home_named(self) -> None:
        locked_host(self.fake)
        plan = plan_of(self.fake)
        researcher = named(plan, "account")["researcher1"]
        self.assertEqual(researcher["action"], "keep")
        self.assertIn(home_line(self.fake, "lock"), plan["follow_ups"])


class DeletionRuleTest(unittest.TestCase):
    """One rule for every path uninstall deletes: no home, nothing across a mount point."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)
        self.fake.answer("systemctl", rc=0)
        for answer in ("groupdel", "gpasswd"):
            self.fake.answer(answer, rc=0)
        self.userdel_removes()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def userdel_removes(self) -> None:
        """userdel as on a host: it removes the account's first line from /etc/passwd."""

        def userdel(argv: Sequence[str]) -> tuple[int, str, str]:
            passwd = self.fake.root / "etc/passwd"
            lines = passwd.read_text().splitlines()
            first = next((n for n, x in enumerate(lines) if x.startswith(f"{argv[-1]}:")), None)
            if first is None:
                return 6, "", f"userdel: user '{argv[-1]}' does not exist"
            del lines[first]
            passwd.write_text("".join(f"{x}\n" for x in lines))
            return 0, "", ""

        self.fake.answers = [a for a in self.fake.answers if a[0][:1] != ("userdel",)]
        self.fake.answer_with("userdel", call=userdel)

    def set_home(self, name: str, home: str) -> None:
        KeptHomeTest.set_home(self, name, home)  # type: ignore[arg-type]

    def mount(self, *points: str) -> None:
        # As the kernel writes it: a space in a mount point as \040.
        lines = [
            f"{n} 1 0:{n} / {p.replace(' ', chr(92) + '040')} rw - ext4 /dev/vda{n} rw"
            for n, p in enumerate(points, 22)
        ]
        self.fake.file("proc/self/mountinfo", "".join(f"{line}\n" for line in lines))

    def planned(self, **overrides: Any) -> dict[str, Any]:
        p = params(self.fake, **overrides)
        mod.run_module(p, run=self.fake.run)
        return p

    def apply(
        self, p: dict[str, Any], phase: str, results: Sequence[dict[str, Any]] = ()
    ) -> dict[str, dict[str, Any]]:
        args = {**p, "state": "apply", "phase": phase, "results": list(results)}
        result = mod.run_module(args, run=self.fake.run)
        return {r["name"]: r for r in result["results"]}

    def accounts_gone(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        """The accounts phase's results, as the play passes them to the later phases."""
        args = {**p, "state": "apply", "phase": "accounts"}
        return list(mod.run_module(args, run=self.fake.run)["results"])

    def plan_file(self) -> Path:
        return self.fake.root / "run/pinka-uninstall/plan.json"

    def test_every_deletion_goes_through_the_rule(self) -> None:
        # Only Context.delete and delete_empty_dir delete (and Host's own
        # primitive they call, and Host.write's temporary file, which it moves
        # into place); no command removes a path. Every node is visited:
        # functions, methods, lambdas and module-level code.
        source = Path(mod.__file__).read_text()
        allowed = {"Context.delete", "Context.delete_empty_dir", "Host.remove", "Host.write"}
        deleting = {"remove", "rmdir", "rmtree", "unlink", "removedirs", "move", "truncate"}
        found: list[str] = []

        def callee(node: ast.Call) -> tuple[str, str, int]:
            func = node.func
            if isinstance(func, ast.Attribute):
                owner = func.value.id if isinstance(func.value, ast.Name) else ""
                return func.attr, owner, len(node.args)
            return (func.id if isinstance(func, ast.Name) else ""), "", len(node.args)

        def visit(node: ast.AST, where: tuple[str, ...]) -> None:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                where = (*where, node.name)
            elif isinstance(node, ast.Lambda):
                where = (*where, "<lambda>")
            if isinstance(node, ast.Call):
                name, owner, args = callee(node)
                # Path.replace/rename take one argument, os's two; str.replace two or three.
                moves = name in {"replace", "rename"} and (args == 1 or owner in {"os", "shutil"})
                if (name in deleting or moves) and ".".join(where) not in allowed:
                    found.append(f"{'.'.join(where) or '<module>'}:{node.lineno} {name}")
            for child in ast.iter_child_nodes(node):
                visit(child, where)

        visit(ast.parse(source), ())
        self.assertEqual(found, [])
        for literal in re.findall(r'\["(rm|rmdir|find|shred|unlink|truncate|mv)"', source):
            self.fail(f"a command deletes outside the rule: {literal}")

    def test_each_kind_of_path_keeps_a_home_it_holds(self) -> None:
        for path, kind in (
            ("/etc/pinka", "config"),
            ("/usr/local/lib/pinka", "path"),
            ("/opt/pinka", "tooling"),
            ("/srv/pinka", "data"),
        ):
            with self.subTest(path=path):
                self.fake.file(f"{path.lstrip('/')}/r1/notes.txt", "x")
                self.set_home("researcher1", f"{path}/r1")
                it = named(plan_of(self.fake, purge_data=True), kind)[path]
                self.assertEqual(it["action"], "keep")
                self.assertIn(f"{mod.RULE_KEEPS}it holds the home of researcher1", it["reason"])

    def test_a_home_written_with_dots_or_slashes_counts(self) -> None:
        self.fake.file("srv/pinka/users/r1/notes.txt", "x")
        for written in (
            "/srv/pinka/users//r1/",
            "/srv/pinka/models/../users/r1",
            "//srv/pinka/users/r1",
        ):
            with self.subTest(written=written):
                self.set_home("researcher1", written)
                data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
                self.assertEqual(data["action"], "keep")

    def test_the_record_and_the_state_entries_keep_a_home(self) -> None:
        self.set_home("researcher1", "/var/lib/pinka")
        plan = plan_of(self.fake, purge_data=True)
        record = named(plan, "record")["/var/lib/pinka/install-record.json"]
        self.assertEqual(record["action"], "keep")
        self.assertIn("lies inside the home of researcher1 (/var/lib/pinka)", record["reason"])
        p = self.planned(purge_data=True)
        self.apply(p, "paths")
        self.assertTrue((self.fake.root / "var/lib/pinka/install-record.json").exists())

    def test_a_state_entry_that_becomes_a_home_after_the_plan_stays(self) -> None:
        self.fake.file("var/lib/pinka/later/notes.txt", "x")
        p = self.planned(purge_data=True)
        self.set_home("owner1", "/var/lib/pinka/later")
        results = self.apply(p, "paths")
        self.assertIn(
            f"/var/lib/pinka/later {mod.RULE_KEEPS}it is the home of owner1",
            results["/var/lib/pinka"]["reason"],
        )
        self.assertEqual((self.fake.root / "var/lib/pinka/later/notes.txt").read_text(), "x")

    def test_a_passwd_byte_that_is_not_utf8_still_protects_every_home(self) -> None:
        self.fake.file("srv/pinka/users/r1/notes.txt", "x")
        self.set_home("researcher1", "/srv/pinka/users/r1")
        passwd = self.fake.root / "etc/passwd"
        passwd.write_bytes(passwd.read_bytes().replace(b"::/home/owner1", b":Jos\xe9:/home/owner1"))
        data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("the home of researcher1 (/srv/pinka/users/r1)", data["reason"])

    def test_a_hosts_passwd_that_cannot_be_read_keeps_every_path(self) -> None:
        host = mod.Host(self.fake.run, str(self.fake.root))
        ctx = mod.Context(host, params(self.fake, purge_data=True))
        ctx.passwd_homes = None  # as on a host (root /) whose /etc/passwd cannot be read
        why = mod.deletion_refusal(ctx, "/srv/pinka")
        self.assertEqual(why, f"the host's accounts ({mod.ACCOUNTS_FILE}) cannot be read")
        with mock.patch.object(mod.Host, "read_db", return_value=None):
            self.assertIsNone(
                mod.Context(mod.Host(self.fake.run, "/"), params(self.fake)).passwd_homes
            )
            self.assertEqual(mod.Context(host, params(self.fake)).passwd_homes, [])

    def test_only_a_home_written_as_slash_is_exempt(self) -> None:
        for written in ("/.", "/..", "///", "//"):
            with self.subTest(written=written):
                self.set_home("owner1", written)
                plan = plan_of(self.fake, purge_data=True)
                data = named(plan, "data")["/srv/pinka"]
                self.assertEqual(data["action"], "keep")
                self.assertIn("lies inside the home of owner1", data["reason"])

    def test_every_home_of_a_repeated_name_counts(self) -> None:
        self.fake.file("srv/pinka/users/r1/notes.txt", "x")
        passwd = self.fake.root / "etc/passwd"
        lines = passwd.read_text().splitlines()
        first = next(n for n, line in enumerate(lines) if line.startswith("owner1:"))
        lines.insert(first, "owner1:x:1000:1000::/srv/pinka/users/r1:/bin/bash")
        passwd.write_text("".join(f"{line}\n" for line in lines))
        data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("the home of owner1 (/srv/pinka/users/r1)", data["reason"])

    def test_a_service_account_from_before_pinka_is_no_exception(self) -> None:
        self.fake.file("srv/pinka/svc/notes.txt", "x")
        self.set_home("pinka-build", "/srv/pinka/svc")
        rec_path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(rec_path.read_text())
        rec.setdefault("preexisting", {}).setdefault("users", []).append("pinka-build")
        rec_path.write_text(json.dumps(rec))
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(named(plan, "account")["pinka-build"]["action"], "keep")
        data = named(plan, "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("the home of pinka-build (/srv/pinka/svc)", data["reason"])

    def test_tooling_goes_through_the_rule_only_when_it_existed_before_the_run(self) -> None:
        self.mount("/", "/opt/pinka/build")
        tooling = named(plan_of(self.fake, purge_data=True), "tooling")["/opt/pinka"]
        self.assertEqual(tooling["action"], "keep")
        p = self.planned(purge_data=True)
        self.assertEqual(self.apply(p, "paths")["/opt/pinka"]["result"], "kept")
        # Created by this run: bootstrap's own working directory, outside the rule.
        tooling = named(plan_of(self.fake, purge_data=True, opt_existed=False), "tooling")
        self.assertEqual(tooling["/opt/pinka"]["action"], "remove")
        p = self.planned(purge_data=True, opt_existed=False)
        self.assertEqual(self.apply(p, "paths")["/opt/pinka"]["result"], "pending")

    def test_a_repository_file_under_a_mount_stays_in_the_plan(self) -> None:
        self.mount("/", "/etc/apt/keyrings/pinka-docker-deb.asc")
        plan = plan_of(self.fake, purge_data=True)
        repo = named(plan, "repo_file")
        self.assertEqual(repo["/etc/apt/keyrings/pinka-docker-deb.asc"]["action"], "keep")
        self.assertEqual(
            repo["/etc/apt/sources.list.d/pinka-docker-deb.sources"]["action"], "remove"
        )

    def test_a_repeated_service_account_name_is_no_exception(self) -> None:
        self.fake.file("srv/pinka/svc/notes.txt", "x")
        passwd = self.fake.root / "etc/passwd"
        passwd.write_text(passwd.read_text() + "pinka-build:x:991:991::/srv/pinka/svc:/bin/sh\n")
        plan = plan_of(self.fake, purge_data=True)
        self.assertFalse(named(plan, "account")["pinka-build"]["exempt_home"])
        self.assertEqual(named(plan, "data")["/srv/pinka"]["action"], "keep")
        # At apply too, after its account went (as the plan's item says, as if
        # the plan had been made before the second line was written).
        p = self.planned(purge_data=True)
        plan = json.loads(self.plan_file().read_text())
        for it in plan["items"]:
            if it["kind"] == "account" and it["name"] == "pinka-build":
                it["exempt_home"] = True
            if it["kind"] == "data":
                it["action"] = "remove"
        self.plan_file().write_text(json.dumps(plan))
        results = self.apply(p, "paths", self.accounts_gone(p))
        self.assertEqual(results["/srv/pinka"]["result"], "kept")
        self.assertIn("the home of pinka-build (/srv/pinka/svc)", results["/srv/pinka"]["reason"])
        self.assertEqual((self.fake.root / "srv/pinka/svc/notes.txt").read_text(), "x")

    def test_a_service_account_name_written_again_after_its_removal_is_no_exception(
        self,
    ) -> None:
        # The plan let pinka-build's home go with its account; after the accounts
        # phase an account of that name is written again, once, with its home in
        # the lab's data: it is not the account this run removed.
        self.fake.file("srv/pinka/svc/notes.txt", "x")
        self.set_home("pinka-build", "/srv/pinka/svc")
        p = self.planned(purge_data=True)
        earlier = self.accounts_gone(p)
        passwd = self.fake.root / "etc/passwd"
        self.assertNotIn("pinka-build:", passwd.read_text())
        passwd.write_text(passwd.read_text() + "pinka-build:x:992:992::/srv/pinka/svc:/bin/sh\n")
        results = self.apply(p, "paths", earlier)
        self.assertEqual(results["/srv/pinka"]["result"], "kept")
        self.assertIn("the home of pinka-build (/srv/pinka/svc)", results["/srv/pinka"]["reason"])
        self.assertEqual((self.fake.root / "srv/pinka/svc/notes.txt").read_text(), "x")

    def test_a_service_account_home_that_counts_as_slash_keeps_every_path(self) -> None:
        for written in ("", "var/lib/x", "/.", "//"):
            with self.subTest(written=written):
                self.set_home("pinka-build", written)
                plan = plan_of(self.fake, purge_data=True)
                self.assertTrue(named(plan, "account")["pinka-build"]["exempt_home"])
                data = named(plan, "data")["/srv/pinka"]
                self.assertEqual(data["action"], "keep")
                self.assertIn("pinka-build", data["reason"])

    def test_an_empty_or_relative_home_counts_as_slash(self) -> None:
        for written, word in (("", "empty"), ("home/owner1", "relative (home/owner1)")):
            with self.subTest(written=written):
                self.set_home("owner1", written)
                plan = plan_of(self.fake, purge_data=True)
                for kind in ("data", "config", "path"):
                    for it in named(plan, kind).values():
                        self.assertEqual(it["action"], "keep", it["name"])
                        self.assertIn(
                            f"the home of owner1 in /etc/passwd is {word}, which counts as /: "
                            "fix its entry in /etc/passwd",
                            it["reason"],
                        )

    def test_whether_tooling_existed_comes_from_the_plan_at_apply(self) -> None:
        # The play passes opt_existed to the plan only (tasks/phase.yml does not).
        self.mount("/", "/opt/pinka/build")
        for existed, result in ((False, "pending"), (True, "kept")):
            with self.subTest(existed=existed):
                p = self.planned(purge_data=True, opt_existed=existed)
                self.assertIs(json.loads(self.plan_file().read_text())["opt_existed"], existed)
                play = {k: v for k, v in p.items() if k != "opt_existed"}
                self.assertEqual(self.apply(play, "paths")["/opt/pinka"]["result"], result)

    def test_the_report_names_what_stays_that_the_plan_let_go(self) -> None:
        # A service account's home the plan let go stays when its account's
        # removal failed; the report lists it with the kept homes.
        self.fake.file("srv/pinka/svc/notes.txt", "x")
        self.set_home("pinka-build", "/srv/pinka/svc")
        p = self.planned(purge_data=True)
        self.fake.answer("userdel", "pinka-build", rc=8, err="userdel: in use")
        results = self.accounts_gone(p)
        results += list(self.apply(p, "paths", results).values())
        mod.run_module({**p, "state": "report", "results": results}, run=self.fake.run)
        report = json.loads((self.fake.root / "var/log/pinka-uninstall/r.json").read_text())
        self.assertIn(
            "The home /srv/pinka/svc of pinka-build stays with the account, whose removal did "
            "not happen (the report says why): uninstall never deletes a home. Look inside it "
            "before you remove it by hand.",
            report["follow_ups"],
        )
        self.assertFalse(any("removed account pinka-build" in f for f in report["follow_ups"]))

    def test_the_report_names_a_removed_accounts_home_that_stayed(self) -> None:
        # Its account went, but the data holding its home stayed (a mount below it).
        self.fake.file("srv/pinka/svc/notes.txt", "x")
        self.set_home("pinka-build", "/srv/pinka/svc")
        p = self.planned(purge_data=True)
        results = self.accounts_gone(p)
        self.mount("/", "/srv/pinka/models")
        results += list(self.apply(p, "paths", results).values())
        mod.run_module({**p, "state": "report", "results": results}, run=self.fake.run)
        report = json.loads((self.fake.root / "var/log/pinka-uninstall/r.json").read_text())
        self.assertTrue(
            any(
                f.startswith("The home /srv/pinka/svc of the removed account pinka-build stays")
                for f in report["follow_ups"]
            )
        )

    def test_a_drop_in_directory_the_rule_keeps_is_named(self) -> None:
        # A mount above the file keeps nothing of it (rule (b) looks at and below
        # a path); the empty .d directory that is the mount point stays, named.
        self.fake.answer("/usr/sbin/sshd", rc=0)
        self.fake.answer("visudo", rc=0)
        p = self.planned(purge_data=True)
        drop_in = "/etc/systemd/system/nvidia-cdi-refresh.service.d"
        self.mount("/", drop_in)
        cdi = self.apply(p, "dropins")[f"{drop_in}/50-pinka.conf"]
        self.assertEqual(cdi["result"], "removed")
        self.assertEqual(
            cdi["reason"],
            f"{drop_in} {mod.RULE_KEEPS}a mount point lies at it or below it ({drop_in}): "
            "uninstall never deletes across one",
        )
        self.assertTrue((self.fake.root / drop_in.lstrip("/")).is_dir())

    def test_the_report_lists_the_packages_left_with_their_configuration(self) -> None:
        installed = {"bash", "openssh-server", *SCRIPTS, "incus", "libfoo"}
        FakeDpkg(self.fake, installed, SCRIPTS, set())
        self.fake.answer("apt-get", "--simulate", "autoremove", out="Remv libfoo [1]\n")
        p = self.planned(purge_data=True)
        results = list(self.apply(p, "packages").values())
        deps = next(r for r in results if r["kind"] == "dependencies")
        self.assertIn(f"{mod.DEPENDENCIES_NOT_PURGED}libfoo", deps["reason"])
        mod.run_module({**p, "state": "report", "results": results}, run=self.fake.run)
        report = json.loads((self.fake.root / "var/log/pinka-uninstall/r.json").read_text())
        line = next(f for f in report["follow_ups"] if f.startswith("Removed, not purged"))
        self.assertIn("containerd.io, docker-ce, incus, jq, libfoo.", line)
        self.assertNotIn("tailscale", line)

    def record_path(self) -> Path:
        return Path(self.fake.root, str(mod.NAMES["removed_accounts"]).lstrip("/"))

    def test_each_removed_account_is_recorded_before_it_goes(self) -> None:
        order: list[str] = []
        record = self.record_path()

        def userdel(argv: Sequence[str]) -> tuple[int, str, str]:
            entries = json.loads(record.read_text())["accounts"] if record.exists() else []
            order.append(f"{argv[-1]}:{any(e['name'] == argv[-1] for e in entries)}")
            return 0, "", ""

        self.fake.answer_with("userdel", call=userdel)
        p = self.planned(purge_data=True)
        results = self.accounts_gone(p)
        self.assertEqual(
            sorted(order), ["pinka-build:True", "refplat-api:True", "researcher1:True"]
        )
        data = json.loads(record.read_text())
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        self.assertEqual((record.parent.stat().st_mode & 0o777), 0o700)
        r1 = next(e for e in data["accounts"] if e["name"] == "researcher1")
        self.assertEqual(
            {k: r1[k] for k in mod.RECORDED},
            {
                "name": "researcher1",
                "uid": "1001",
                "gid": "1001",
                "group": "researcher1",
                "home": "/home/researcher1",
            },
        )
        self.assertRegex(r1["removed_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue(all(r["result"] == "removed" for r in results if r["kind"] == "account"))
        self.assertEqual(r1["run"], json.loads(self.plan_file().read_text())["run"])
        # A second run of the plan records nothing twice; the accounts are gone.
        self.fake.answer("userdel", rc=6, err="userdel: user does not exist")
        results = [r for r in self.accounts_gone(p) if r["kind"] == "account"]
        self.assertEqual(len(json.loads(record.read_text())["accounts"]), 3)
        self.assertEqual(len(results), 3)
        self.assertEqual({r["result"] for r in results}, {"already_gone"})

    def test_no_account_goes_when_the_record_cannot_be_written_or_trusted(self) -> None:
        p = self.planned(purge_data=True)
        record = self.record_path()
        for case in ("unwritable", "others_write", "malformed", "no_numeric_ids", "other_digits"):
            with self.subTest(case=case):
                self.fake.calls.clear()
                shutil.rmtree(record.parent, ignore_errors=True)
                if case == "unwritable":
                    record.parent.parent.mkdir(parents=True, exist_ok=True)
                    record.parent.write_text("not a directory")
                elif case == "others_write":
                    self.fake.file(
                        mod.NAMES["removed_accounts"].lstrip("/"), '{"accounts": []}', 0o666
                    )
                elif case == "malformed":
                    self.fake.file(mod.NAMES["removed_accounts"].lstrip("/"), "{", 0o600)
                elif case == "no_numeric_ids":
                    self.fake.file(
                        mod.NAMES["removed_accounts"].lstrip("/"),
                        '{"accounts": [{"name": "r", "uid": "x", "gid": "1"}]}',
                        0o600,
                    )
                else:
                    self.fake.file(
                        mod.NAMES["removed_accounts"].lstrip("/"),
                        '{"accounts": [{"name": "r", "uid": "\u00b2", "gid": "1"}]}',
                        0o600,
                    )
                results = [r for r in self.accounts_gone(p) if r["kind"] == "account"]
                self.assertTrue(all(r["result"] == "failed" for r in results), results)
                self.assertTrue(
                    all(
                        "not removed: the record of removed accounts" in r["reason"]
                        for r in results
                    )
                )
                self.assertEqual(self.fake.ran("userdel"), [])
                if record.parent.is_file():
                    record.parent.unlink()
        # A record that cannot be trusted keeps every path too.
        self.fake.file(mod.NAMES["removed_accounts"].lstrip("/"), '{"accounts": []}', 0o666)
        data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("the record of removed accounts cannot be trusted", data["reason"])

    def test_a_kept_home_of_an_earlier_uninstall_stays_on_a_later_one(self) -> None:
        # An earlier uninstall removed researcher2 and kept its home inside the
        # lab's data; the account is gone from /etc/passwd.
        self.fake.file("srv/pinka/users/r2/notes.txt", "x")
        entry = {
            "name": "researcher2",
            "uid": "1002",
            "gid": "1002",
            "group": "researcher2",
            "home": "/srv/pinka/users/r2",
            "removed_at": "2026-11-01T00:00:00Z",
        }
        self.fake.file(
            mod.NAMES["removed_accounts"].lstrip("/"),
            json.dumps({"schema_version": 1, "accounts": [entry]}),
            0o600,
        )
        data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")
        self.assertIn(
            "it holds the kept home of researcher2 (/srv/pinka/users/r2), whose account an "
            "earlier uninstall removed",
            data["reason"],
        )
        p = self.planned(purge_data=True)
        plan = json.loads(self.plan_file().read_text())
        for it in plan["items"]:
            if it["kind"] == "data":
                it["action"] = "remove"
        self.plan_file().write_text(json.dumps(plan))
        results = self.apply(p, "paths", self.accounts_gone(p))
        self.assertEqual(results["/srv/pinka"]["result"], "kept")
        self.assertEqual((self.fake.root / "srv/pinka/users/r2/notes.txt").read_text(), "x")
        # Gone from the disk, it keeps nothing; a service account's entry of an
        # earlier run is no exception, unless it is this run's account's home.
        shutil.rmtree(self.fake.root / "srv/pinka/users/r2")
        self.assertEqual(
            named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]["action"], "remove"
        )
        entry = {**entry, "name": "pinka-build", "home": "/srv/pinka/old-build"}
        self.fake.file("srv/pinka/old-build/x", "x")
        self.fake.file(
            mod.NAMES["removed_accounts"].lstrip("/"),
            json.dumps({"schema_version": 1, "accounts": [entry]}),
            0o600,
        )
        data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("kept home of pinka-build (/srv/pinka/old-build)", data["reason"])

    def test_a_failed_removal_takes_its_entry_out_and_a_later_run_records_it_once(self) -> None:
        # pinka-build's removal fails (logged in): its entry goes again, so a
        # later uninstall (a new plan, a new run mark) treats it as this run's
        # account: its home goes with the data, and the record holds it once.
        self.fake.file("srv/pinka/svc/notes.txt", "x")
        self.set_home("pinka-build", "/srv/pinka/svc")
        self.fake.answer(
            "userdel", "pinka-build", rc=8, err="userdel: user pinka-build is logged in"
        )
        p = self.planned(purge_data=True)
        results = {r["name"]: r for r in self.accounts_gone(p) if r["kind"] == "account"}
        self.assertEqual(results["pinka-build"]["result"], "failed")
        entries = json.loads(self.record_path().read_text())["accounts"]
        self.assertNotIn("pinka-build", [e["name"] for e in entries])
        self.assertIn("researcher1", [e["name"] for e in entries])
        self.userdel_removes()
        p = self.planned(purge_data=True)
        results = self.apply(p, "paths", self.accounts_gone(p))
        self.assertEqual(results["/srv/pinka"]["result"], "removed")
        entries = json.loads(self.record_path().read_text())["accounts"]
        self.assertEqual([e["name"] for e in entries].count("pinka-build"), 1)

    def test_an_earlier_runs_entry_is_never_exempt_from_a_purge_or_otherwise(self) -> None:
        # recorded_homes itself: this run's entry of an exempt account's home is
        # exempt in the paths phase only; with exempt=False (a package's purge)
        # it counts; an earlier run's entry always counts.
        (self.fake.root / "srv/svc").mkdir(parents=True)
        ctx = mod.Context(make_host(self.fake), params(self.fake, purge_data=True))
        ctx.run, ctx.exempt = "now", {"pinka-build"}
        ctx.plan_homes = [("pinka-build", "/srv/svc")]
        ctx.passwd_homes = [n for n in ctx.passwd_homes or [] if n[0] != "pinka-build"]
        entry = {"name": "pinka-build", "uid": "990", "gid": "990", "home": "/srv/svc"}
        ctx.removed = [{**entry, "run": "now"}]
        self.assertEqual(mod.recorded_homes(ctx), [])
        self.assertEqual(mod.recorded_homes(ctx, exempt=False), [("pinka-build", "/srv/svc")])
        ctx.removed = [{**entry, "run": "earlier"}]
        self.assertEqual(mod.recorded_homes(ctx), [("pinka-build", "/srv/svc")])

    def test_a_purge_keeps_a_recorded_home_its_package_would_delete(self) -> None:
        installed = {"bash", "openssh-server", *SCRIPTS, "incus"}
        FakeDpkg(self.fake, installed, SCRIPTS, set())
        self.fake.file("var/lib/tailscale/old/notes.txt", "x")
        entry = {
            "name": "researcher2",
            "uid": "1002",
            "gid": "1002",
            "group": "researcher2",
            "home": "/var/lib/tailscale/old",
            "removed_at": "2026-11-01T00:00:00Z",
        }
        self.fake.file(
            mod.NAMES["removed_accounts"].lstrip("/"),
            json.dumps({"schema_version": 1, "accounts": [entry]}),
            0o600,
        )
        p = self.planned(purge_data=True)
        results = self.apply(p, "packages")
        self.assertIn(
            "kept home of researcher2 (/var/lib/tailscale/old)", results["tailscale"]["reason"]
        )
        self.assertNotIn("tailscale", {n for c in self.fake.ran("dpkg", "--purge") for n in c[2:]})

    def test_a_recorded_home_that_is_a_dangling_link_still_counts(self) -> None:
        (self.fake.root / "srv/pinka/users").mkdir(parents=True, exist_ok=True)
        (self.fake.root / "srv/pinka/users/r2").symlink_to("/nonexistent/r2")
        entry = {
            "name": "researcher2",
            "uid": "1002",
            "gid": "1002",
            "group": "researcher2",
            "home": "/srv/pinka/users/r2",
            "removed_at": "2026-11-01T00:00:00Z",
        }
        self.fake.file(
            mod.NAMES["removed_accounts"].lstrip("/"),
            json.dumps({"schema_version": 1, "accounts": [entry]}),
            0o600,
        )
        data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")

    def test_the_deletion_commands_leave_only_the_record(self) -> None:
        keep = self.fake.root / "var/lib/pinka-kept"
        self.fake.file("var/lib/pinka-kept/backup/secrets/password", "x", 0o600)
        self.fake.file("var/lib/pinka-kept/README.txt", "x", 0o600)
        self.fake.file("var/lib/pinka-kept/removed-accounts.json", "{}", 0o600)
        (keep / "backup/restic").symlink_to("/nowhere/restic")
        command = mod.keep_deletion(str(keep)).replace(
            f"! -path {mod.NAMES['removed_accounts']}", f"! -path {keep}/removed-accounts.json"
        )
        subprocess.run(["bash", "-c", command], check=True)
        self.assertEqual(sorted(p.name for p in keep.rglob("*")), ["removed-accounts.json"])

    def test_an_earlier_runs_entry_of_the_same_service_home_keeps_it(self) -> None:
        # An earlier uninstall recorded pinka-build with this home and kept it
        # (a mount, an interruption); a reinstall made the account again with
        # the same home. This run exempts its own entry only, not the earlier.
        self.fake.file("srv/pinka/svc/old-files", "x")
        self.set_home("pinka-build", "/srv/pinka/svc")
        earlier = {
            "name": "pinka-build",
            "uid": "990",
            "gid": "990",
            "group": "pinka-build",
            "home": "/srv/pinka/svc",
            "removed_at": "2026-11-01T00:00:00Z",
            "run": "earlier",
        }
        self.fake.file(
            mod.NAMES["removed_accounts"].lstrip("/"),
            json.dumps({"schema_version": 1, "accounts": [earlier]}),
            0o600,
        )
        p = self.planned(purge_data=True)
        results = self.apply(p, "paths", self.accounts_gone(p))
        self.assertEqual(results["/srv/pinka"]["result"], "kept")
        self.assertIn("kept home of pinka-build (/srv/pinka/svc)", results["/srv/pinka"]["reason"])
        entries = json.loads(self.record_path().read_text())["accounts"]
        runs = [e["run"] for e in entries if e["name"] == "pinka-build"]
        self.assertEqual(runs[:1], ["earlier"])
        self.assertEqual(len(runs), 2)

    def test_a_purge_keeps_this_runs_service_home_until_its_account_is_gone(self) -> None:
        # The packages phase runs before the accounts phase: no exemption there,
        # not even for an entry of this run that is an exempt account's home.
        installed = {"bash", "openssh-server", *SCRIPTS, "incus"}
        FakeDpkg(self.fake, installed, SCRIPTS, set())
        (self.fake.root / "var/lib/tailscale/svc").mkdir(parents=True)
        self.set_home("pinka-build", "/var/lib/tailscale/svc")
        p = self.planned(purge_data=True)
        run = json.loads(self.plan_file().read_text())["run"]
        mine = {
            "name": "pinka-build",
            "uid": "990",
            "gid": "990",
            "group": "pinka-build",
            "home": "/var/lib/tailscale/svc",
            "removed_at": "2026-11-27T00:00:00Z",
            "run": run,
        }
        self.fake.file(
            mod.NAMES["removed_accounts"].lstrip("/"),
            json.dumps({"schema_version": 1, "accounts": [mine]}),
            0o600,
        )
        results = self.apply(p, "packages")
        # Kept by its passwd line here (the account is still there before the
        # accounts phase); recorded_homes' own part is tested directly above.
        self.assertIn(
            "the home of pinka-build (/var/lib/tailscale/svc)", results["tailscale"]["reason"]
        )
        self.assertNotIn("tailscale", {n for c in self.fake.ran("dpkg", "--purge") for n in c[2:]})

    def test_the_uninstall_page_gives_the_same_deletion_commands(self) -> None:
        page = (Path(mod.__file__).parents[4] / "docs/how-to/uninstall.md").read_text()
        for part in mod.keep_deletion(mod.NAMES["keep_dir"]).split(" && "):
            self.assertIn(f"sudo {part}\n", page)

    def test_root_is_a_home_like_any_other(self) -> None:
        self.fake.file("srv/pinka/root/notes.txt", "x")
        self.set_home("root", "/srv/pinka/root")
        data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
        self.assertEqual(data["action"], "keep")
        self.assertIn("the home of root (/srv/pinka/root)", data["reason"])

    def test_only_the_written_home_slash_is_exempt(self) -> None:
        self.set_home("owner1", "/")
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(named(plan, "data")["/srv/pinka"]["action"], "remove")
        self.assertEqual(named(plan, "config")["/etc/pinka"]["action"], "remove")
        # A home that is a link to / is not exempt: it holds everything.
        (self.fake.root / "home/link").symlink_to(self.fake.root)
        self.set_home("owner1", "/home/link")
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(named(plan, "data")["/srv/pinka"]["action"], "keep")

    def test_a_service_accounts_home_goes_only_when_its_account_goes(self) -> None:
        (self.fake.root / "var/lib/pinka/pinka-build").mkdir(parents=True)
        # A researcher's home in the same place stays, --purge-data included.
        self.fake.file("var/lib/pinka/r1/notes.txt", "x")
        self.set_home("researcher1", "/var/lib/pinka/r1")
        keep = named(plan_of(self.fake, purge_data=True), "state_dir")["/var/lib/pinka"]["keep"]
        self.assertIn("/var/lib/pinka/r1", keep)
        self.assertNotIn("/var/lib/pinka/pinka-build", keep)
        p = self.planned(purge_data=True)
        self.apply(p, "paths", self.accounts_gone(p))
        self.assertFalse((self.fake.root / "var/lib/pinka/pinka-build").exists())
        self.assertEqual((self.fake.root / "var/lib/pinka/r1/notes.txt").read_text(), "x")

    def test_a_service_accounts_home_stays_while_its_account_is_there(self) -> None:
        # Not yet removed (the paths phase without the accounts phase's results),
        # or its removal failed: its home is no exception.
        self.fake.file("srv/pinka/svc/notes.txt", "x")
        self.set_home("pinka-build", "/srv/pinka/svc")
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(named(plan, "data")["/srv/pinka"]["action"], "remove")
        p = self.planned(purge_data=True)
        results = self.apply(p, "paths")
        self.assertEqual(results["/srv/pinka"]["result"], "kept")
        self.assertIn("the home of pinka-build (/srv/pinka/svc)", results["/srv/pinka"]["reason"])
        self.fake.answer(
            "userdel", "pinka-build", rc=8, err="userdel: user pinka-build is currently used"
        )
        earlier = self.accounts_gone(p)
        self.assertEqual(
            next(r for r in earlier if r["name"] == "pinka-build" and r["kind"] == "account")[
                "result"
            ],
            "failed",
        )
        results = self.apply(p, "paths", earlier)
        self.assertEqual(results["/srv/pinka"]["result"], "kept")
        self.assertEqual((self.fake.root / "srv/pinka/svc/notes.txt").read_text(), "x")
        # Once it went, its home goes with the data.
        self.userdel_removes()
        results = self.apply(p, "paths", self.accounts_gone(p))
        self.assertEqual(results["/srv/pinka"]["result"], "removed")

    def test_a_mount_point_at_or_below_a_path_keeps_it(self) -> None:
        self.fake.file("srv/pinka/models/m.bin", "x")
        for point in ("/srv/pinka", "/srv/pinka/models"):
            with self.subTest(point=point):
                self.mount("/", point)
                data = named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]
                self.assertEqual(data["action"], "keep")
                self.assertIn(f"a mount point lies at it or below it ({point})", data["reason"])
        # One above it does not.
        self.mount("/", "/srv")
        self.assertEqual(
            named(plan_of(self.fake, purge_data=True), "data")["/srv/pinka"]["action"], "remove"
        )

    def test_a_mount_point_with_an_escaped_space_counts(self) -> None:
        self.mount("/", "/etc/pinka/a\\040b")
        self.assertEqual(
            mod.mount_points(mod.Host(self.fake.run, str(self.fake.root))), ["/", "/etc/pinka/a b"]
        )
        self.assertEqual(named(plan_of(self.fake), "config")["/etc/pinka"]["action"], "keep")

    def test_the_rule_is_read_again_at_apply(self) -> None:
        # A mount made after the plan keeps the path; so does a bind mount on a unit's leftovers.
        p = self.planned(purge_data=True)
        self.mount("/", "/etc/pinka/bound", "/usr/local/lib/pinka")
        results = self.apply(p, "paths")
        self.assertEqual(results["/etc/pinka"]["result"], "kept")
        self.assertIn(
            "a mount point lies at it or below it (/etc/pinka/bound)",
            results["/etc/pinka"]["reason"],
        )
        self.assertEqual(results["/usr/local/lib/pinka"]["result"], "kept")
        self.assertTrue((self.fake.root / "etc/pinka").exists())
        self.assertFalse((self.fake.root / "srv/pinka").exists())

    def test_a_file_bind_mounted_at_apply_stays(self) -> None:
        # Drop-ins and the holds file go through the same rule.
        self.fake.answer("/usr/sbin/sshd", rc=0)
        self.fake.answer("visudo", rc=0)
        p = self.planned(purge_data=True)
        self.mount(
            "/",
            "/etc/ssh/sshd_config.d/10-pinka.conf",
            "/etc/apt/preferences.d/pinka-pins",
        )
        dropins = self.apply(p, "dropins")
        self.assertEqual(dropins["/etc/ssh/sshd_config.d/10-pinka.conf"]["result"], "kept")
        self.assertIn(mod.RULE_KEEPS, dropins["/etc/ssh/sshd_config.d/10-pinka.conf"]["reason"])
        self.assertTrue((self.fake.root / "etc/ssh/sshd_config.d/10-pinka.conf").exists())
        self.assertFalse((self.fake.root / "etc/sudoers.d/90-pinka-admin").exists())

    def test_a_removed_accounts_home_is_kept_after_its_passwd_line_is_gone(self) -> None:
        p = self.planned(purge_data=True)
        plan = json.loads(self.plan_file().read_text())
        for it in plan["items"]:
            if it["kind"] == "account" and it["name"] == "researcher1":
                it["home"] = "/etc/pinka/r1"
        self.plan_file().write_text(json.dumps(plan))
        self.fake.file("etc/pinka/r1/notes.txt", "x")
        passwd = self.fake.root / "etc/passwd"
        passwd.write_text(
            "".join(
                f"{line}\n"
                for line in passwd.read_text().splitlines()
                if not line.startswith("researcher1:")
            )
        )
        results = self.apply(p, "paths")
        self.assertEqual(results["/etc/pinka"]["result"], "kept")
        self.assertIn("the home of researcher1 (/etc/pinka/r1)", results["/etc/pinka"]["reason"])
        self.assertEqual((self.fake.root / "etc/pinka/r1/notes.txt").read_text(), "x")

    def test_an_unreadable_mount_table_keeps_every_path(self) -> None:
        host = mod.Host(self.fake.run, "/")
        with mock.patch.object(mod.Host, "read", return_value=None):
            self.assertIsNone(mod.mount_points(host))
        with mock.patch.object(mod, "mount_points", return_value=None):
            plan = plan_of(self.fake, purge_data=True)
            p = self.planned(purge_data=True)
            results = self.apply(p, "paths")
        for kind in ("data", "config", "path", "tooling"):
            for it in named(plan, kind).values():
                self.assertEqual(it["action"], "keep", it["name"])
                self.assertIn(
                    f"the host's mount table ({mod.MOUNTINFO}) cannot be read", it["reason"]
                )
        self.assertTrue((self.fake.root / "srv/pinka").exists())
        self.assertNotIn(
            "removed", {r["result"] for r in results.values() if r["kind"] in mod.DELETES_ITS_NAME}
        )

    def test_a_purge_that_would_delete_a_path_that_stays_is_a_removal(self) -> None:
        installed = {"bash", "openssh-server", *SCRIPTS, "incus"}
        FakeDpkg(self.fake, installed, SCRIPTS, set())
        self.fake.file("var/lib/tailscale/r1/notes.txt", "x")
        self.set_home("researcher1", "/var/lib/tailscale/r1")
        plan = plan_of(self.fake, purge_data=True)
        self.assertIn(
            "its purge deletes /var/lib/tailscale, which stays: it holds the home",
            named(plan, "package")["tailscale"]["reason"],
        )
        p = self.planned(purge_data=True)
        results = self.apply(p, "packages")
        self.assertIn(
            "removed, not purged: its purge deletes /var/lib/tailscale",
            results["tailscale"]["reason"],
        )
        self.assertEqual(
            self.fake.ran("dpkg", "--remove"),
            [["dpkg", "--remove", "containerd.io", "docker-ce", "incus", "jq", "tailscale"]],
        )
        self.assertNotIn("tailscale", {n for c in self.fake.ran("dpkg", "--purge") for n in c[2:]})
        self.assertEqual((self.fake.root / "var/lib/tailscale/r1/notes.txt").read_text(), "x")

    def test_a_purge_that_would_delete_a_configuration_file_that_stays_is_a_removal(
        self,
    ) -> None:
        installed = {"bash", "openssh-server", *SCRIPTS, "incus", "incus-base"}
        conffiles = {
            "tailscale": ["/etc/default/tailscaled 0123456789abcdef0123456789abcdef"],
            "incus-base": ["/etc/incus/a b.conf 0123456789abcdef0123456789abcdef obsolete"],
        }
        rec_path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(rec_path.read_text())
        rec["added"]["packages"].append("incus-base")
        rec_path.write_text(json.dumps(rec))
        FakeDpkg(self.fake, installed, SCRIPTS, set(), conffiles)
        self.mount("/", "/etc/default/tailscaled", "/etc/incus/a b.conf")
        p = self.planned(purge_data=True)
        results = self.apply(p, "packages")
        for name, path in (
            ("tailscale", "/etc/default/tailscaled"),
            ("incus-base", "/etc/incus/a b.conf"),
        ):
            self.assertIn(
                f"removed, not purged: its purge deletes its configuration file {path}, which "
                f"{mod.RULE_KEEPS}a mount point lies at it or below it ({path})",
                results[name]["reason"],
            )
        self.assertEqual(self.fake.ran("dpkg", "--purge"), [])
        # Without the mounts, both are purged.
        self.mount("/")
        FakeDpkg(self.fake, installed | {"tailscale", "incus-base"}, SCRIPTS, set(), conffiles)
        self.apply(p, "packages")
        self.assertEqual(
            [c[2:] for c in self.fake.ran("dpkg", "--purge")], [["incus-base", "tailscale"]]
        )

    def test_configuration_files_that_cannot_be_read_mean_no_purge(self) -> None:
        installed = {"bash", "openssh-server", *SCRIPTS, "incus"}
        FakeDpkg(self.fake, installed, SCRIPTS, set())
        self.fake.answer("dpkg-query", "-W", "-f", "${Conffiles}\n", rc=1, err="dpkg-query: error")
        p = self.planned(purge_data=True)
        results = self.apply(p, "packages")
        self.assertIn(
            "its configuration files cannot be read (dpkg-query: error), "
            "so its purge is not checked",
            results["tailscale"]["reason"],
        )
        self.assertEqual(self.fake.ran("dpkg", "--purge"), [])

    def test_a_purge_across_a_mount_point_is_a_removal(self) -> None:
        installed = {"bash", "openssh-server", *SCRIPTS, "incus"}
        FakeDpkg(self.fake, installed, SCRIPTS, set())
        self.mount("/", "/var/lib/tailscale")
        p = self.planned(purge_data=True)
        results = self.apply(p, "packages")
        self.assertIn(
            "a mount point lies at it or below it (/var/lib/tailscale)",
            results["tailscale"]["reason"],
        )
        purged = {n for c in self.fake.ran("dpkg", "--purge") for n in c[2:]}
        self.assertNotIn("tailscale", purged)


class KeptDataTest(unittest.TestCase):
    """Without --purge-data nothing kept is lost: not to a package script, not with a path."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)
        rec_path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(rec_path.read_text())
        rec["added"]["packages"].append("incus-base")
        rec_path.write_text(json.dumps(rec))
        for name, text in DATA.items():
            self.fake.file(name, text)
        self.installed = {"bash", "openssh-server", *SCRIPTS, "incus"}
        commands = mock.patch.object(mod.Host, "has", lambda _, name: name in self.fake.commands)
        commands.start()
        self.addCleanup(commands.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def apply(self, phase: str, **overrides: Any) -> dict[str, dict[str, Any]]:
        p = params(self.fake, **overrides)
        mod.run_module(p, run=self.fake.run)
        return self.applied(phase, **overrides)

    def applied(self, phase: str, **overrides: Any) -> dict[str, dict[str, Any]]:
        """Apply a phase of the plan made before."""
        p = {**params(self.fake, **overrides), "state": "apply", "phase": phase}
        return {r["name"]: r for r in mod.run_module(p, run=self.fake.run)["results"]}

    def surviving(self) -> set[str]:
        return {name for name in DATA if (self.fake.root / name.lstrip("/")).exists()}

    def test_no_package_script_deletes_kept_data(self) -> None:
        readonly = answer_the_guard(self.fake)
        FakeDpkg(self.fake, self.installed, SCRIPTS, readonly)
        self.fake.answer("systemctl", "is-enabled", "tailscaled.service", out="masked\n")
        self.fake.answer("systemctl", "unmask", rc=0)
        plan = plan_of(self.fake)
        guard = named(plan, "guard")["the kept data"]
        self.assertEqual(
            guard["paths"],
            [
                "/srv/pinka",
                "/var/lib/pinka-kept",
                "/var/log/pinka-bootstrap",
                "/var/log/pinka-uninstall",
                "/var/lib/docker",
                "/var/lib/containerd",
                "/var/lib/incus",
                "/var/lib/tailscale",
            ],
        )
        results = self.apply("packages")
        self.assertEqual(self.surviving(), set(DATA))
        self.assertEqual(results["the kept data"]["result"], "kept")
        self.assertIn("/var/lib/docker", results["the kept data"]["reason"])
        for name in ("docker-ce", "containerd.io", "jq", "tailscale", "incus-base"):
            self.assertEqual(results[name]["result"], "removed", name)
        # Removed, not purged: their purge deletes the data and the configuration.
        self.assertIn("removed, not purged", results["tailscale"]["reason"])
        # Every package goes without purging: the listed ones' purge deletes the
        # kept data, the others' purge is not checked against the deletion rule.
        self.assertEqual(
            self.fake.ran("dpkg", "--remove"),
            [
                [
                    "dpkg",
                    "--remove",
                    "containerd.io",
                    "docker-ce",
                    "incus",
                    "incus-base",
                    "jq",
                    "tailscale",
                ]
            ],
        )
        self.assertEqual(self.fake.ran("dpkg", "--purge"), [])
        self.assertIn(mod.NOT_LISTED, results["jq"]["reason"])
        # Tailscale's removal masks tailscaled; uninstall unmasks it.
        self.assertIn(["systemctl", "unmask", "tailscaled.service"], self.fake.calls)
        # The services stop first, the guard is up while packages go, then released.
        calls = self.fake.calls
        stop = calls.index(["systemctl", "stop", *mod.NAMES["component_units"]["docker"]])
        first_mount = next(n for n, c in enumerate(calls) if c[:1] == ["mount"])
        first_removal = next(n for n, c in enumerate(calls) if c[:2] == ["dpkg", "--remove"])
        last_umount = max(n for n, c in enumerate(calls) if c[:1] == ["umount"])
        self.assertLess(stop, first_mount)
        self.assertLess(first_mount, first_removal)
        self.assertLess(first_removal, last_umount)
        self.assertEqual(readonly, set())
        self.assertFalse((self.fake.root / "run/pinka-uninstall-guards").exists())

    def test_without_the_guard_no_package_goes(self) -> None:
        FakeDpkg(self.fake, self.installed, SCRIPTS, set())
        self.fake.answer("systemctl", "stop", rc=0)
        self.fake.answer("mount", rc=32, err="mount: permission denied")
        results = self.apply("packages")
        self.assertEqual(self.surviving(), set(DATA))
        self.assertEqual(self.fake.ran("dpkg", "--purge") + self.fake.ran("dpkg", "--remove"), [])
        self.assertEqual(results["the kept data"]["result"], "failed")
        self.assertIn("permission denied", results["the kept data"]["reason"])
        self.assertEqual(results["docker-ce"]["result"], "failed")
        self.assertIn("could not be guarded", results["docker-ce"]["reason"])
        self.assertEqual(results["dependencies of pinka's packages"]["result"], "failed")

    def test_purge_data_purges_without_a_guard(self) -> None:
        # The control: unguarded, the fake scripts do delete.
        FakeDpkg(self.fake, self.installed, SCRIPTS, set())
        self.fake.answer("systemctl", rc=0)
        plan = plan_of(self.fake, purge_data=True)
        self.assertNotIn("the kept data", named(plan, "guard"))
        results = self.apply("packages", purge_data=True)
        self.assertEqual(self.fake.ran("mount"), [])
        # Only the packages whose purge is listed, and checked, are purged.
        purged = {n for c in self.fake.ran("dpkg", "--purge") for n in c[2:]}
        self.assertEqual(purged, {"incus-base", "tailscale"})
        removed = {n for c in self.fake.ran("dpkg", "--remove") for n in c[2:]}
        self.assertEqual(
            removed, {"containerd.io", "docker-ce", "incus", "incus-base", "jq", "tailscale"}
        )
        self.assertIn(f"removed, not purged: {mod.NOT_LISTED}", results["docker-ce"]["reason"])
        self.assertEqual(results["tailscale"]["result"], "removed")
        self.assertEqual(self.surviving(), set())

    @mock.patch.object(mod.Host, "has", lambda host, name: name in host._run.__self__.commands)
    def test_purge_data_deletes_nothing_of_an_incus_it_could_not_read(self) -> None:
        everything = "all-projects=true&recursion=1"
        failing = (
            ("/1.0", "incus"),
            ("/1.0/projects?recursion=1", "incus"),
            (f"/1.0/instances?{everything}", "incus"),
            ("/1.0", "gone"),  # the command is gone, one of its packages is not
        )
        for url, command in failing:
            self.tearDown()
            self.setUp()
            FakeDpkg(self.fake, set(self.installed), SCRIPTS, set())
            self.fake.answer("systemctl", rc=0)
            self.fake.answer("incus", "query", url, rc=1)
            if command == "gone":
                self.fake.commands.discard("incus")
            packages = {
                **params(self.fake)["component_packages"],
                "incus": ["incus", "incus-base"],
            }
            for phase in ("incus", "packages", "paths"):
                self.apply(phase, purge_data=True, component_packages=packages)
                self.assertIn(
                    "/var/lib/incus/database/global/db.bin", self.surviving(), (url, phase)
                )
            self.assertEqual([c for c in self.fake.ran("incus") if c[1] != "query"], [], url)
            removed = {n for c in self.fake.ran("dpkg") for n in c[2:]}
            self.assertFalse({"incus", "incus-base"} & removed, url)
            self.assertIn("docker-ce", removed, url)

    @mock.patch.object(mod.Host, "has", lambda host, name: name in host._run.__self__.commands)
    def test_no_dependency_is_a_package_of_a_component_that_stays(self) -> None:
        for stays in (True, False):
            self.tearDown()
            self.setUp()
            FakeDpkg(self.fake, self.installed, SCRIPTS, set())
            self.fake.answer("systemctl", rc=0)
            # Marked automatic, and nothing needs it any more.
            path = self.fake.root / "var/lib/pinka/install-record.json"
            rec = json.loads(path.read_text())
            rec["added"]["packages"].remove("incus-base")
            path.write_text(json.dumps(rec))
            self.fake.answer(
                "apt-get", "--simulate", "autoremove", out="Remv incus-base [1]\nRemv libfoo [1]\n"
            )
            self.installed |= {"libfoo"}
            if stays:
                self.fake.answer("incus", "query", "/1.0", rc=1)
            packages = {
                **params(self.fake)["component_packages"],
                "incus": ["incus", "incus-base"],
            }
            # As in the play, only the plan knows the components' packages.
            p = params(self.fake, purge_data=True)
            mod.run_module({**p, "component_packages": packages}, run=self.fake.run)
            p = {**p, "state": "apply", "phase": "packages", "component_packages": {}}
            mod.run_module(p, run=self.fake.run)
            self.assertEqual("incus-base" in self.installed, stays)
            self.assertNotIn("libfoo", self.installed)
            data = "/var/lib/incus/database/global/db.bin"
            self.assertEqual(data in self.surviving(), stays)

    def record_the_incus_build(self) -> None:
        """All three packages of the Incus build, each requiring the next, are pinka's."""
        rec_path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(rec_path.read_text())
        rec["added"]["packages"].append("incus-client")
        rec_path.write_text(json.dumps(rec))
        self.installed |= {"incus", "incus-base", "incus-client"}

    def test_packages_that_require_each_other_go_whichever_is_purged(self) -> None:
        # Only incus-base's purge is checked: it is purged, incus and
        # incus-client are only removed, and dpkg takes none of them alone.
        self.record_the_incus_build()
        self.fake.answer("systemctl", rc=0)
        build = {"incus", "incus-base", "incus-client"}
        dpkg = FakeDpkg(self.fake, set(self.installed), SCRIPTS, set())
        results = self.apply("packages", purge_data=True)
        self.assertEqual({results[n]["result"] for n in build}, {"removed"})
        self.assertEqual(dpkg.installed & build, set())
        self.assertNotIn("incus-base", dpkg.configured)

    def test_a_package_left_with_its_configuration_only_is_removed(self) -> None:
        self.record_the_incus_build()
        conffiles = {"docker-ce": ["/etc/default/docker 0123456789abcdef0123456789abcdef"]}
        dpkg = FakeDpkg(self.fake, self.installed, SCRIPTS, answer_the_guard(self.fake), conffiles)
        results = self.apply("packages")
        self.assertLessEqual({"docker-ce", "incus-base"}, dpkg.configured)
        for name in ("docker-ce", "incus-base"):
            self.assertEqual(results[name]["result"], "removed", results[name]["reason"])
            self.assertIn("removed, not purged", results[name]["reason"])

    def test_a_package_left_with_its_configuration_only_is_not_planned_again(self) -> None:
        self.record_the_incus_build()
        self.fake.answer("systemctl", rc=0)
        dpkg = FakeDpkg(self.fake, self.installed, SCRIPTS, set())
        dpkg.installed -= {"docker-ce", "incus-base"}
        dpkg.configured = {"docker-ce", "incus-base"}
        self.assertFalse({"docker-ce", "incus-base"} & set(named(plan_of(self.fake), "package")))
        # With --purge-data the purge that is left is planned, the other is not.
        planned = set(named(plan_of(self.fake, purge_data=True), "package"))
        self.assertIn("incus-base", planned)
        self.assertNotIn("docker-ce", planned)

    def test_a_package_listing_that_fails_never_counts_as_none(self) -> None:
        self.record_the_incus_build()
        self.fake.answer("systemctl", rc=0)
        answer_the_guard(self.fake)
        why = "dpkg-query: error: the database is locked"
        broken = {"rc": 2, "err": "dpkg-query: error: the database is locked\n"}
        before = list(self.fake.answers)
        self.fake.answer("dpkg-query", **broken)  # type: ignore[arg-type]
        plan = plan_of(self.fake)
        self.assertIn(f"does not list the installed packages ({why})", plan["refusal"])
        self.assertIn("Nothing is changed", plan["refusal"])
        # Before the removal, and after it: no package counts as gone.
        self.fake.answers = list(before)
        mod.run_module(params(self.fake), run=self.fake.run)
        self.fake.answer("dpkg-query", **broken)  # type: ignore[arg-type]
        results = self.applied("packages")
        self.assertEqual(
            (results["jq"]["result"], results["jq"]["reason"]),
            ("failed", f"not removed: {why}"),
        )
        self.assertEqual(self.fake.ran("dpkg"), [])
        self.fake.answers = list(before)
        listing = [(0, "jq\t1\tinstalled\n", ""), (2, "", why)]
        self.fake.answer_with("dpkg-query", call=lambda _argv: listing.pop(0))
        self.fake.answer("dpkg", rc=0)
        self.fake.answer("dpkg-query", "-W", "-f", "${Conffiles}\n", rc=0)
        results = self.applied("packages")
        self.assertEqual(results["jq"]["result"], "failed")
        self.assertIn("nobody can tell whether it is gone", results["jq"]["reason"])

    def test_a_package_of_two_architectures_is_installed_when_one_is(self) -> None:
        self.fake.answer(
            "dpkg-query", out="a\t1\tinstalled\na\t1\tconfig-files\nb\t1\tconfig-files\n"
        )
        ctx = mod.Context(make_host(self.fake), params(self.fake))
        self.assertEqual(mod.listed_packages(ctx), {"a": True, "b": False})

    def test_a_dependency_that_stays_is_reported_and_tried_again(self) -> None:
        self.fake.answer("systemctl", rc=0)
        answer_the_guard(self.fake)
        self.installed.add("libfoo")
        dpkg = FakeDpkg(self.fake, self.installed, SCRIPTS, set())
        self.fake.answer("apt-get", "--simulate", "autoremove", out="Remv libfoo [1]\n")
        cause = "dpkg: error processing package libfoo (--remove):\n its script failed\n"
        self.fake.answer("dpkg", "--remove", "libfoo", rc=1, err=cause)
        dependencies = "dependencies of pinka's packages"
        result = self.apply("packages")[dependencies]
        self.assertEqual(result["result"], "failed")
        self.assertIn("libfoo: still installed: ", result["reason"])
        self.assertIn("(--remove): its script failed", result["reason"])
        # Every package of pinka's is gone or has only its configuration left now.
        self.assertTrue(dpkg.configured)
        self.assertEqual(set(named(plan_of(self.fake), "package")) & self.installed, set())
        again = plan_of(self.fake)
        self.assertIn(dependencies, named(again, "dependencies"))
        # No package goes without the guard, a dependency neither.
        self.assertIn("the kept data", named(again, "guard"))
        self.assertNotIn("guard", {i["kind"] for i in plan_of(self.fake, purge_data=True)["items"]})
        # rpm and pacman list nothing of a removed package.
        dpkg.configured.clear()
        again = plan_of(self.fake)
        self.assertNotIn("remove", {i["action"] for i in named(again, "package").values()})
        self.assertIn(dependencies, named(again, "dependencies"))
        self.assertIn("the kept data", named(again, "guard"))

    def test_what_no_package_needs_is_never_taken_for_none(self) -> None:
        ctx = mod.Context(make_host(self.fake), params(self.fake))
        query = ("apt-get", "--simulate", "autoremove")
        self.fake.answer(*query, rc=100, err="E: Unmet dependencies.\n")
        self.assertEqual(
            mod.remove_dependencies(ctx),
            (
                "failed",
                "what no package needs any more is not known: apt-get: E: Unmet dependencies.",
            ),
        )
        self.fake.answer(*query, rc=127)
        self.assertEqual(mod.remove_dependencies(ctx)[0], "failed")
        self.fake.answer(*query, rc=1)
        self.assertEqual(mod.remove_dependencies(ctx)[0], "failed")
        # pacman's answers: none, none with a warning, and an error of its own.
        ctx.family["unneeded_none"] = 1
        for err, result in (
            ("", "already_gone"),
            ("warning: unknown directive\n", "already_gone"),
            ("error: could not open the database\n", "failed"),
        ):
            self.fake.answer(*query, rc=1, err=err)
            self.assertEqual(mod.remove_dependencies(ctx)[0], result, err)

    def test_a_dependency_that_fails_hides_no_other(self) -> None:
        self.fake.answer(
            "apt-get", "--simulate", "autoremove", out="Remv libfoo [1]\nRemv libbar [1]\n"
        )

        def removed(_: Any, names: Sequence[str]) -> dict[str, tuple[str, str]]:
            return {
                "libbar": ("removed", f"{mod.NOT_PURGED}why"),
                "libfoo": ("failed", "still installed: cause"),
            }

        ctx = mod.Context(make_host(self.fake), params(self.fake))
        with mock.patch.object(mod, "remove_packages", removed):
            result, reason = mod.remove_dependencies(ctx)
        self.assertEqual(result, "failed")
        self.assertIn("libfoo: still installed: cause; 1 removed: libbar; ", reason)
        entry = {"kind": "dependencies", "result": result, "reason": reason, "name": "x"}
        self.assertEqual(mod.not_purged([entry]), ["libbar"])

    def test_a_purge_that_fails_is_reported(self) -> None:
        self.record_the_incus_build()
        self.fake.answer("systemctl", rc=0)
        FakeDpkg(self.fake, self.installed, SCRIPTS, set())
        self.fake.answer(
            "dpkg",
            "--purge",
            rc=1,
            err="dpkg: error processing package incus-base (--purge):\n its script failed\n",
        )
        results = self.apply("packages", purge_data=True)
        self.assertEqual(results["incus-base"]["result"], "failed")
        self.assertEqual(
            results["incus-base"]["reason"].split("; ")[-1],
            "removed, but its purge failed: dpkg: error processing package incus-base (--purge): "
            "its script failed",
        )
        self.assertEqual(results["incus"]["result"], "removed")

    def test_dockers_data_root_is_where_docker_says(self) -> None:
        self.fake.answer(
            "docker", "info", "--format", "{{.DockerRootDir}}", out="/srv/docker-data\n"
        )
        self.fake.file("srv/docker-data/volumes/v/_data/x", "x")
        plan = plan_of(self.fake)
        guard = named(plan, "guard")["the kept data"]
        self.assertIn("/srv/docker-data", guard["paths"])
        self.assertNotIn("/var/lib/docker", guard["paths"])
        self.assertEqual(named(plan, "data")["/srv/docker-data"]["action"], "keep")

    def backup_files(self) -> None:
        self.fake.file(
            "etc/pinka/secrets/backup/repository", "sftp:backup@backup.example.com:/r\n", 0o600
        )
        self.fake.file("etc/pinka/secrets/backup/password", "example-password\n", 0o600)
        self.fake.file("etc/pinka/secrets/backup/ssh_key", "key\n", 0o600)
        self.fake.file("etc/pinka/secrets/vault-pass", "example-vault-password\n", 0o600)
        self.fake.file("etc/pinka/backup/known_hosts", "backup.example.com ssh-ed25519 AAAA\n")
        self.fake.file("var/lib/pinka/backup/last.json", "{}")
        self.fake.file("opt/pinka/restic/0.18.0/restic", "#!/bin/sh\n", 0o755)
        (self.fake.root / "usr/local/bin/restic").unlink()
        self.fake.link(
            "usr/local/bin/restic", str(self.fake.root / "opt/pinka/restic/0.18.0/restic")
        )
        self.fake.file("etc/pinka/qa/trusted-keys/qa1.pem", "pem\n")
        self.fake.file("etc/pinka/qa/attestations/a1.json", "{}")
        self.fake.file("var/lib/pinka/gpu/runs/r1.json", "{}")

    def test_the_backups_stay_usable_after_the_paths_go(self) -> None:
        self.backup_files()
        plan = plan_of(self.fake)
        kept = "/var/lib/pinka-kept"
        self.assertEqual(plan["backup_access"], f"{kept}/backup/secrets")
        self.assertEqual(
            set(named(plan, "keep_copy")),
            {
                "/etc/pinka/secrets/backup",
                "/etc/pinka/backup",
                "/var/lib/pinka/backup",
                "/usr/local/bin/restic",
                "/etc/pinka/secrets/vault-pass",
                "/etc/pinka/qa",
                "/var/lib/pinka/gpu",
            },
        )
        text = mod.plan_text(plan)
        self.assertIn(
            f"The kept backups open with the key and settings in {kept}/backup/secrets", text
        )
        # The first thing to do afterwards: take the kept secrets off the host.
        first = plan["follow_ups"][0]
        self.assertTrue(
            first.startswith(
                f"{kept} holds the restic repository's password and location and the SFTP key "
                "of the backup server and the vault password, which opens the vault with the "
                "repository's password: they grant access to the backups."
            ),
            first,
        )
        self.assertIn("tar -C /var/lib -cf - pinka-kept | ssh <you>@<safe-host>", first)
        record = mod.NAMES["removed_accounts"]
        self.assertIn(
            f"find {kept} -type f ! -path {record} -exec shred -u {{}} + && "
            f"find {kept} -mindepth 1 ! -type d ! -type f -delete && "
            f"find {kept} -mindepth 1 -depth -type d -empty -delete",
            first,
        )
        self.assertIn(f"Leave {record} on the host: it holds no secret", first)
        self.assertNotIn(f"rm -rf {kept}", first)
        self.assertIn("\nAfterwards:\n  - " + first, text)
        results = self.apply("keep")
        self.assertEqual({r["result"] for r in results.values()}, {"kept"})
        root = self.fake.root / kept.lstrip("/")
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        self.assertEqual((root / "backup/secrets/password").read_text(), "example-password\n")
        self.assertEqual((root / "backup/secrets/password").stat().st_mode & 0o777, 0o600)
        self.assertEqual((root / "backup/restic").read_text(), "#!/bin/sh\n")
        self.assertFalse((root / "backup/restic").is_symlink())
        self.assertTrue((root / "vault-pass").exists())
        self.assertTrue((root / "qa/attestations/a1.json").exists())
        readme = (root / "README.txt").read_text()
        self.assertIn(f"RESTIC_PASSWORD_FILE={kept}/backup/secrets/password", readme)
        self.assertIn("This directory grants access to the backups", readme)
        self.assertIn(
            f"find {kept} -type f ! -path {record} -exec shred -u {{}} + && "
            f"find {kept} -mindepth 1 ! -type d ! -type f -delete && "
            f"find {kept} -mindepth 1 -depth -type d -empty -delete",
            readme,
        )
        self.assertIn(f"Leave {record} on the host: it holds no secret", " ".join(readme.split()))
        self.assertIn(f"UserKnownHostsFile={kept}/backup/config/known_hosts", readme)
        self.assertEqual((root / "README.txt").stat().st_mode & 0o777, 0o600)
        # Then the paths go; the kept directory and the research space stay.
        paths = self.apply("paths")
        self.assertEqual(paths["/etc/pinka"]["result"], "removed")
        self.assertEqual(paths[kept]["result"], "kept")
        self.assertTrue((root / "backup/secrets/repository").exists())
        report = mod.build_report({"results": list(paths.values())}, plan)
        self.assertEqual(report["backup_access"], f"{kept}/backup/secrets")
        # The report has only the paths' results: the rest did not run, so it
        # did not finish; then the plan's follow-ups, the kept secrets first.
        self.assertTrue(report["follow_ups"][0].startswith("Uninstall did not finish: "))
        self.assertEqual(report["follow_ups"][1:], plan["follow_ups"])
        self.assertEqual(plan["follow_ups"][0], first)
        # A later run still says so while the copy is on the host.
        self.assertEqual(plan_of(self.fake)["follow_ups"][0], first)

    def test_a_missing_kept_copy_keeps_its_path(self) -> None:
        self.backup_files()
        results = self.apply("paths")  # the keep phase never ran
        state = results["/var/lib/pinka"]
        self.assertEqual(state["result"], "failed")
        self.assertIn("/var/lib/pinka/backup", state["reason"])
        # It failed, so uninstall's other records stay too, for the next run.
        for name in ("/etc/pinka", "/var/lib/pinka/install-record.json"):
            self.assertEqual(results[name]["result"], "kept")
            self.assertEqual(results[name]["reason"], mod.unfinished(1))
        self.assertTrue((self.fake.root / "etc/pinka/secrets/backup/password").exists())
        self.assertTrue((self.fake.root / "var/lib/pinka/install-record.json").exists())
        # Without the record's company: /etc/pinka's own copies are checked too.
        ctx = mod.Context(make_host(self.fake), params(self.fake))
        config = named(mod.build_plan(ctx), "config")["/etc/pinka"]
        self.assertEqual(
            mod.apply_path(ctx, config),
            (
                "failed",
                "not removed: the kept copy of /etc/pinka/secrets/backup, /etc/pinka/backup, "
                "/etc/pinka/secrets/vault-pass, /etc/pinka/qa is missing",
            ),
        )

    def test_purge_data_keeps_the_backups_access_only(self) -> None:
        self.backup_files()
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(
            set(named(plan, "keep_copy")),
            {
                "/etc/pinka/secrets/backup",
                "/etc/pinka/backup",
                "/var/lib/pinka/backup",
                "/usr/local/bin/restic",
                "/etc/pinka/secrets/vault-pass",
            },
        )
        self.assertEqual(named(plan, "kept")["/var/lib/pinka-kept"]["action"], "keep")
        self.assertIn("grant access to the backups", plan["follow_ups"][0])

    def researcher_instance(self) -> None:
        self.fake.answer(
            "incus",
            "query",
            "/1.0/instances?all-projects=true&recursion=1",
            out=json.dumps(
                [
                    {"name": "t1", "project": "main"},
                    {"name": "thesis", "project": "user-1001"},
                ]
            ),
        )

    def test_incus_stays_with_the_researchers_work(self) -> None:
        self.researcher_instance()
        FakeDpkg(self.fake, self.installed, {}, set())
        self.fake.file("etc/apt/sources.list.d/pinka-zabbly-incus-lts.sources", "Types: deb\n")
        packages = {
            **params(self.fake)["component_packages"],
            "incus": ["incus", "incus-base", "incus-client"],
        }
        rules = [f"-A DOCKER-USER -i {n} -j ACCEPT" for n in ("r-+", "pinka-build0", "incusbr-+")]
        self.fake.answer("iptables", "-S", "DOCKER-USER", out="\n".join(rules))
        plan = plan_of(
            self.fake,
            component_packages=packages,
            component_repos={"incus": ["zabbly-incus-lts"], "docker": ["docker-deb"]},
        )
        self.assertIn("user-1001", plan["keep_for_data"]["incus"])
        incus = {i["name"]: i for i in plan["items"] if i["phase"] == "incus"}
        self.assertEqual(incus["user-1001"]["action"], "keep")
        self.assertIn("1 instance(s)", incus["user-1001"]["reason"])
        self.assertEqual(incus["incusbr-1001"]["action"], "keep")
        self.assertEqual(incus["pool0"]["action"], "keep")
        # The next install knows the kept pool as pinka's from this note.
        (note,) = named(plan, "kept_accounts").values()
        self.assertEqual(note["entries"]["incus_objects"], ["pool:pool0"])
        self.assertEqual(incus["Incus"]["action"], "keep")
        self.assertEqual(incus["main"]["action"], "remove")
        pkgs = named(plan, "package")
        self.assertEqual(pkgs["incus"]["action"], "keep")
        self.assertEqual(pkgs["incus-base"]["action"], "keep")
        self.assertEqual(pkgs["docker-ce"]["action"], "remove")
        repos = named(plan, "repo_file")
        self.assertEqual(
            repos["/etc/apt/sources.list.d/pinka-zabbly-incus-lts.sources"]["action"], "keep"
        )
        self.assertEqual(
            repos["/etc/apt/sources.list.d/pinka-docker-deb.sources"]["action"], "remove"
        )
        guard = named(plan, "guard")["the kept data"]
        self.assertNotIn("/var/lib/incus", guard["paths"])
        self.assertNotIn("/var/lib/incus", named(plan, "data"))
        self.assertEqual(len(named(plan, "docker_user_rule")), 2)
        # --purge-data: the work goes, and Incus with it.
        plan = plan_of(self.fake, purge_data=True, component_packages=packages)
        self.assertEqual(plan["keep_for_data"], {})
        self.assertEqual(named(plan, "kept_accounts"), {})
        incus = {i["name"]: i for i in plan["items"] if i["phase"] == "incus"}
        self.assertEqual(incus["user-1001/thesis"]["action"], "remove")
        self.assertEqual(named(plan, "package")["incus"]["action"], "remove")
        # Kept for a project that is not pinka's, without personal ones: no rule of theirs stays.
        listed = [{"name": "main", "description": "mine"}]
        query = ("incus", "query")
        self.fake.answer(*query, "/1.0/projects?recursion=1", out=json.dumps(listed))
        plan = plan_of(self.fake, purge_data=True, component_packages=packages)
        self.assertIn("project main", plan["keep_for_data"]["incus"])
        self.assertEqual(len(named(plan, "docker_user_rule")), 3)

    def test_the_rules_of_a_personal_network_stay_and_go_with_it(self) -> None:
        # The Incus an uninstall kept for a researcher, adopted again: the record
        # names neither their project nor their network.
        rules = [f"-A DOCKER-USER -i {n} -j ACCEPT" for n in ("r-+", "pinka-build0", "incusbr-+")]
        self.fake.answer("iptables", "-S", "DOCKER-USER", out="\n".join(rules))

        def personal(**options: Any) -> tuple[bool, set[str]]:
            plan = plan_of(self.fake, **options)
            incus = {i["action"] for i in plan["items"] if i["name"] == "incusbr-1001"}
            return any("incusbr" in r for r in named(plan, "docker_user_rule")), incus

        path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(path.read_text())
        rec["added"]["components"] = {}
        for objects, goes in (([], False), (["network:incusbr-1001"], True)):
            rec["added"]["incus_objects"] = objects
            path.write_text(json.dumps(rec))
            self.assertEqual(personal(), (goes, {"remove"} if goes else set()))
        # Without a record, and without the researcher's project: when Incus goes,
        # the network goes with it, and so do its rules.
        path.unlink()
        self.assertEqual(personal(), (False, {"keep"}))
        query = ("incus", "query")
        self.fake.answer(*query, "/1.0/projects?recursion=1", out='[{"name": "default"}]')
        self.fake.answer(*query, "/1.0/instances?all-projects=true&recursion=1", out="[]")
        self.assertEqual(personal(remove_components=["incus"]), (True, set()))

    def test_an_unknown_personal_project_keeps_incus_without_a_record(self) -> None:
        self.researcher_instance()
        (self.fake.root / "var/lib/pinka/install-record.json").unlink()
        rules = [f"-A DOCKER-USER -i {n} -j ACCEPT" for n in ("r-+", "pinka-build0", "incusbr-+")]
        self.fake.answer("iptables", "-S", "DOCKER-USER", out="\n".join(rules))
        # Incus of unknown origin stays, and its personal networks keep their rules.
        plan = plan_of(self.fake)
        self.assertNotIn("incus", plan["keep_for_data"])
        self.assertEqual(
            {i["name"]: i["action"] for i in plan["items"] if i["phase"] == "incus"}[
                "incusbr-1001"
            ],
            "keep",
        )
        self.assertFalse([r for r in named(plan, "docker_user_rule") if "incusbr" in r])
        self.assertEqual(len(named(plan, "docker_user_rule")), 2)
        for purge in (False, True):
            plan = plan_of(self.fake, remove_components=["incus"], purge_data=purge)
            self.assertIn("project user-1001", plan["keep_for_data"]["incus"])
            incus = {i["name"]: i["action"] for i in plan["items"] if i["phase"] == "incus"}
            self.assertEqual((incus["user-1001"], incus["Incus"]), ("keep", "keep"))
            self.assertNotIn("/var/lib/incus", named(plan, "data"))
            for group in named(plan, "group").values():
                self.assertNotIn("--remove-component incus", group["reason"])

    def test_the_ssh_server_is_never_removed(self) -> None:
        rec_path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(rec_path.read_text())
        rec["added"]["packages"].append("openssh-server")
        rec_path.write_text(json.dumps(rec))
        plan = plan_of(self.fake)
        ssh = named(plan, "package")["openssh-server"]
        self.assertEqual(ssh["action"], "keep")
        self.assertIn("host keys", ssh["reason"])


def acl(*users: int) -> bytes:
    """A POSIX ACL xattr value (version 2): each user r-x, owner, group and mask rwx, other r-x."""
    undefined = 0xFFFFFFFF
    entries = [(0x01, 7, undefined)]  # owner
    entries += [(0x02, 5, uid) for uid in users]  # named users
    # The owning group, the mask, the others.
    entries += [(0x04, 7, undefined), (0x10, 7, undefined), (0x20, 5, undefined)]
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", t, p, i) for t, p, i in entries)


def acl_names(path: Path) -> list[str]:
    return sorted(a for a in os.listxattr(path, follow_symlinks=False) if "posix_acl" in a)


NOTE = "var/lib/pinka/kept-accounts.json"
NOTE_PATH = "/" + NOTE
KEPT_ACCOUNTS = ("pinka-build", "refplat-api", "researcher1")


def locked_host(fake: FakeHost) -> None:
    """What uninstall leaves: the accounts locked, the lab root 0700."""
    top = fake.root / "srv/pinka"
    if top.is_dir():
        top.chmod(0o700)
    fake.file(
        "etc/passwd",
        "root:x:0:0:root:/root:/bin/bash\n"
        "owner1:x:1000:1000::/home/owner1:/bin/bash\n"
        "researcher1:x:1001:1001::/home/researcher1:/usr/sbin/nologin\n"
        "pinka-build:x:990:990::/var/lib/pinka/pinka-build:/usr/sbin/nologin\n"
        "refplat-api:x:60578:985:service api:/var/lib/pinka/refplat-api:/usr/sbin/nologin\n",
    )
    fake.file(
        "etc/shadow",
        "root:*:20000:0:99999:7:::\n"
        "owner1:$6$example$hash:20000:0:99999:7:::\n"
        "researcher1:!$6$example$hash1:20000:0:99999:7::1:\n"
        "pinka-build:!:20000:::::1:\n"
        "refplat-api:!:20000:::::1:\n",
        0o600,
    )


class AccountLockTest(unittest.TestCase):
    """Without --purge-data the accounts stay, locked, noted before the lock; the groups stay."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)
        self.fake.answer("gpasswd", rc=0)
        self.fake.answer("pgrep", rc=1)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def apply(self, phase: str = "accounts", **overrides: Any) -> dict[str, dict[str, Any]]:
        """The results by name, the groups apart (an account and its group share a name)."""
        p = params(self.fake, **overrides)
        mod.run_module(p, run=self.fake.run)
        result = mod.run_module({**p, "state": "apply", "phase": phase}, run=self.fake.run)
        self.groups = {r["name"]: r for r in result["results"] if r["kind"] == "group"}
        return {r["name"]: r for r in result["results"] if r["kind"] != "group"}

    def test_the_accounts_are_noted_then_locked_and_the_groups_stay(self) -> None:
        note = self.fake.root / NOTE
        noted_at_lock: list[str] = []

        def usermod(argv: Sequence[str]) -> tuple[int, str, str]:
            names = [a["name"] for a in json.loads(note.read_text())["accounts"]]
            noted_at_lock.append(argv[-1] if argv[-1] in names else "")
            return 0, "", ""

        self.fake.answer_with("usermod", call=usermod)
        self.fake.answer("pgrep", "-u", "researcher1", rc=0, out="4242\n")
        results = self.apply()
        self.assertEqual(results[mod.NAMES["kept_accounts"]]["result"], "kept")
        self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        data = json.loads(note.read_text())
        self.assertEqual(data["schema_version"], mod.SCHEMA_VERSION)
        self.assertTrue(data["written_at"].endswith("Z"))
        self.assertEqual(data["lab_root"], "/srv/pinka")
        self.assertEqual(data["lock"], {"shell": "/usr/sbin/nologin", "expire": "1"})
        self.assertEqual(
            data["accounts"][2],
            {
                "name": "researcher1",
                "uid": "1001",
                "gid": "1001",
                "shell": "/bin/bash",
                "expire": "",
                "password_locked": True,
            },
        )
        # Every lock ran after the note named its account.
        self.assertEqual(sorted(noted_at_lock), list(KEPT_ACCOUNTS))
        for name in KEPT_ACCOUNTS:
            self.assertIn(
                ["usermod", "-L", "-e", "1", "-s", "/usr/sbin/nologin", name], self.fake.calls
            )
            self.assertEqual(results[name]["result"], "locked")
        self.assertIn(mod.STILL_RUNNING, results["researcher1"]["reason"])
        self.assertIn("pkill -KILL -u researcher1", results["researcher1"]["reason"])
        self.assertNotIn(mod.STILL_RUNNING, results["pinka-build"]["reason"])
        # No account or group goes; what pinka added to the owner's account does.
        self.assertEqual(self.fake.ran("userdel") + self.fake.ran("groupdel"), [])
        self.assertIn("refplat-db", self.groups)
        self.assertEqual({r["result"] for r in self.groups.values()}, {"kept"})
        self.assertIn(["gpasswd", "-d", "owner1", "pinka"], self.fake.calls)
        keys = (self.fake.root / "home/owner1/.ssh/authorized_keys").read_text()
        self.assertEqual(keys, "ssh-ed25519 AAAAC3Nz owner-key\n")
        self.assertTrue((self.fake.root / "home/researcher1/.profile").exists())
        # The report names the account whose session still runs.
        plan = json.loads((self.fake.root / "run/pinka-uninstall/plan.json").read_text())
        report = mod.build_report({"results": [*results.values(), *self.groups.values()]}, plan)
        self.assertIn(
            "Locked, but still running processes of a session opened before the lock: "
            "researcher1. End them (pkill -KILL -u <account>).",
            report["follow_ups"],
        )

    def test_a_second_run_finds_the_locks_and_keeps_the_first_note(self) -> None:
        first = {
            "name": "researcher1",
            "uid": "1001",
            "gid": "1001",
            "shell": "/bin/bash",
            "expire": "",
            "password_locked": True,
        }
        self.fake.file(NOTE, json.dumps({"accounts": [first]}), 0o600)
        locked_host(self.fake)
        plan = plan_of(self.fake)
        accounts = named(plan, "account")
        self.assertEqual({a["action"] for a in accounts.values()}, {"keep"})
        self.assertIn("(locked already)", accounts["pinka-build"]["reason"])
        noted = {
            a["name"]: a
            for a in named(plan, "kept_accounts")[mod.NAMES["kept_accounts"]]["entries"]["accounts"]
        }
        self.assertEqual(noted["researcher1"], first)
        self.assertEqual(noted["pinka-build"]["shell"], "/usr/sbin/nologin")
        self.assertEqual(noted["pinka-build"]["expire"], "1")
        self.assertFalse(noted["pinka-build"]["password_locked"])
        self.assertIn(" to restore, 0 to lock, ", mod.plan_text(plan).splitlines()[-1])
        # An earlier note of another account with that name is not this account's.
        self.fake.file(NOTE, json.dumps({"accounts": [{**first, "uid": "2001"}]}), 0o600)
        noted = named(plan_of(self.fake), "kept_accounts")[mod.NAMES["kept_accounts"]]
        self.assertEqual(
            next(a for a in noted["entries"]["accounts"] if a["name"] == "researcher1")["shell"],
            "/usr/sbin/nologin",
        )
        # Nor of the account once it is no longer locked: the owner gave it
        # another shell and locked its password by hand. It is noted as it is now.
        self.fake.file(NOTE, json.dumps({"accounts": [first]}), 0o600)
        passwd = (self.fake.root / "etc/passwd").read_text()
        self.fake.file(
            "etc/passwd",
            passwd.replace("/home/researcher1:/usr/sbin/nologin", "/home/researcher1:/bin/zsh"),
        )
        shadow = (self.fake.root / "etc/shadow").read_text()
        self.fake.file(
            "etc/shadow",
            shadow.replace(
                "researcher1:!$6$example$hash1:20000:0:99999:7::1:",
                "researcher1:!$6$example$hash1:20000:0:99999:7:::",
            ),
            0o600,
        )
        plan = plan_of(self.fake)
        self.assertEqual(named(plan, "account")["researcher1"]["action"], "lock")
        noted = named(plan, "kept_accounts")[mod.NAMES["kept_accounts"]]
        self.assertEqual(
            next(a for a in noted["entries"]["accounts"] if a["name"] == "researcher1"),
            {
                "name": "researcher1",
                "uid": "1001",
                "gid": "1001",
                "shell": "/bin/zsh",
                "expire": "",
                "password_locked": False,
            },
        )

    def test_the_notes_the_last_install_kept_in_the_record_survive(self) -> None:
        # The install took researcher1 over and no role unlocked it (left out
        # of the researchers): its note is in the record, the file is gone.
        first = {
            "name": "researcher1",
            "uid": "1001",
            "gid": "1001",
            "shell": "/bin/bash",
            "expire": "",
            "password_locked": True,
        }
        rec_path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(rec_path.read_text())
        rec["kept_accounts"] = {
            "lock": {"shell": "/usr/sbin/nologin", "expire": "1"},
            "accounts": [first],
        }
        rec_path.write_text(json.dumps(rec))
        locked_host(self.fake)
        plan = plan_of(self.fake)
        self.assertEqual(named(plan, "account")["researcher1"]["action"], "keep")
        noted = named(plan, "kept_accounts")[NOTE_PATH]["entries"]["accounts"]
        self.assertEqual(next(a for a in noted if a["name"] == "researcher1"), first)
        # A note file of a later uninstall wins over the record's.
        later = {**first, "shell": "/bin/zsh"}
        self.fake.file(NOTE, json.dumps({"accounts": [later]}), 0o600)
        noted = named(plan_of(self.fake), "kept_accounts")[NOTE_PATH]["entries"]["accounts"]
        self.assertEqual(next(a for a in noted if a["name"] == "researcher1"), later)
        # A file entry under another UID is not this account's: the record's counts.
        self.fake.file(NOTE, json.dumps({"accounts": [{**later, "uid": "2001"}]}), 0o600)
        noted = named(plan_of(self.fake), "kept_accounts")[NOTE_PATH]["entries"]["accounts"]
        self.assertEqual(next(a for a in noted if a["name"] == "researcher1"), first)
        self.fake.file(NOTE, json.dumps({"accounts": [later]}), 0o600)
        # Without the record (the paths went), the file's notes still count.
        rec_path.unlink()
        noted = named(plan_of(self.fake), "kept_accounts")[NOTE_PATH]["entries"]["accounts"]
        self.assertEqual(next(a for a in noted if a["name"] == "researcher1"), later)

    def test_an_expiry_in_the_future_or_on_day_0_is_no_lock(self) -> None:
        locked_host(self.fake)
        shadow = (self.fake.root / "etc/shadow").read_text()
        future = mod.today() + 30
        self.fake.file(
            "etc/shadow",
            shadow.replace("pinka-build:!:20000:::::1:", f"pinka-build:!:20000:::::{future}:")
            .replace("refplat-api:!:20000:::::1:", "refplat-api:!:20000:::::0:")
            .replace("researcher1:!$6$", "researcher1:$6$"),
            0o600,
        )
        accounts = named(plan_of(self.fake), "account")
        self.assertEqual(
            {n: a["action"] for n, a in accounts.items()},
            dict.fromkeys(KEPT_ACCOUNTS, "lock"),
        )
        # Locked and expired, but with a login shell: no lock either.
        locked_host(self.fake)
        passwd = (self.fake.root / "etc/passwd").read_text()
        self.fake.file(
            "etc/passwd",
            passwd.replace("/home/researcher1:/usr/sbin/nologin", "/home/researcher1:/bin/bash"),
        )
        accounts = named(plan_of(self.fake), "account")
        self.assertEqual(accounts["researcher1"]["action"], "lock")
        self.assertEqual(accounts["pinka-build"]["action"], "keep")

    def test_a_lock_alone_is_a_change(self) -> None:
        self.fake.answer("usermod", rc=0)
        rec_path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(rec_path.read_text())
        rec["added"]["memberships"], rec["added"]["keys"] = [], []
        rec_path.write_text(json.dumps(rec))
        top = self.fake.root / "srv/pinka"
        top.chmod(0o700)

        def changed() -> bool:
            p = params(self.fake)
            mod.run_module(p, run=self.fake.run)
            result = mod.run_module({**p, "state": "apply", "phase": "accounts"}, run=self.fake.run)
            self.assertFalse(any(r["result"] in ("removed", "restored") for r in result["results"]))
            return bool(result["changed"])

        # Only the accounts' locks change something.
        self.assertTrue(changed())
        # Locked already, and the lab root too: nothing changes.
        locked_host(self.fake)
        self.assertFalse(changed())
        # Only the lab root's lock changes something.
        top.chmod(0o755)
        self.assertTrue(changed())

    def test_a_lock_needs_its_note_and_the_uid_of_the_plan(self) -> None:
        self.fake.answer("usermod", rc=0)
        # The note cannot be written: no lock runs, and each says why.
        (self.fake.root / NOTE).mkdir(parents=True)
        results = self.apply()
        self.assertEqual(results[mod.NAMES["kept_accounts"]]["result"], "failed")
        for name in KEPT_ACCOUNTS:
            self.assertEqual(results[name]["result"], "failed")
            self.assertIn("does not note it", results[name]["reason"])
        self.assertEqual(self.fake.ran("usermod"), [])
        (self.fake.root / NOTE).rmdir()
        # Another account took the name since the plan: it is not locked.
        p = params(self.fake)
        mod.run_module(p, run=self.fake.run)
        text = (self.fake.root / "etc/passwd").read_text()
        self.fake.file("etc/passwd", text.replace("researcher1:x:1001:", "researcher1:x:2001:"))
        result = mod.run_module({**p, "state": "apply", "phase": "accounts"}, run=self.fake.run)
        results = {r["name"]: r for r in result["results"] if r["kind"] != "group"}
        self.assertEqual(
            results["researcher1"]["reason"],
            "not locked: researcher1 has UID 2001 now, 1001 in the plan",
        )
        self.assertNotIn(
            ["usermod", "-L", "-e", "1", "-s", "/usr/sbin/nologin", "researcher1"],
            self.fake.calls,
        )
        self.assertEqual(results["pinka-build"]["result"], "locked")

    def test_a_failed_or_needless_lock(self) -> None:
        self.fake.answer("usermod", rc=0)
        self.fake.answer(
            "usermod",
            "-L",
            "-e",
            "1",
            "-s",
            "/usr/sbin/nologin",
            "pinka-build",
            rc=6,
            err="usermod: user 'pinka-build' does not exist\n",
        )
        p = params(self.fake)
        mod.run_module(p, run=self.fake.run)
        # Gone since the plan: nothing to lock.
        text = (self.fake.root / "etc/passwd").read_text()
        self.fake.file(
            "etc/passwd",
            "".join(x for x in text.splitlines(keepends=True) if not x.startswith("refplat-api:")),
        )
        result = mod.run_module({**p, "state": "apply", "phase": "accounts"}, run=self.fake.run)
        results = {r["name"]: r for r in result["results"] if r["kind"] != "group"}
        self.assertEqual(results["refplat-api"]["result"], "already_gone")
        self.assertEqual(
            (results["pinka-build"]["result"], results["pinka-build"]["reason"]),
            ("failed", "usermod: usermod: user 'pinka-build' does not exist"),
        )


class LabRootLockTest(unittest.TestCase):
    """The lab root becomes root:root 0700 without ACL entries; nothing inside changes."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)
        for command in ("gpasswd", "usermod"):
            self.fake.answer(command, rc=0)
        self.fake.answer("pgrep", rc=1)
        self.top = self.fake.root / "srv/pinka"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def apply(self, **overrides: Any) -> dict[str, dict[str, Any]]:
        """The accounts phase's results by name, the groups left out."""
        p = params(self.fake, **overrides)
        mod.run_module(p, run=self.fake.run)
        result = mod.run_module({**p, "state": "apply", "phase": "accounts"}, run=self.fake.run)
        self.results = result["results"]
        return {r["name"]: r for r in result["results"] if r["kind"] != "group"}

    def lab_root(self, **overrides: Any) -> dict[str, Any]:
        return named(plan_of(self.fake, **overrides), "lab_root")["/srv/pinka"]

    def test_the_top_is_locked_and_nothing_inside_changes(self) -> None:
        inner = self.fake.root / "srv/pinka/state/postgres/PG_VERSION"
        self.top.chmod(0o2775)
        os.setxattr(self.top, "system.posix_acl_access", acl(4242))
        os.setxattr(self.top, "system.posix_acl_default", acl(4242))
        inner.chmod(0o640)
        os.setxattr(inner, "system.posix_acl_access", acl(4243))
        inner_before = (inner.stat().st_mode, inner.stat().st_uid, acl_names(inner))
        self.assertEqual(self.lab_root()["reason"], mod.LAB_ROOT_LOCK)
        lock = self.apply()["/srv/pinka"]
        self.assertEqual(lock["result"], "kept")
        self.assertTrue(lock["reason"].startswith("the lab's data: locked (was "), lock["reason"])
        self.assertIn(" 2775) to root: /srv/pinka is root:root 0700", lock["reason"])
        self.assertEqual(self.top.stat().st_mode & 0o7777, 0o700)
        self.assertEqual(acl_names(self.top), [])
        if os.geteuid() == 0:
            self.assertEqual((self.top.stat().st_uid, self.top.stat().st_gid), (0, 0))
        self.assertEqual(
            (inner.stat().st_mode, inner.stat().st_uid, acl_names(inner)), inner_before
        )
        self.assertEqual(inner.read_text(), "18\n")
        # A second run finds it locked; with --purge-data there is no lock.
        self.assertTrue(
            self.apply()["/srv/pinka"]["reason"].startswith(
                "the lab's data: already locked to root"
            )
        )
        self.assertEqual(named(plan_of(self.fake, purge_data=True), "lab_root"), {})

    def test_a_lab_root_behind_a_link_is_locked_where_it_leads(self) -> None:
        data = self.fake.root / "data/lab"
        FakeHost.parents(data)
        self.top.rename(data)
        self.fake.link("srv/pinka", "../data/lab")
        data.chmod(0o755)
        self.assertEqual(self.lab_root()["real"], "/data/lab")
        self.assertIn("locked (was ", self.apply()["/srv/pinka"]["reason"])
        self.assertEqual(data.stat().st_mode & 0o7777, 0o700)
        self.assertTrue(self.top.is_symlink())

    def test_a_lab_root_that_cannot_be_locked_is_named_and_stops_nothing(self) -> None:
        cases = []
        # A link to a system directory.
        shutil.rmtree(self.top)
        self.fake.link("srv/pinka", ".")
        cases.append(("/srv is a system directory", self.lab_root()))
        # No directory.
        self.top.unlink()
        self.fake.file("srv/pinka", "")
        cases.append(("/srv/pinka is no directory", self.lab_root()))
        # A directory above it its group or others could change.
        self.top.unlink()
        self.top.mkdir()
        (self.fake.root / "srv").chmod(0o775)
        cases.append(("/srv, above it, is open to other accounts than root", self.lab_root()))
        (self.fake.root / "srv").chmod(0o777)
        cases.append(("/srv, above it, is open to other accounts than root", self.lab_root()))
        for why, it in cases:
            self.assertEqual(it["reason"], f"{mod.NOT_LOCKED}{why}")
            self.assertNotIn("real", it)
            self.assertFalse(mod.changes_something(it))  # nothing to lock: not counted
        results = self.apply()
        self.assertEqual(results["/srv/pinka"]["result"], "kept")
        self.assertEqual(
            results["/srv/pinka"]["reason"],
            f"{mod.NOT_LOCKED}/srv, above it, is open to other accounts than root",
        )
        self.assertEqual(self.top.stat().st_mode & 0o7777, 0o755)
        self.assertEqual({results[n]["result"] for n in KEPT_ACCOUNTS}, {"locked"})
        plan = json.loads((self.fake.root / "run/pinka-uninstall/plan.json").read_text())
        report = mod.build_report({"results": self.results}, plan)
        self.assertIn(
            "The lab's data at /srv/pinka is not locked to root (/srv, above it, is open to "
            "other accounts than root): see that no account but root can reach it. Where its "
            "top can be locked, every later uninstall offers to lock it again until it is "
            "root:root 0700 without ACL entries.",
            report["follow_ups"],
        )

    def test_a_top_that_changed_since_the_plan_is_not_touched(self) -> None:
        p = params(self.fake)
        mod.run_module(p, run=self.fake.run)
        plan = json.loads((self.fake.root / p["plan_file"].lstrip("/")).read_text())
        lock = named(plan, "lab_root")["/srv/pinka"]
        ctx = mod.Context(make_host(self.fake), p)
        # Swapped for a link elsewhere: that elsewhere keeps its mode.
        other = self.fake.root / "elsewhere"
        other.mkdir()
        other.chmod(0o755)
        self.top.rename(self.fake.root / "moved")
        self.fake.link("srv/pinka", "../elsewhere")
        self.assertEqual(
            mod.apply_lab_root(ctx, lock),
            ("kept", f"{mod.NOT_LOCKED}it resolves to /elsewhere now, to /srv/pinka in the plan"),
        )
        self.assertEqual(other.stat().st_mode & 0o7777, 0o755)
        # Gone: nothing to lock.
        self.top.unlink()
        self.assertEqual(mod.apply_lab_root(ctx, lock), ("already_gone", ""))
        # Swapped between its check and the lock: lock_directory refuses.
        (self.fake.root / "moved").rename(self.top)
        self.top.chmod(0o2775)
        real_fstat = os.fstat

        def swapped(fd: int) -> os.stat_result:
            fields = list(real_fstat(fd))
            fields[1] += 1  # another inode: not the directory that was checked
            return os.stat_result(fields)

        with mock.patch.object(os, "fstat", swapped):
            self.assertEqual(
                mod.apply_lab_root(ctx, lock),
                ("kept", f"{mod.NOT_LOCKED}/srv/pinka {mod.SWAPPED}"),
            )
        self.assertEqual(self.top.stat().st_mode & 0o7777, 0o2775)
        # An error is the reason; the lock stops nothing.
        with mock.patch.object(mod, "lock_directory", side_effect=PermissionError(1, "denied")):
            self.assertEqual(
                mod.apply_lab_root(ctx, lock),
                ("kept", f"{mod.NOT_LOCKED}PermissionError: [Errno 1] denied"),
            )

    def test_a_lab_root_counts_as_locked_only_when_it_is(self) -> None:
        host = make_host(self.fake)
        self.top.chmod(0o755)
        self.assertFalse(mod.dir_locked(host, "/srv/pinka"))
        self.top.chmod(0o700)
        self.assertTrue(mod.dir_locked(host, "/srv/pinka"))
        # An ACL entry whose mask grants nothing leaves the mode 0700: the
        # entry alone makes it unlocked.
        undefined = 0xFFFFFFFF
        entries = [(0x01, 7, undefined), (0x02, 5, 4242), (0x04, 0, undefined)]
        entries += [(0x10, 0, undefined), (0x20, 0, undefined)]
        value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *e) for e in entries)
        os.setxattr(self.top, "system.posix_acl_access", value)
        self.assertEqual(self.top.stat().st_mode & 0o7777, 0o700)
        self.assertFalse(mod.dir_locked(host, "/srv/pinka"))
        os.removexattr(self.top, "system.posix_acl_access")
        self.assertTrue(mod.dir_locked(host, "/srv/pinka"))
        self.assertFalse(mod.dir_locked(host, "/srv/pinka/missing"))
        # On a host, root must own it too: user and group.
        on_host = mod.Host(self.fake.run, "/")
        if os.geteuid() == 0:
            for owner, locked in (((0, 4242), False), ((4242, 0), False), ((0, 0), True)):
                os.chown(self.top, *owner)
                self.assertEqual(mod.dir_locked(on_host, str(self.top)), locked, owner)
            os.chown(self.top, 4242, 4242)
        self.assertEqual(self.top.stat().st_mode & 0o7777, 0o700)
        self.assertNotEqual((self.top.stat().st_uid, self.top.stat().st_gid), (0, 0))
        self.assertFalse(mod.dir_locked(on_host, str(self.top)))

    def test_every_change_goes_through_the_descriptor(self) -> None:
        self.top.chmod(0o2775)
        os.setxattr(self.top, "system.posix_acl_access", acl(4242))
        by_path = mock.Mock(side_effect=AssertionError("changed by path, not by descriptor"))
        removed = mock.Mock(wraps=os.removexattr)
        with mock.patch.multiple(
            os, chmod=by_path, chown=by_path, lchown=by_path, setxattr=by_path, removexattr=removed
        ):
            self.assertEqual(mod.lock_directory(self.top, chown=False), (True, ""))
        self.assertEqual(self.top.stat().st_mode & 0o7777, 0o700)
        self.assertEqual(acl_names(self.top), [])
        self.assertTrue(removed.call_args_list)
        for call in removed.call_args_list:
            self.assertIsInstance(call.args[0], int)

    def test_it_runs_as_root_and_gives_the_top_to_root(self) -> None:
        p = params(self.fake)
        mod.run_module(p, run=self.fake.run)
        plan = json.loads((self.fake.root / p["plan_file"].lstrip("/")).read_text())
        lock = named(plan, "lab_root")["/srv/pinka"]
        ctx = mod.Context(make_host(self.fake), p)
        calls: list[bool] = []

        def record_lock(path: Path, *, chown: bool) -> tuple[bool, str]:
            calls.append(chown)
            return True, ""

        with mock.patch.object(mod, "lock_directory", record_lock):
            for euid in (0, 4242):
                with mock.patch.object(os, "geteuid", return_value=euid):
                    self.assertEqual(mod.apply_lab_root(ctx, lock)[0], "kept")
        self.assertEqual(calls, [True, False])  # root gives it to root:root
        # On the real root, uninstall without root locks nothing (and this test never could).
        on_host = mod.Context(mod.Host(self.fake.run, "/"), p)
        never = mock.Mock(side_effect=AssertionError("the real root was about to be locked"))
        # Nested: a parenthesized with is documented from Python 3.10 only.
        with mock.patch.object(mod, "lock_directory", never):  # noqa: SIM117
            with mock.patch.object(os, "geteuid", return_value=4242):
                self.assertEqual(
                    mod.apply_lab_root(on_host, lock),
                    ("kept", f"{mod.NOT_LOCKED}uninstall does not run as root"),
                )
        never.assert_not_called()

    def test_the_fake_root_does_not_depend_on_the_umask(self) -> None:
        old = os.umask(0o002)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                fake = FakeHost(Path(tmp))
                full_install(fake)
                self.assertEqual(
                    named(plan_of(fake), "lab_root")["/srv/pinka"]["reason"], mod.LAB_ROOT_LOCK
                )
        finally:
            os.umask(old)


class RecordsLastTest(unittest.TestCase):
    """Uninstall's own records go last, and only when everything before them went."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def apply(self, phase: str = "paths", **overrides: Any) -> dict[str, dict[str, Any]]:
        """The results by name, the groups left out."""
        p = params(self.fake, **overrides)
        mod.run_module(p, run=self.fake.run)
        result = mod.run_module({**p, "state": "apply", "phase": phase}, run=self.fake.run)
        return {r["name"]: r for r in result["results"] if r["kind"] != "group"}

    def exists(self, name: str) -> bool:
        return os.path.lexists(self.fake.root / name.lstrip("/"))

    def test_a_failure_before_them_keeps_the_records_for_the_next_run(self) -> None:
        self.fake.file(NOTE, "{}", 0o600)
        failed = [
            {
                "phase": "accounts",
                "kind": "account",
                "name": "researcher1",
                "action": "lock",
                "result": "failed",
                "reason": "usermod: example",
            },
            {
                "phase": "units",
                "kind": "unit",
                "name": "pinka-core.service",
                "action": "remove",
                "result": "removed",
                "reason": "",
            },
        ]
        results = self.apply(results=failed)
        records = ("/var/lib/pinka", "/etc/pinka", "/var/lib/pinka/install-record.json")
        for name in records:
            self.assertEqual(results[name]["result"], "kept", name)
            self.assertEqual(results[name]["reason"], mod.unfinished(1))
        self.assertEqual(
            mod.unfinished(1),
            "kept: uninstall did not finish (1 item could not be removed or locked); fix what "
            "failed and run uninstall again, which finishes from these records",
        )
        for name in (
            "/etc/pinka/lab.json",
            "/etc/pinka/platform/active.json",
            "/var/lib/pinka/install-record.json",
            "/var/lib/pinka/preflight/x.json",
            "/var/lib/pinka/kept-accounts.json",
        ):
            self.assertTrue(self.exists(name), name)
        # What is no record goes all the same.
        self.assertEqual(results["/usr/local/lib/pinka"]["result"], "removed")
        self.assertFalse(self.exists("/usr/local/lib/pinka"))
        # The report says so first.
        plan = json.loads((self.fake.root / "run/pinka-uninstall/plan.json").read_text())
        done = [
            mod.result_of(i, "kept", "")
            for i in plan["items"]
            if i["phase"] != "paths" and (i["kind"], i["name"]) != ("account", "researcher1")
        ]
        report = mod.build_report({"results": done + failed + list(results.values())}, plan)
        self.assertEqual(
            report["follow_ups"][0],
            "Uninstall did not finish: 1 item could not be removed or locked (the report names "
            "each and why). Its records stay in /etc/pinka and /var/lib/pinka: fix what failed, "
            "then run uninstall again, which finishes from there.",
        )
        # The next run, with nothing failed before, finishes.
        results = self.apply()
        for name in records:
            self.assertEqual(results[name]["result"], "removed", name)
        self.assertFalse(self.exists("/etc/pinka"))
        self.assertFalse(self.exists("/var/lib/pinka/install-record.json"))
        # Only the note of the kept accounts stays below pinka's state.
        self.assertEqual(
            sorted(p.name for p in (self.fake.root / "var/lib/pinka").iterdir()),
            ["kept-accounts.json"],
        )
        self.assertEqual((self.fake.root / NOTE).read_text(), "{}")

    def test_a_failure_in_the_paths_phase_before_them_keeps_them(self) -> None:
        self.fake.file("usr/local/share/pinka/x", "")
        real_remove = mod.Host.remove

        def remove(host: mod.Host, name: str) -> None:
            if name == "/usr/local/share/pinka":
                raise PermissionError(13, "Permission denied", name)
            real_remove(host, name)

        with mock.patch.object(mod.Host, "remove", remove):
            results = self.apply()
        self.assertEqual(results["/usr/local/share/pinka"]["result"], "failed")
        for name in ("/var/lib/pinka", "/etc/pinka", "/var/lib/pinka/install-record.json"):
            self.assertEqual(results[name]["result"], "kept", name)
        self.assertEqual(results["/etc/pinka"]["reason"], mod.unfinished(1))

    def test_after_a_finished_run_nothing_is_left_to_remove(self) -> None:
        # Only the accounts and paths phases run here, so other phases still
        # have items: to_remove is checked on a host with only what uninstall
        # kept (the next test).
        self.fake.answer("gpasswd", rc=0)
        self.fake.answer("usermod", rc=0)
        self.fake.answer("pgrep", rc=1)
        accounts = self.apply("accounts")
        self.assertEqual({accounts[n]["result"] for n in KEPT_ACCOUNTS}, {"locked"})
        paths = self.apply()
        self.assertTrue(self.exists(NOTE))
        # What the earlier run left, as the locks leave the accounts.
        locked_host(self.fake)
        # Bootstrap installs /opt/pinka for the second run: it counts for nothing.
        plan = plan_of(self.fake, opt_existed=False)
        self.assertEqual(plan["record"], "missing")
        acting = [i for i in plan["items"] if i["action"] != "keep" and i.get("counted", True)]
        self.assertEqual(
            [(i["kind"], i["name"]) for i in acting if i["phase"] in ("accounts", "paths")], []
        )
        self.assertEqual(named(plan, "kept_accounts")[NOTE_PATH]["action"], "keep")
        self.assertNotIn("/var/lib/pinka", named(plan, "state_dir"))
        self.assertEqual(
            {n: a["action"] for n, a in named(plan, "account").items()},
            dict.fromkeys(KEPT_ACCOUNTS, "keep"),
        )
        self.assertEqual(paths["/var/lib/pinka"]["result"], "removed")

    def test_a_host_with_only_what_uninstall_kept_has_nothing_to_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeHost(Path(tmp))
            locked_host(fake)
            fake.file(
                "etc/group",
                "root:x:0:\nowner1:x:1000:\nresearcher1:x:1001:\npinka:x:1002:researcher1\n",
            )
            fake.file("srv/pinka/state/x", "")
            (fake.root / "srv/pinka").chmod(0o700)
            note = {
                "lab_root": "/srv/pinka",
                "lock": {"shell": "/usr/sbin/nologin", "expire": "1"},
                "accounts": [{"name": "researcher1", "uid": "1001", "gid": "1001"}],
                "groups": [{"name": "pinka", "gid": "1002"}],
            }
            fake.file(NOTE, json.dumps(note), 0o600)
            fake.file("var/log/pinka-uninstall/r.json", "{}")
            # Bootstrap installs /opt/pinka for this run: it counts for nothing.
            plan = plan_of(fake, opt_existed=False)
            # What bootstrap reads: nothing left to remove, restore or lock.
            self.assertEqual(plan["to_remove"], 0)
            self.assertEqual(named(plan, "account")["researcher1"]["action"], "keep")
            self.assertEqual(named(plan, "group")["pinka"]["action"], "keep")
            self.assertEqual(
                mod.plan_text(plan).splitlines()[-1].split(", ")[:3],
                ["0 to remove", "0 to restore", "0 to lock"],
            )
            # The note is named once, by the accounts phase that rewrites it;
            # only when nothing is kept any more, by the paths phase.
            self.assertIn(NOTE_PATH, named(plan, "kept_accounts"))
            self.assertNotIn(NOTE_PATH, named(plan, "kept"))
            fake.file("etc/passwd", "root:x:0:0:root:/root:/bin/bash\n")
            fake.file("etc/group", "root:x:0:\n")
            plan = plan_of(fake, opt_existed=False)
            self.assertEqual(named(plan, "kept_accounts"), {})
            self.assertEqual(named(plan, "kept")[NOTE_PATH]["action"], "keep")

    def test_without_a_record_the_note_says_what_purge_data_removes(self) -> None:
        note = {
            "lab_root": "/data/lab",
            "accounts": [
                {"name": "researcher1", "uid": "1001", "gid": "1001", "shell": "/bin/bash"},
                {"name": "refplat-api", "uid": "60578", "gid": "985", "shell": "/usr/sbin/nologin"},
            ],
            "groups": [
                {"name": "refplat-db", "gid": "984", "component": False},
                {"name": "docker", "gid": "983", "component": True},
            ],
        }
        self.fake.file(NOTE, json.dumps(note), 0o600)
        for name in (
            "var/lib/pinka/install-record.json",
            "etc/pinka/lab.json",
            "etc/pinka/platform/active.json",
        ):
            (self.fake.root / name).unlink()
        self.fake.file("data/lab/state/x", "")
        locked_host(self.fake)
        plan = plan_of(self.fake, purge_data=True)
        accounts = named(plan, "account")
        self.assertEqual(accounts["researcher1"]["action"], "remove")
        self.assertEqual(accounts["researcher1"]["reason"], f"{mod.KEPT_EARLIER}; {mod.HOME_STAYS}")
        self.assertEqual(accounts["refplat-api"]["action"], "remove")
        self.assertEqual(named(plan, "group")["refplat-db"]["action"], "remove")
        # Docker's group goes only with Docker's data, which stays without
        # --remove-component on a host without a record.
        docker = named(plan, "group")["docker"]
        self.assertEqual(docker["action"], "keep")
        self.assertEqual(
            docker["reason"],
            f"{mod.KEPT_EARLIER}; kept while docker's data stays; --remove-component docker "
            "removes both",
        )
        self.assertNotIn("/var/lib/docker", named(plan, "data"))
        both = plan_of(self.fake, purge_data=True, remove_components=["docker"])
        self.assertEqual(named(both, "group")["docker"]["action"], "remove")
        # The lab root the note names goes with the data.
        self.assertEqual(named(plan, "data")["/data/lab"]["action"], "remove")
        # So does the note, with pinka's state.
        self.assertEqual(
            named(plan, "state_dir")["/var/lib/pinka"]["keep"],
            ["/var/lib/pinka/install-record.json"],
        )
        self.assertNotIn(mod.NAMES["kept_accounts"], named(plan, "kept"))
        # Without --purge-data they stay as they are: locked already.
        plan = plan_of(self.fake)
        self.assertEqual(named(plan, "account")["researcher1"]["action"], "keep")
        self.assertEqual(named(plan, "data")["/data/lab"]["action"], "keep")

    def test_a_note_others_could_write_or_with_other_ids_names_nothing(self) -> None:
        note = {
            "accounts": [
                # The owner's account under another UID, and researcher1's.
                {"name": "owner1", "uid": "4242", "gid": "1000"},
                {"name": "researcher1", "uid": "1001", "gid": "1001"},
            ],
            "groups": [{"name": "owner1", "gid": "4242"}, {"name": "pinka", "gid": "1002"}],
        }
        path = self.fake.file(NOTE, json.dumps(note), 0o600)
        (self.fake.root / "var/lib/pinka/install-record.json").unlink()
        (self.fake.root / "etc/pinka/lab.json").unlink()
        plan = plan_of(self.fake, purge_data=True)
        accounts = named(plan, "account")
        self.assertNotIn("owner1", accounts)
        self.assertEqual(accounts["researcher1"]["reason"], f"{mod.KEPT_EARLIER}; {mod.HOME_STAYS}")
        groups = named(plan, "group")
        self.assertNotIn("owner1", groups)
        self.assertEqual(groups["pinka"]["action"], "remove")
        self.assertEqual(plan["warnings"], [])
        # A note others could write, or no regular file, names nothing at all.
        for mode in (0o620, 0o602):
            path.chmod(mode)
            plan = plan_of(self.fake, purge_data=True)
            self.assertNotIn("researcher1", named(plan, "account"))
            self.assertIn(
                "Uninstall ignores the note of the kept accounts: "
                f"{mod.NAMES['kept_accounts']} is not root's own, or others can write it.",
                plan["warnings"][-1],
            )
        path.unlink()
        self.fake.link(NOTE, "/etc/passwd")
        plan = plan_of(self.fake, purge_data=True)
        self.assertNotIn("researcher1", named(plan, "account"))
        self.assertIn(f"{mod.NAMES['kept_accounts']} is no regular file", plan["warnings"][-1])
        self.assertIn("Warnings:", mod.plan_text(plan))


class FollowUpTest(unittest.TestCase):
    """The report says what the owner does outside the host, and whether to reboot."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_tailnet_node_and_the_deploy_key(self) -> None:
        self.fake.answer(
            "tailscale",
            "status",
            "--json",
            out=json.dumps({"Self": {"HostName": "lab1", "TailscaleIPs": ["192.0.2.20"]}}),
        )
        self.fake.commands.add("ssh-keygen")
        self.fake.answer("ssh-keygen", "-l", out="256 SHA256:examplefingerprint deploy (ED25519)\n")
        active = json.loads((self.fake.root / "etc/pinka/platform/active.json").read_text())
        active["release"] = {"target": "/srv/pinka/platforms/refplat/releases/v1"}
        self.fake.file("etc/pinka/platform/active.json", json.dumps(active))
        self.fake.file(
            "srv/pinka/platforms/refplat/releases/v1/DEPLOYED_FROM.json",
            json.dumps({"source": {"repo": "git@git.example.com:example-org/refplat.git"}}),
        )
        plan = plan_of(self.fake)
        self.assertEqual(
            plan["follow_ups"],
            [
                "Delete the node lab1 (192.0.2.20) in the Tailscale admin console (Machines): "
                "uninstall logs it out, which does not take it off the tailnet.",
                "Revoke the platform's read-only deploy key SHA256:examplefingerprint on the Git "
                "host of git@git.example.com:example-org/refplat.git: uninstall removes its "
                "private half from this host.",
                home_line(self.fake, "lock"),
                mod.KEPT_FOLLOW_UP,
            ],
        )
        text = mod.plan_text(plan)
        self.assertIn("\nAfterwards:\n  - Delete the node lab1", text)
        done = [mod.result_of(i, "kept", "") for i in plan["items"]]
        report = mod.build_report({"results": done}, plan)
        self.assertEqual(report["follow_ups"], plan["follow_ups"])

    def test_only_the_kept_data_when_pinka_neither_joined_nor_deployed(self) -> None:
        rec_path = self.fake.root / "var/lib/pinka/install-record.json"
        rec = json.loads(rec_path.read_text())
        rec["added"]["components"]["tailscale"] = False
        rec_path.write_text(json.dumps(rec))
        (self.fake.root / "var/lib/pinka/git/deploy_key.pub").unlink()
        plan = plan_of(self.fake)
        self.assertEqual(plan["follow_ups"], [home_line(self.fake, "lock"), mod.KEPT_FOLLOW_UP])
        # With --purge-data only the researcher's home stays to say anything about.
        plan = plan_of(self.fake, purge_data=True)
        self.assertEqual(plan["follow_ups"], [home_line(self.fake, "remove")])

    def test_the_report_says_whether_to_reboot(self) -> None:
        plan = plan_of(self.fake)

        def result(kind: str, name: str, outcome: str) -> dict[str, Any]:
            return {
                "phase": "dropins",
                "kind": kind,
                "name": name,
                "action": "restore",
                "result": outcome,
                "reason": "",
            }

        report = mod.build_report(
            {"results": [result("file", "/etc/sysctl.d/60-pinka.conf", "removed")]}, plan
        )
        self.assertFalse(report["reboot_needed"])
        self.assertEqual(report["reboot_reasons"], [])
        report = mod.build_report(
            {
                "results": [
                    result("initramfs", "the initramfs", "restored"),
                    result("mok", "/var/lib/dkms/mok.pub", "kept"),
                ]
            },
            plan,
        )
        self.assertTrue(report["reboot_needed"])
        self.assertEqual(len(report["reboot_reasons"]), 2)
        self.assertIn("nouveau", report["reboot_reasons"][0])


class BootTimeTest(unittest.TestCase):
    """What takes effect at boot comes back and is regenerated."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_boot_files_go_and_what_reads_them_is_regenerated(self) -> None:
        for name in (
            "etc/modprobe.d/pinka-blacklist-nouveau.conf",
            "etc/sysctl.d/60-pinka.conf",
            "etc/ld.so.conf.d/pinka-wsl.conf",
        ):
            self.fake.file(name, "x\n")
        for command in ("systemctl", "sysctl", "ldconfig", "update-initramfs", "visudo"):
            self.fake.answer(command, rc=0)
        self.fake.answer("/usr/sbin/sshd", "-t", rc=0)
        self.fake.answer("timedatectl", rc=0)
        self.fake.answer("systemctl", "is-enabled", out="disabled\n")
        self.fake.answer("systemctl", "is-enabled", "docker.service", out="enabled\n")
        p = params(self.fake)
        mod.run_module(p, run=self.fake.run)
        plan = json.loads((self.fake.root / p["plan_file"].lstrip("/")).read_text())
        self.assertIn("the initramfs", named(plan, "initramfs"))
        result = mod.run_module({**p, "state": "apply", "phase": "dropins"}, run=self.fake.run)
        results = {r["name"]: r for r in result["results"]}
        for name in (
            "/etc/modprobe.d/pinka-blacklist-nouveau.conf",
            "/etc/sysctl.d/60-pinka.conf",
            "/etc/ld.so.conf.d/pinka-wsl.conf",
        ):
            self.assertEqual(results[name]["result"], "removed", name)
            self.assertFalse((self.fake.root / name.lstrip("/")).exists(), name)
        self.assertEqual(results["the initramfs"]["result"], "restored")
        for argv in (
            ["sysctl", "--system"],
            ["ldconfig"],
            ["update-initramfs", "-u", "-k", "all"],
            ["systemctl", "daemon-reload"],
            ["systemctl", "disable", "--now", "docker.service"],
        ):
            self.assertIn(argv, self.fake.calls)
        # The initramfs is rebuilt after the blacklist is gone.
        order = [r["name"] for r in result["results"]]
        self.assertGreater(
            order.index("the initramfs"),
            order.index("/etc/modprobe.d/pinka-blacklist-nouveau.conf"),
        )
        report = mod.build_report({"results": result["results"]}, plan)
        self.assertTrue(report["reboot_needed"])
        self.assertIn("nouveau", report["reboot_reasons"][0])


class ReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_report_names_every_item_and_leaves_one_pending(self) -> None:
        p = params(self.fake)
        mod.run_module(p, run=self.fake.run)
        paths = mod.run_module({**p, "state": "apply", "phase": "paths"}, run=self.fake.run)
        result = mod.run_module(
            {**p, "state": "report", "results": paths["results"], "repo_commit": "a" * 40},
            run=self.fake.run,
        )
        report_path = self.fake.root / p["report_file"].lstrip("/")
        text = report_path.read_text()
        report = json.loads(text)
        self.assertEqual(report_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(report["machine"], "lab1")
        self.assertEqual(report["started_at"], "2026-10-22T10:00:00Z")
        self.assertEqual(report["repo_commit"], "a" * 40)
        self.assertTrue(report["finished_at"].endswith("Z"))
        plan = json.loads((self.fake.root / p["plan_file"].lstrip("/")).read_text())
        self.assertEqual(len(report["items"]), len(plan["items"]))
        phases = [mod.PHASES.index(i["phase"]) for i in report["items"]]
        self.assertEqual(phases, sorted(phases))
        # The phases that never ran are failures in the report.
        stop = next(i for i in report["items"] if i["name"] == "pinka stop")
        self.assertEqual(stop["result"], "failed")
        self.assertIn("not carried out", stop["reason"])
        # Bootstrap finishes /opt/pinka's item with sed: one line each.
        self.assertEqual(text.count('"result": "pending"'), 1)
        self.assertEqual(text.count(f'"reason": "{mod.PENDING_REASON}"'), 1)
        self.assertEqual(result["counts"]["pending"], 1)
        self.assertGreater(result["counts"]["failed"], 0)
        # Ansible takes a result's key "failed" for a failed task, whatever it counts.
        self.assertEqual(set(result), {"changed", "counts"})

    def test_errors(self) -> None:
        p = params(self.fake)
        with self.assertRaisesRegex(ValueError, "holds no plan"):
            mod.run_module({**p, "state": "apply", "phase": "units"}, run=self.fake.run)
        mod.run_module(p, run=self.fake.run)
        with self.assertRaisesRegex(ValueError, "unknown phase"):
            mod.run_module({**p, "state": "apply", "phase": "everything"}, run=self.fake.run)
        with self.assertRaisesRegex(ValueError, "no such phase"):
            mod.item("everything", "x", "x", "remove", "x")

    def test_check_mode_writes_nothing(self) -> None:
        p = params(self.fake)
        result = mod.run_module(p, run=self.fake.run, check_mode=True)
        self.assertIn("Uninstall plan for lab1", result["text"])
        self.assertFalse((self.fake.root / p["plan_file"].lstrip("/")).exists())


if __name__ == "__main__":
    unittest.main()


class LoopPoolDirectoryTest(unittest.TestCase):
    """The Incus loop pool's directory on btrfs: No_COW set back, a created one removed if empty."""

    DISKS = "/var/lib/incus/disks"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def with_record(self, **added: Any) -> None:
        self.fake.file("var/lib/pinka/install-record.json", json.dumps(record(**added)), 0o600)
        (self.fake.root / self.DISKS.lstrip("/")).mkdir(parents=True, exist_ok=True)

    def run_phase(self, phase: str) -> dict[str, dict[str, Any]]:
        p = params(self.fake)
        mod.run_module(p, run=self.fake.run)
        result = mod.run_module({**p, "state": "apply", "phase": phase}, run=self.fake.run)
        return {r["name"]: r for r in result["results"]}

    def test_no_cow_set_on_an_existing_directory_is_set_back(self) -> None:
        self.with_record(changed={f"nocow:{self.DISKS}": "off"})
        nocow = named(plan_of(self.fake), "nocow")
        self.assertEqual(set(nocow), {self.DISKS})
        self.assertEqual(nocow[self.DISKS]["action"], "restore")
        self.fake.answer("chattr", rc=0)
        results = self.run_phase("dropins")
        self.assertEqual(results[self.DISKS]["result"], "restored")
        self.assertIn(["chattr", "-C", self.DISKS], self.fake.calls)

    def test_no_cow_it_had_before_stays(self) -> None:
        self.with_record(changed={f"nocow:{self.DISKS}": "on"})
        self.assertEqual(named(plan_of(self.fake), "nocow"), {})

    def test_a_directory_pinka_created_goes_only_when_empty(self) -> None:
        self.with_record(paths=[self.DISKS])
        created = named(plan_of(self.fake), "created_dir")
        self.assertEqual(created[self.DISKS]["phase"], "paths")
        disks = self.fake.root / self.DISKS.lstrip("/")
        (disks / "pool0.img").write_text("kept pool")
        results = self.run_phase("paths")
        self.assertEqual(results[self.DISKS]["result"], "kept")
        self.assertTrue((disks / "pool0.img").exists())
        # The records went at the end of that phase; the item itself, again:
        (disks / "pool0.img").unlink()
        ctx = mod.Context(make_host(self.fake), params(self.fake))
        self.assertEqual(mod.apply_created_dir(ctx, created[self.DISKS]), ("removed", ""))
        self.assertFalse(disks.exists())
        self.assertEqual(mod.apply_created_dir(ctx, created[self.DISKS]), ("already_gone", ""))


class LabRootIdentityTest(unittest.TestCase):
    """The lab root must be the one recorded: otherwise the whole uninstall is refused."""

    ID = "c" * 32

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHost(Path(self._tmp.name))
        full_install(self.fake)
        for command in ("gpasswd", "usermod"):
            self.fake.answer(command, rc=0)
        self.fake.answer("pgrep", rc=1)
        self.record_path = self.fake.root / "var/lib/pinka/install-record.json"
        self.identity(mount_point=True)
        self.mounted(True)
        self.fake.file(
            "srv/pinka/" + mod.LAB_ROOT_MARKER,
            json.dumps({"schema_version": 1, "id": self.ID}),
            0o600,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def identity(self, **changes: Any) -> None:
        data = json.loads(self.record_path.read_text())
        data["lab_root"] = {
            "path": "/srv/pinka",
            "real": "/srv/pinka",
            "id": self.ID,
            "mount_point": False,
            **changes,
        }
        self.record_path.write_text(json.dumps(data))

    def mounted(self, own: bool) -> None:
        lines = "27 1 254:0 / / rw,relatime - ext4 /dev/vda rw\n"
        if own:
            lines += "48 27 254:96 / /srv/pinka rw,relatime shared:30 - ext4 /dev/vdg rw\n"
        self.fake.file("proc/self/mountinfo", lines)

    def refusal(self, **overrides: Any) -> str:
        return str(plan_of(self.fake, **overrides)["refusal"])

    def test_the_recorded_lab_root_is_locked_as_before(self) -> None:
        plan = plan_of(self.fake)
        self.assertEqual(plan["refusal"], "")
        self.assertEqual(named(plan, "lab_root")["/srv/pinka"]["reason"], mod.LAB_ROOT_LOCK)

    def test_an_unmounted_lab_root_refuses_the_whole_uninstall(self) -> None:
        (self.fake.root / "srv/pinka" / mod.LAB_ROOT_MARKER).unlink()
        self.mounted(False)
        for purge in (False, True):
            refusal = self.refusal(purge_data=purge)
            self.assertTrue(
                refusal.startswith("the lab root /srv/pinka is not the one pinka recorded: "),
                refusal,
            )
            self.assertIn("/srv/pinka is no mount point now", refusal)
            self.assertIn("its marker .pinka-lab-root is missing", refusal)
            self.assertIn("Nothing is changed: no lock, account, group, home or file", refusal)

    def test_another_file_system_there_refuses(self) -> None:
        self.fake.file(
            "srv/pinka/" + mod.LAB_ROOT_MARKER,
            json.dumps({"schema_version": 1, "id": "d" * 32}),
            0o600,
        )
        self.fake.file(
            "proc/self/mountinfo",
            "27 1 254:0 / / rw - ext4 /dev/vda rw\n"
            "48 27 254:112 / /srv/pinka rw - xfs /dev/vdh rw\n",
        )
        self.assertIn("its marker .pinka-lab-root is another lab's", self.refusal())

    def test_a_guard_bind_left_by_an_earlier_uninstall_refuses_nothing(self) -> None:
        # release_guards could not unmount it (busy), or the uninstall was killed.
        self.fake.file(
            "proc/self/mountinfo",
            "27 1 254:0 / / rw - ext4 /dev/vda rw\n"
            "48 27 254:96 / /srv/pinka rw shared:30 - ext4 /dev/vdg rw\n"
            "61 48 254:96 / /srv/pinka ro shared:30 - ext4 /dev/vdg rw\n",
        )
        self.assertEqual(self.refusal(), "")

    def purge_item(self, path: str) -> tuple[str, str] | None:
        """apply_path on --purge-data's data item; the deletion fails halfway (None), as rmtree
        raises on an immutable file, or the rule keeps the path (its result)."""
        ctx = mod.Context(make_host(self.fake), params(self.fake, purge_data=True))
        it = {"phase": "paths", "kind": "data", "name": path, "action": "remove", "reason": ""}
        with mock.patch.object(mod.Host, "remove", side_effect=PermissionError(1, "immutable")):
            try:
                return mod.apply_path(ctx, it)
            except PermissionError:
                return None

    def test_an_interrupted_purge_finishes_when_run_again(self) -> None:
        # A lab root on the root file system: --purge-data deletes it.
        self.identity(mount_point=False)
        self.mounted(False)
        self.assertIsNone(self.purge_item("/srv/pinka"))  # failed halfway, after the mark
        self.assertIs(json.loads(self.record_path.read_text())["lab_root"]["purging"], True)
        self.assertEqual(self.record_path.stat().st_mode & 0o777, 0o600)
        # The deletion took the marker; the run again is not refused.
        (self.fake.root / "srv/pinka" / mod.LAB_ROOT_MARKER).unlink()
        self.assertEqual(self.refusal(purge_data=True), "")
        # Without --purge-data it is refused; so is anything else until the purge finished.
        refusal = self.refusal()
        self.assertIn("did not finish: run the uninstall again with --purge-data", refusal)
        self.assertIn("Nothing is changed", refusal)

    def test_an_interrupted_purge_of_a_lab_root_noted_only_in_the_kept_note(self) -> None:
        self.fake.commands.discard("incus")  # the first uninstall removed it
        identity = {**json.loads(self.record_path.read_text())["lab_root"], "mount_point": False}
        self.record_path.unlink()
        note = self.fake.file(
            "var/lib/pinka/kept-accounts.json",
            json.dumps(
                {"schema_version": 1, "lab_root": "/srv/pinka", "lab_root_identity": identity}
            ),
            0o600,
        )
        self.mounted(False)
        self.purge_item("/srv/pinka")
        self.assertIs(json.loads(note.read_text())["lab_root_identity"]["purging"], True)
        (self.fake.root / "srv/pinka" / mod.LAB_ROOT_MARKER).unlink()
        self.assertEqual(self.refusal(purge_data=True), "")

    def test_a_lab_root_the_rule_keeps_is_not_marked(self) -> None:
        # A mount point lies at the lab root (mounted in setUp): --purge-data keeps it.
        result = self.purge_item("/srv/pinka")
        self.assertIsNotNone(result)
        self.assertEqual(result[0] if result else "", "kept")
        self.assertIn("a mount point lies", result[1] if result else "")
        self.assertNotIn("purging", json.loads(self.record_path.read_text())["lab_root"])

    def test_a_note_uninstall_does_not_trust_is_never_marked(self) -> None:
        self.identity(mount_point=False)
        self.mounted(False)
        note = self.fake.file(
            "var/lib/pinka/kept-accounts.json",
            json.dumps({"lab_root": "/srv/pinka", "lab_root_identity": {"id": "x"}}),
            0o666,
        )
        before = note.read_bytes()
        self.purge_item("/srv/pinka")
        self.assertIs(json.loads(self.record_path.read_text())["lab_root"]["purging"], True)
        self.assertEqual(note.read_bytes(), before)
        self.assertEqual(note.stat().st_mode & 0o777, 0o666)

    def test_a_kept_lab_root_that_changed_is_never_purged(self) -> None:
        (self.fake.root / "srv/old").mkdir()
        identity = {"path": "/srv/old", "real": "/srv/old", "id": "a" * 32, "mount_point": False}
        data = json.loads(self.record_path.read_text())
        data["kept_lab_roots"] = [
            {"path": "/srv/old", "identity": identity, "uids": [], "gids": []}
        ]
        self.record_path.write_text(json.dumps(data))
        # Reused for unrelated data: no marker of that lab any more.
        item = named(plan_of(self.fake, purge_data=True), "data")["/srv/old"]
        self.assertEqual(item["action"], "keep")
        self.assertIn("not deleted: its marker .pinka-lab-root is missing", item["reason"])
        # Still that lab root: --purge-data removes it.
        self.fake.file(
            "srv/old/" + mod.LAB_ROOT_MARKER,
            json.dumps({"schema_version": 1, "id": "a" * 32}),
            0o600,
        )
        self.assertEqual(
            named(plan_of(self.fake, purge_data=True), "data")["/srv/old"]["action"], "remove"
        )
        # A directory on the way to it that another account could change: kept.
        (self.fake.root / "srv").chmod(0o775)
        item = named(plan_of(self.fake, purge_data=True), "data")["/srv/old"]
        self.assertEqual(item["action"], "keep")
        self.assertIn(
            "not deleted: /srv, on the way to /srv/old, is not root's alone", item["reason"]
        )
        (self.fake.root / "srv").chmod(0o755)
        # Its purge interrupted after the marker went: marked, so the run again removes it.
        self.purge_item("/srv/old")
        kept = json.loads(self.record_path.read_text())["kept_lab_roots"][0]
        self.assertIs(kept["identity"]["purging"], True)
        (self.fake.root / "srv/old" / mod.LAB_ROOT_MARKER).unlink()
        self.assertEqual(
            named(plan_of(self.fake, purge_data=True), "data")["/srv/old"]["action"], "remove"
        )

    def test_a_marker_another_account_can_write_does_not_count(self) -> None:
        (self.fake.root / "srv/pinka" / mod.LAB_ROOT_MARKER).chmod(0o644)
        self.assertIn("no regular file of root's", self.refusal())

    def test_without_a_record_the_kept_notes_identity_decides(self) -> None:
        identity = json.loads(self.record_path.read_text())["lab_root"]
        self.record_path.unlink()
        self.fake.file(
            "var/lib/pinka/kept-accounts.json",
            json.dumps(
                {"schema_version": 1, "lab_root": "/srv/pinka", "lab_root_identity": identity}
            ),
            0o600,
        )
        self.assertEqual(self.refusal(), "")
        self.mounted(False)
        self.assertIn("/srv/pinka is no mount point now", self.refusal())

    def test_every_directory_on_the_way_and_every_link_count_only_while_roots_alone(
        self,
    ) -> None:
        lab = self.fake.root / "data/lab"
        FakeHost.parents(lab)
        (self.fake.root / "srv/pinka").rename(lab)
        self.fake.link("srv/pinka", "/data/lab")
        self.identity(real="/data/lab", mount_point=False)
        self.mounted(False)
        self.assertEqual(self.refusal(), "")
        loose = "is not root's alone (root's and writable by neither group nor others)"
        for where in ("srv", "data"):  # holding the link; on the way to its target
            (self.fake.root / where).chmod(0o775)
            self.assertIn(f"/{where}, on the way to /srv/pinka, {loose}", self.refusal())
            (self.fake.root / where).chmod(0o755)
        (self.fake.root / "srv").chmod(0o775)
        # Also when a --purge-data run again finishes an interrupted one: the deletion would
        # follow the link.
        self.identity(real="/data/lab", mount_point=False, purging=True)
        self.assertIn(f"/srv, on the way to /srv/pinka, {loose}", self.refusal(purge_data=True))
        (self.fake.root / "srv").chmod(0o755)
        self.assertEqual(self.refusal(purge_data=True), "")

    def test_a_directory_on_the_way_without_a_link_counts_too(self) -> None:
        self.assertEqual(self.refusal(), "")
        (self.fake.root / "srv").chmod(0o757)
        self.assertIn(
            "/srv, on the way to /srv/pinka, is not root's alone (root's and writable by neither "
            "group nor others)",
            self.refusal(),
        )

    def test_a_record_without_an_identity_checks_nothing(self) -> None:
        data = json.loads(self.record_path.read_text())
        del data["lab_root"]
        self.record_path.write_text(json.dumps(data))
        self.mounted(False)
        self.assertEqual(self.refusal(), "")

    def test_the_kept_note_carries_the_identity_and_the_kept_lab_roots(self) -> None:
        (self.fake.root / "srv/old").mkdir()
        data = json.loads(self.record_path.read_text())
        data["kept_lab_roots"] = [{"path": "/srv/old", "identity": None, "uids": [900], "gids": []}]
        self.record_path.write_text(json.dumps(data))
        plan = plan_of(self.fake)
        entries = named(plan, "kept_accounts")[mod.NAMES["kept_accounts"]]["entries"]
        self.assertEqual(entries["lab_root_identity"]["id"], self.ID)
        self.assertEqual(entries["kept_lab_roots"], data["kept_lab_roots"])
        data_items = named(plan, "data")
        self.assertEqual(data_items["/srv/old"]["action"], "keep")
        self.assertIn("--purge-data removes it", data_items["/srv/old"]["reason"])
        purged = named(plan_of(self.fake, purge_data=True), "data")
        self.assertEqual(purged["/srv/old"]["action"], "remove")
        self.assertEqual(named(plan_of(self.fake, purge_data=True), "kept_accounts"), {})

    def test_a_marker_changed_after_the_plan_stops_the_lock(self) -> None:
        p = params(self.fake)
        mod.run_module(p, run=self.fake.run)
        self.fake.file(
            "srv/pinka/" + mod.LAB_ROOT_MARKER,
            json.dumps({"schema_version": 1, "id": "e" * 32}),
            0o600,
        )
        before = (self.fake.root / "srv/pinka").stat().st_mode
        result = mod.run_module({**p, "state": "apply", "phase": "accounts"}, run=self.fake.run)
        lock = {r["name"]: r for r in result["results"] if r["kind"] == "lab_root"}["/srv/pinka"]
        self.assertEqual(lock["result"], "kept")
        self.assertIn("its marker .pinka-lab-root is another lab's now", lock["reason"])
        self.assertEqual((self.fake.root / "srv/pinka").stat().st_mode, before)
