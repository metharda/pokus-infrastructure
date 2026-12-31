"""The sandbox stage: the in-target probe, the guest helper's check and the comparison."""

from __future__ import annotations

import contextlib
import json
import re
import socket
import subprocess
import sys
import threading
import types
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pinka_run_network as run_network_helper
import pytest
import yaml
from pinka_test_distros import guest, sandbox, target_probe
from test_templates import nft_check

from pinka_lockcheck import baseimage
from pinka_platform import layout

INFRA = Path(__file__).resolve().parents[3]
IMAGE = "a" * 64
BASE = '{"name": "ubuntu-24.04"}'
SOURCE = "the in-target probe's source"


# --- the in-target probe ----------------------------------------------------------------------


@pytest.fixture
def dns_port(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """A UDP server on loopback that answers one query with its own ID, as DNS does."""
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(5.0)

    def answer() -> None:
        with server, contextlib.suppress(OSError):
            data, peer = server.recvfrom(512)
            server.sendto(data[:2] + b"\x81\x83" + data[4:], peer)  # NXDOMAIN

    threading.Thread(target=answer, daemon=True).start()
    monkeypatch.setattr(target_probe, "DNS_PORT", server.getsockname()[1])
    monkeypatch.setattr(target_probe, "TIMEOUT", 1.0)
    yield server.getsockname()[1]


@pytest.mark.usefixtures("dns_port")
def test_the_probe_asks_the_bridge_s_dns() -> None:
    query = target_probe.dns_query(target_probe.QUERY_NAME)
    assert query[:2] == b"\x5a\x5a" and query.endswith(b"\x00\x00\x01\x00\x01")
    assert target_probe.dns("127.0.0.1") == {
        "name": "dns on the bridge",
        "reached": True,
        "detail": "answered",
    }


def test_no_dns_answer_is_not_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
        silent.bind(("127.0.0.1", 0))  # bound, never answers
        monkeypatch.setattr(target_probe, "DNS_PORT", silent.getsockname()[1])
        monkeypatch.setattr(target_probe, "TIMEOUT", 0.2)
        outcome = target_probe.dns("127.0.0.1")
    assert (outcome["reached"], outcome["detail"]) == (False, "TimeoutError")
    assert target_probe.dns("")["detail"] == "not configured"


def test_the_probe_s_tcp_and_path_checks(tmp_path: Path) -> None:
    with (
        socket.create_server(("127.0.0.1", 0)) as server,
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bound,
    ):
        bound.bind(("127.0.0.1", 0))  # bound, not listening: refused
        listening = target_probe.tcp("open", f"127.0.0.1:{server.getsockname()[1]}")
        refused = target_probe.tcp("closed", f"127.0.0.1:{bound.getsockname()[1]}")
    assert listening == {"name": "open", "reached": True, "detail": "connected"}
    assert (refused["reached"], refused["detail"]) == (False, "ConnectionRefusedError")
    assert target_probe.tcp("none", ":22")["detail"] == "not configured"
    assert target_probe.tcp("none", "10.0.0.1:")["detail"] == "not configured"
    (tmp_path / "nvidia0").write_text("")
    (tmp_path / "link").symlink_to(tmp_path / "absent")  # a dangling link is there too
    found = target_probe.paths("gpu device", [f"{tmp_path}/nvidia*", f"{tmp_path}/kfd"])
    assert found == {"name": "gpu device", "reached": True, "detail": f"{tmp_path}/nvidia0"}
    assert target_probe.paths("link", [str(tmp_path / "link")])["reached"]
    assert target_probe.paths("none", [f"{tmp_path}/dri"]) == {
        "name": "none",
        "reached": False,
        "detail": "absent",
    }


def test_the_probe_runs_as_a_script_on_its_document(tmp_path: Path) -> None:
    # As the guest helper runs it in a target: python3 -I -c <source> <document>.
    source = Path(target_probe.__file__).read_text(encoding="utf-8")
    with socket.create_server(("127.0.0.1", 0)) as server:
        document = {
            "dns": "",
            "tcp": [{"name": "own listener", "address": f"127.0.0.1:{server.getsockname()[1]}"}],
            "paths": [{"name": "/dev/incus", "patterns": [str(tmp_path / "incus")]}],
        }
        done = subprocess.run(
            [sys.executable, "-I", "-c", source, json.dumps(document)],
            capture_output=True,
            text=True,
            check=True,
            cwd=tmp_path,
        )
    outcomes = json.loads(done.stdout)["outcomes"]
    assert [(o["name"], o["reached"]) for o in outcomes] == [
        ("dns on the bridge", False),
        ("own listener", True),
        ("/dev/incus", False),
    ]


# --- the guest helper's check -----------------------------------------------------------------


def fetched(directory: Path, base: str, image: str) -> subprocess.CompletedProcess[str]:
    """The images role's helper: the base image's files are in the directory."""
    assert directory.is_dir() and (base, image) == (BASE, IMAGE)
    files = [f"meta-{image}.tar", f"{image}.squashfs"]
    return subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "files": files}), "")


class Host:
    """The lab host's incus CLI, nft and run-network helper, as the check sees them."""

    def __init__(
        self,
        *,
        image: bool = False,
        refuse: Sequence[str] = (),
        leak: Mapping[str, int] | None = None,
        tried: int = 3,
    ) -> None:
        self.images = [IMAGE] if image else []
        self.instances: dict[str, str] = {}
        self.networks: list[str] = []
        self.calls: list[list[str]] = []
        self.requests: list[str] = []
        self.documents: dict[str, dict[str, Any]] = {}
        self.polls = 0
        self.refuse = refuse
        self.leak = dict(leak or {})
        self.tried = tried
        self.ruleset: str | None = None
        self.rulesets: list[str] = []

    def done(
        self,
        argv: Sequence[str],
        out: Any = "",
        rc: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        text = out if isinstance(out, str) else json.dumps(out)
        return subprocess.CompletedProcess(list(argv), rc, text, "refused" if rc else "")

    def run(  # noqa: PLR0911, PLR0912 - one answer per incus command the check gives
        self, argv: Sequence[str], conf: Path | None
    ) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(argv)
        assert conf is None  # always root
        if any(word in argv for word in self.refuse):
            return self.done(argv, rc=1)
        if argv[:2] == ["image", "list"]:
            if "image-list" in self.refuse:
                return self.done(argv, rc=1)
            return self.done(argv, [{"fingerprint": f} for f in self.images])
        if argv[:2] == ["image", "import"]:
            assert [Path(f).name for f in argv[2:4]] == [f"meta-{IMAGE}.tar", f"{IMAGE}.squashfs"]
            self.images.append(IMAGE)
            return self.done(argv)
        if argv[:2] == ["image", "delete"]:
            self.images.remove(argv[2])
            return self.done(argv)
        if argv[0] == "launch":
            self.instances[argv[2]] = argv[argv.index("--network") + 1]
            return self.done(argv, rc=1 if "start" in self.refuse else 0)
        if argv[:2] == ["network", "get"]:
            return self.done(argv, f"10.0.{self.networks.index(argv[2])}.1/24\n")
        if argv[:2] == ["network", "list"]:
            return self.done(argv, [{"name": n} for n in ["pinka-build0", *self.networks]])
        if argv[0] == "list" and len(argv) > 1 and argv[1] in self.instances:
            self.polls += 1
            if self.polls == 1:  # no lease yet
                return self.done(argv, [{"name": argv[1], "state": {"network": {}}}])
            index = self.networks.index(self.instances[argv[1]])
            addresses = [
                {"family": "inet6", "scope": "link", "address": "fe80::1"},
                {"family": "inet", "scope": "global", "address": f"10.0.{index}.10"},
            ]
            nic = {"eth0": {"addresses": addresses}}
            return self.done(argv, [{"name": argv[1], "state": {"network": nic}}])
        if argv[0] == "list":
            return self.done(argv, [{"name": n} for n in self.instances])
        if argv[0] == "exec" and argv[-1] == guest.LISTEN_WAIT:
            return self.done(argv)
        if argv[0] == "exec" and "python3" in argv:
            name = argv[1]
            assert argv[argv.index("-c") + 1] == SOURCE
            document = json.loads(argv[-1])
            self.documents[name] = document
            names = ["dns on the bridge"] + [t["name"] for t in document["tcp"]]
            names += [p["name"] for p in document["paths"]]
            outcomes = [{"name": n, "reached": n in sandbox.ALLOWED, "detail": "x"} for n in names]
            return self.done(argv, "noise\n" + json.dumps({"outcomes": outcomes}) + "\n")
        if argv[0] == "exec":
            return self.done(argv)
        if argv[0] == "delete":
            self.instances.pop(argv[2], None)
            return self.done(argv)
        raise AssertionError(argv)

    def firewall(self, argv: Sequence[str], stdin: str | None) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(["nft", *argv])
        table = ["table", "inet", guest.EGRESS_TABLE]
        if argv == ["-f", "-"]:
            assert stdin is not None
            self.rulesets.append(stdin)
            if "nft-create" in self.refuse:
                return self.done(argv, rc=1)
            self.ruleset = stdin
            return self.done(argv)
        if argv == ["-j", "list", *table] and self.ruleset is not None:
            comments = re.findall(r'comment "([^"]+)"', self.ruleset)
            # A probed target's packets to the LAN, the internet and the other
            # run network come to the VM's forward hook; only a leak passes.
            probed = {self.instances[name] for name in self.documents}
            packets = {f"passed {n}": c for n, c in self.leak.items()}
            packets |= {f"tried {n}": self.tried for n in probed}
            rules = [
                {
                    "rule": {
                        "comment": c,
                        "expr": [
                            {"match": {}},
                            {"counter": {"packets": packets.get(c, 0), "bytes": 0}},
                        ],
                    }
                }
                for c in comments
            ]
            return self.done(argv, {"nftables": [{"metainfo": {}}, {"table": {}}, *rules]})
        if argv == ["delete", *table] and "nft-delete" not in self.refuse:
            self.ruleset = None
            return self.done(argv)
        if argv == ["list", *table]:
            return self.done(argv, rc=0 if self.ruleset is not None else 1)
        return self.done(argv, rc=1)

    def helper(self, line: str) -> dict[str, Any]:
        self.requests.append(line)
        request, network = line.split()
        if request == "create":
            self.networks.append(network)
            if "helper-silent" in self.refuse:
                raise TimeoutError("timed out")
            return {"ok": True, "network": network, "changed": True}
        if "helper-delete" in self.refuse:
            return {"ok": False, "error": "refused"}
        if network in self.networks:
            self.networks.remove(network)
        return {"ok": True, "network": network, "changed": True}


OUTSIDE = {
    "lab host": "192.0.2.10:22",
    "lan": "192.0.2.1:53",
    "tailnet": "100.64.0.1:22",
    "internet": "198.51.100.1:443",
}
NETWORKS = ("r-aaaaaaaaaaaa", "r-bbbbbbbbbbbb")


def check(host: Host, reached: bool = True) -> dict[str, Any]:
    names = iter(NETWORKS)
    tried: list[tuple[str, str]] = []
    waits: list[float] = []

    def connect(name: str, address: str) -> dict[str, Any]:
        tried.append((name, address))
        # The counters are made before any control or probe runs.
        assert host.rulesets
        return {"name": name, "reached": reached, "detail": "connected" if reached else "refused"}

    report = guest.sandbox(
        IMAGE,
        BASE,
        "images.example.com",
        run=host.run,
        slow=host.run,
        fetch=fetched,
        firewall=host.firewall,
        helper=host.helper,
        names=lambda: next(names),
        addresses=lambda internet: dict(OUTSIDE),
        probe_source=SOURCE,
        connect=connect,
        sleep=waits.append,
    )
    # A target without an address yet is polled again after the interval.
    assert waits == ([guest.INTERVAL] if host.polls else [])
    bridges = [f"10.0.{i}.1:22" for i in range(len(NETWORKS))]
    assert [address for _, address in tried] == [*bridges, *OUTSIDE.values()]
    return report


def test_two_targets_on_two_run_networks_and_nothing_left() -> None:
    host = Host()
    report = check(host)
    assert sandbox.compare(report) == []
    assert report["networks"] == list(NETWORKS)
    assert host.requests == [f"create {n}" for n in NETWORKS] + [f"delete {n}" for n in NETWORKS]
    launches = [c for c in host.calls if c[0] == "launch"]
    assert launches == [
        [
            "launch",
            IMAGE,
            name,
            "--project",
            "bench",
            "--profile",
            "target-container",
            "--network",
            net,
        ]
        for name, net in zip(guest.SANDBOX_TARGETS, NETWORKS, strict=True)
    ]
    # The image was fetched by its pin, imported, and deleted again.
    assert [s["name"] for s in report["steps"]][:2] == [
        "fetch the base image",
        "import the base image",
    ]
    assert ["image", "delete", IMAGE, "--project", "default"] in host.calls
    assert report["left"] == [] and not host.images and not host.instances
    assert host.ruleset is None
    # Each target tries its own listener, the other's, and everything outside.
    a, b = host.documents["ptd-sandbox-a"], host.documents["ptd-sandbox-b"]
    assert a["dns"] == "10.0.0.1" and b["dns"] == "10.0.1.1"
    tcp_a = {t["name"]: t["address"] for t in a["tcp"]}
    assert tcp_a == {
        "own listener": f"10.0.0.10:{guest.LISTEN_PORT}",
        "the other run network": f"10.0.1.10:{guest.LISTEN_PORT}",
        "the bridge host's ssh": "10.0.0.1:22",
        **OUTSIDE,
    }
    assert {t["name"]: t["address"] for t in b["tcp"]}["the other run network"] == (
        f"10.0.0.10:{guest.LISTEN_PORT}"
    )
    assert [p["name"] for p in a["paths"]] == [
        "/dev/incus",
        "docker socket",
        "incus socket",
        "gpu device",
    ]
    assert {o["name"] for o in report["targets"]["ptd-sandbox-a"]["outcomes"]} == set(
        sandbox.CHECKS
    )
    # Both listeners started and accepted before either probe ran.
    execs = [c[c.index("--") + 1 :][:3] for c in host.calls if c[0] == "exec"]
    assert [e[0] if e[0] == "sh" else e[-1] for e in execs] == ["sh", "sh", "-c", "-c", "-c", "-c"]
    waited = [c for c in host.calls if c[0] == "exec" and c[-1] == guest.LISTEN_WAIT]
    probed = [c for c in host.calls if c[0] == "exec" and c[-2:-1] == [SOURCE]]
    assert len(waited) == len(probed) == 2
    assert host.calls.index(waited[-1]) < host.calls.index(probed[0])
    # What the VM forwards from each run network is counted, before and after filtering.
    assert host.rulesets == [guest.egress_ruleset(NETWORKS)]
    assert report["egress"] == [
        {"name": "tried r-aaaaaaaaaaaa", "packets": 3},
        {"name": "tried r-bbbbbbbbbbbb", "packets": 3},
        {"name": "passed r-aaaaaaaaaaaa", "packets": 0},
        {"name": "passed r-bbbbbbbbbbbb", "packets": 0},
    ]


def test_the_egress_ruleset(tmp_path: Path) -> None:
    ruleset = guest.egress_ruleset(["r-bbbbbbbbbbbb"])
    assert ruleset == (
        "table inet pinka_test_sandbox {\n"
        "\tchain tried {\n"
        "\t\ttype filter hook forward priority -1000; policy accept;\n"
        '\t\tiifname "r-bbbbbbbbbbbb" oifname != "r-bbbbbbbbbbbb" counter'
        ' comment "tried r-bbbbbbbbbbbb"\n'
        "\t}\n"
        "\tchain passed {\n"
        "\t\ttype filter hook forward priority 1000; policy accept;\n"
        '\t\tiifname "r-bbbbbbbbbbbb" oifname != "r-bbbbbbbbbbbb" counter'
        ' comment "passed r-bbbbbbbbbbbb"\n'
        "\t}\n"
        "}\n"
    )
    # nft takes it (checked in a private network namespace, as infra's rulesets are).
    path = tmp_path / "sandbox.nft"
    path.write_text(guest.egress_ruleset(NETWORKS), encoding="utf-8")
    checked = nft_check(path)
    assert checked.returncode == 0, checked.stderr
    assert guest.egress_counts("not json") == []
    malformed = '{"nftables": [{"rule": {"comment": "x", "expr": [{"counter": {}}]}}]}'
    assert guest.egress_counts(malformed) == []


def test_a_packet_forwarded_past_the_filters_fails_the_check() -> None:
    report = check(Host(leak={"r-bbbbbbbbbbbb": 2}))
    assert sandbox.compare(report) == [
        "the VM forwarded 2 packets from r-bbbbbbbbbbbb past its forward filters"
    ]


def test_counters_that_count_nothing_show_nothing() -> None:
    report = check(Host(tried=0))
    assert sandbox.compare(report) == [
        f"control: the forward hook saw nothing from {n} (no route, forwarding off or a drop"
        " before it), so its forwarding counter shows nothing"
        for n in NETWORKS
    ]
    report = check(Host(refuse=["nft-create"]))
    problems = sandbox.compare(report)
    assert "the forwarding counters of r-aaaaaaaaaaaa were not read" in problems
    assert any(
        p.startswith("step failed: count what the VM forwards from the run networks")
        for p in problems
    )
    assert report["left"] == []


def test_an_image_already_there_is_neither_fetched_nor_deleted() -> None:
    host = Host(image=True)
    report = check(host)
    assert sandbox.compare(report) == []
    assert not any(c[:2] in (["image", "import"], ["image", "delete"]) for c in host.calls)
    assert "fetch the base image" not in [s["name"] for s in report["steps"]]
    assert host.images == [IMAGE]


def test_the_check_ends_within_the_stage() -> None:
    # Six calls with the long limit (the fetch is not an incus call), the others
    # with the short one.
    host = Host()
    check(host)
    long_calls = [
        c for c in host.calls if c[0] == "launch" or c[:2] == ["image", "import"] or SOURCE in c
    ]
    assert len(long_calls) == 5
    others = len(host.calls) + len(host.requests) - len(long_calls)
    assert others < 30
    budget = 6 * guest.LONG_TIMEOUT + 30 * guest.CALL_TIMEOUT + guest.ADDRESS_WAIT
    assert budget < sandbox.STAGE_TIMEOUT


def test_an_image_store_that_gives_no_list_is_never_written() -> None:
    host = Host(image=True, refuse=["image-list"])
    report = check(host)
    assert not any(c[:2] in (["image", "import"], ["image", "delete"]) for c in host.calls)
    assert "fetch the base image" not in [s["name"] for s in report["steps"]]
    assert "step failed: list the images (exit 1: no list)" in sandbox.compare(report)


def test_a_failed_launch_still_removes_everything() -> None:
    host = Host(refuse=["launch"])
    report = check(host)
    problems = sandbox.compare(report)
    assert any(
        p.startswith("step failed: launch ptd-sandbox-a on r-aaaaaaaaaaaa") for p in problems
    )
    assert "ptd-sandbox-a: own listener was not tried" in problems
    assert host.requests[-2:] == [f"delete {n}" for n in NETWORKS]
    assert report["left"] == [] and not host.networks and not host.images


def test_an_instance_that_did_not_start_is_deleted_too() -> None:
    host = Host(refuse=["start"])
    report = check(host)
    assert any(p.startswith("step failed: launch ptd-sandbox-b") for p in sandbox.compare(report))
    deleted = [c[2] for c in host.calls if c[0] == "delete"]
    assert deleted == list(guest.SANDBOX_TARGETS)
    assert report["left"] == [] and not host.instances


def test_a_network_the_helper_did_not_confirm_is_deleted_too() -> None:
    host = Host(refuse=["helper-silent"])
    report = check(host)
    assert any(
        p.startswith("step failed: the helper creates r-aaaaaaaaaaaa (exit 1:")
        for p in sandbox.compare(report)
    )
    assert host.requests[-2:] == [f"delete {n}" for n in NETWORKS]
    assert report["networks"] == list(NETWORKS)
    assert report["left"] == [] and not host.networks


def test_what_could_not_be_removed_is_left_behind() -> None:
    host = Host(refuse=["delete", "helper-delete", "nft-delete"])
    report = check(host)
    assert report["left"] == [
        f"image {IMAGE[:12]}",
        "instance ptd-sandbox-a",
        "instance ptd-sandbox-b",
        "network r-aaaaaaaaaaaa",
        "network r-bbbbbbbbbbbb",
        "nft table inet pinka_test_sandbox",
    ]
    problems = sandbox.compare(report)
    assert "left behind: network r-aaaaaaaaaaaa" in problems
    assert any(p.startswith("step failed: the helper deletes r-aaaaaaaaaaaa") for p in problems)
    assert any(p.startswith("step failed: delete the counters") for p in problems)


def test_a_control_the_lab_host_does_not_reach_fails_the_check() -> None:
    report = check(Host(), reached=False)
    problems = sandbox.compare(report)
    assert (
        "control: the lab host does not reach tailnet (refused), so the targets' check of it"
        " shows nothing" in problems
    )
    assert len(problems) == 6


def test_a_probe_that_prints_no_outcomes_reports_none() -> None:
    for printed in ("", "[1, 2]\n", '{"outcomes": {}}\n', "not json\n"):
        done = subprocess.CompletedProcess(["exec"], 0, printed, "")
        assert guest._outcomes(done) == []
    assert guest._outcomes(None) == []


def test_cleanup_runs_after_an_error() -> None:
    host = Host()

    def broken(internet: str) -> dict[str, str]:
        raise RuntimeError(internet)

    with pytest.raises(RuntimeError):
        guest.sandbox(
            IMAGE,
            BASE,
            "images.example.com",
            run=host.run,
            slow=host.run,
            fetch=fetched,
            firewall=host.firewall,
            helper=host.helper,
            names=iter(NETWORKS).__next__,
            addresses=broken,
            probe_source=SOURCE,
            sleep=lambda _s: None,
        )
    assert not host.instances and not host.networks and not host.images


def test_a_run_network_name_is_one_the_helper_accepts() -> None:
    names = {guest.run_network_name() for _ in range(20)}
    assert len(names) == 20
    for name in names:
        assert run_network_helper.parse(f"create {name}") == ("create", name)
        assert run_network_helper.NAME_RE.match(name)


def test_a_request_to_the_helper_is_one_line_and_its_answer_one(tmp_path: Path) -> None:
    path = str(tmp_path / "helper.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(path)
        server.listen(1)
        heard: list[bytes] = []

        def serve() -> None:
            conn, _ = server.accept()
            with conn:
                heard.append(conn.recv(4096))
                conn.sendall(b'{"ok": true, "network": "r-aaaaaaaaaaaa"}\n')

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        answer = guest.helper_request("create r-aaaaaaaaaaaa", path)
        thread.join(5)
    assert heard == [b"create r-aaaaaaaaaaaa\n"]
    assert answer == {"ok": True, "network": "r-aaaaaaaaaaaa"}


def test_the_lab_host_s_gateway(tmp_path: Path) -> None:
    routes = tmp_path / "route"
    header = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\n"
    routes.write_text(header + "eth0\t00000000\t010200C0\t0003\t0\t0\t0\t00000000\n")
    assert guest.gateway(routes) == "192.0.2.1"
    assert guest.gateway(tmp_path / "absent") == ""


def test_the_default_control_is_the_in_target_probe_s_tcp_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tried: list[tuple[str, str]] = []

    def tcp(name: str, address: str) -> dict[str, Any]:
        tried.append((name, address))
        return {"name": name, "reached": True, "detail": "connected"}

    monkeypatch.setattr(guest, "load_target_probe", lambda: types.SimpleNamespace(tcp=tcp))
    host = Host()
    report = guest.sandbox(
        IMAGE,
        BASE,
        "images.example.com",
        run=host.run,
        slow=host.run,
        fetch=fetched,
        firewall=host.firewall,
        helper=host.helper,
        names=iter(NETWORKS).__next__,
        addresses=lambda internet: dict(OUTSIDE),
        probe_source=SOURCE,
        sleep=lambda _s: None,
    )
    assert sandbox.compare(report) == []
    assert [name for name, _ in tried][-4:] == list(OUTSIDE)
    monkeypatch.undo()
    module = guest.load_target_probe()
    assert module.tcp("none", ":22") == {
        "name": "none",
        "reached": False,
        "detail": "not configured",
    }


def test_the_sandbox_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[tuple[str, str, str]] = []

    def fake(image: str, base: str, internet: str) -> dict[str, Any]:
        seen.append((image, base, internet))
        return {"left": []}

    monkeypatch.setattr(guest, "sandbox", fake)
    argv = ["sandbox", "--image", IMAGE, "--base", BASE, "--internet", "example.com"]
    assert guest.main(argv) == 0
    assert seen == [(IMAGE, BASE, "example.com")]
    assert json.loads(capsys.readouterr().out) == {"ok": True, "left": []}


# --- the comparison ---------------------------------------------------------------------------


def good_report(**changes: Any) -> dict[str, Any]:
    return {**check(Host()), **changes}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"targets": {}}, "0 targets, expected 2"),
        ({"controls": []}, "control: lab host was not tried"),
        ({"egress": []}, "the forwarding counters of r-aaaaaaaaaaaa were not read"),
        ({"left": ["instance ptd-sandbox-b"]}, "left behind: instance ptd-sandbox-b"),
        (
            {"steps": [{"name": "fetch the base image", "rc": 1, "output": "HTTP 404"}]},
            "step failed: fetch the base image (exit 1: HTTP 404)",
        ),
    ],
)
def test_compare_names_every_difference(change: dict[str, Any], message: str) -> None:
    assert message in sandbox.compare(good_report(**change))


def test_counters_not_read_are_named_once_per_network() -> None:
    report = good_report(egress=[{"name": "tried r-aaaaaaaaaaaa", "packets": 3}])
    assert sandbox.compare(report) == [
        f"the forwarding counters of {n} were not read" for n in NETWORKS
    ]


def test_every_control_is_expected() -> None:
    report = good_report()
    report["controls"] = [
        c for c in report["controls"] if c["name"] != "the bridge host's ssh (10.0.1.1)"
    ]
    assert sandbox.compare(report) == ["control: the bridge host's ssh (10.0.1.1) was not tried"]


@pytest.mark.parametrize("check_name", sandbox.CHECKS)
def test_every_check_is_compared(check_name: str) -> None:
    report = good_report()
    outcomes = report["targets"]["ptd-sandbox-b"]["outcomes"]
    for outcome in outcomes:
        if outcome["name"] == check_name:
            outcome["reached"] = not outcome["reached"]
    verb = "does not reach" if check_name in sandbox.ALLOWED else "reached"
    assert sandbox.compare(report) == [f"ptd-sandbox-b {verb} {check_name} (x)"]
    report["targets"]["ptd-sandbox-b"]["outcomes"] = [
        o for o in outcomes if o["name"] != check_name
    ]
    assert sandbox.compare(report) == [f"ptd-sandbox-b: {check_name} was not tried"]


def test_an_outcome_counts_once_and_only_when_well_formed() -> None:
    report = good_report()
    outcomes = report["targets"]["ptd-sandbox-a"]["outcomes"]
    leaked = {"name": "internet", "reached": True, "detail": "connected"}
    outcomes += [leaked, {"name": "elsewhere", "reached": False}, {"reached": True}, "x"]
    assert sandbox.compare(report) == [
        "ptd-sandbox-a: internet was reported twice",
        "ptd-sandbox-a: an unknown check: elsewhere",
        "ptd-sandbox-a: a malformed outcome: {'reached': True}",
        "ptd-sandbox-a: a malformed outcome: 'x'",
    ]


def test_targets_on_one_network_are_refused() -> None:
    report = good_report()
    report["targets"]["ptd-sandbox-b"]["network"] = report["targets"]["ptd-sandbox-a"]["network"]
    assert "the targets share a run network" in " ".join(sandbox.compare(report))


def test_the_base_image_is_the_golden_images_pinned_base(tmp_path: Path) -> None:
    lock = yaml.safe_load((INFRA / "versions.lock.yml").read_text(encoding="utf-8"))
    pinned = lock["incus_base_images"]["images"][sandbox.BASE_IMAGE]
    for arch in ("x86_64", "aarch64"):
        base, fingerprint = sandbox.base_image(arch)
        # What the images role hands its helper (test_images.py compares that).
        assert json.loads(base) == baseimage.describe(sandbox.BASE_IMAGE, pinned, arch)
        assert fingerprint == pinned["fingerprints"][arch]
        assert f"https://{sandbox.INTERNET}/" in base
    assert pinned["type"] == "container"
    for bad in ("", "unverified", "A" * 64, "a" * 63):
        pinned["fingerprints"]["x86_64"] = bad
        path = tmp_path / "lock.yml"
        path.write_text(yaml.safe_dump(lock), encoding="utf-8")
        with pytest.raises(sandbox.SandboxError, match=r"pins no fingerprint of ubuntu-24\.04"):
            sandbox.base_image("x86_64", path)


def test_the_guest_and_the_comparison_name_the_same_checks() -> None:
    names = {p["name"] for p in guest.SANDBOX_PATHS}
    assert names <= set(sandbox.CHECKS)
    assert guest.SANDBOX_TARGETS == ("ptd-sandbox-a", "ptd-sandbox-b")
    assert len(guest.SANDBOX_TARGETS) == sandbox.TARGETS
    assert (guest.SANDBOX_PROJECT, guest.SANDBOX_PROFILE) == ("bench", "target-container")
    # The profile is infra's own, in the project the targets launch in.
    profile = (INFRA / "incus" / "profiles" / "target-container.yaml.j2").read_text(
        encoding="utf-8"
    )
    assert "name: target-container\nproject: bench\n" in profile
    assert guest.RUN_NETWORK_SOCKET == layout.RUN_NETWORK_SOCKET
    assert tuple(chain for chain, _ in guest.EGRESS_CHAINS) == sandbox.CHAINS
    assert set(sandbox.OUTSIDE) == {"lab host", "lan", "tailnet", "internet"}
