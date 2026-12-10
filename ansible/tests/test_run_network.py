"""The run-network helper against a fake Incus.

Create and delete with the fixed settings; refusal of another name, request,
setting or peer; the operation log; reconcile removing an orphaned network;
and doctor's reading of the log the helper writes.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import io
import json
import os
import socket
from pathlib import Path
from typing import Any, TextIO, cast

import pinka_run_network as helper
import pytest
import yaml
from pinka_lab import checks

from ansible_testlib import GROUP_VARS, ROLES, ansible_vars, render_template

CONTROLLER = 4242
NOW = dt.datetime(2026, 5, 1, 12, 0, 0, tzinfo=dt.UTC)
NAME = "r-abcdefgh1234"
SUBNET = "10.20.30.1/24"


class FakeIncus:
    """The parts of the Incus API the helper uses."""

    def __init__(self) -> None:
        self.networks: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, method: str, path: str, body: Any) -> Any:
        self.calls.append((method, path, body))
        if path.startswith("/1.0/networks/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.networks:
                raise helper.IncusError("Network not found", 404)
            if method == "GET":
                return self.networks[name]
            if method == "DELETE":
                del self.networks[name]
                return None
        if (method, path) == ("POST", "/1.0/networks"):
            # As Incus 6.0.7 stores it (driver_bridge.go FillConfig): "auto"
            # becomes the subnet it picked; no key is added to these settings.
            config = dict(body["config"])
            if config.get("ipv4.address") == "auto":
                config["ipv4.address"] = SUBNET
            self.networks[body["name"]] = {**body, "config": config, "managed": True}
            return None
        if (method, path) == ("GET", "/1.0/networks?recursion=1"):
            return list(self.networks.values())
        raise AssertionError(f"unexpected call {method} {path}")


@pytest.fixture
def settings(tmp_path: Path) -> helper.Settings:
    return helper.Settings(log=tmp_path / "run-networks" / "operations.jsonl")


def test_the_incus_socket_is_the_one_incus_s_client_would_use(tmp_path: Path) -> None:
    # /run/incus/unix.socket where the package listens there (Fedora's,
    # openSUSE's), else /var/lib/incus/unix.socket, which need not exist yet.
    run, var = tmp_path / "run.socket", tmp_path / "var.socket"
    assert helper.incus_socket((run, var)) == var
    run.symlink_to(tmp_path / "absent")  # a dangling link counts, as Incus's Lstat
    assert helper.incus_socket((run, var)) == run
    assert (
        Path("/run/incus/unix.socket"),
        Path("/var/lib/incus/unix.socket"),
    ) == helper.INCUS_SOCKETS


def test_the_settings_take_the_incus_socket_when_made(monkeypatch: pytest.MonkeyPatch) -> None:
    chosen = Path("/chosen/unix.socket")
    monkeypatch.setattr(helper, "incus_socket", lambda: chosen)
    assert helper.Settings().incus_socket == chosen


def serve(
    settings: helper.Settings, incus: FakeIncus, line: str, uid: int = CONTROLLER
) -> tuple[int, dict[str, Any], str]:
    out, journal = io.StringIO(), io.StringIO()
    code = helper.serve(
        settings,
        io.StringIO(line),
        out,
        uid=uid,
        allowed_uid=CONTROLLER,
        query=incus,
        journal=journal,
        now=lambda: NOW,
    )
    return code, json.loads(out.getvalue()), journal.getvalue()


def log(settings: helper.Settings) -> list[dict[str, Any]]:
    return [json.loads(line) for line in settings.log.read_text().splitlines()]


def test_create_uses_the_fixed_settings(settings: helper.Settings) -> None:
    incus = FakeIncus()
    code, answer, journal = serve(settings, incus, f"create {NAME}\n")
    assert (code, answer) == (0, {"ok": True, "network": NAME, "changed": True})
    posted = next(body for method, path, body in incus.calls if method == "POST")
    assert posted["type"] == "bridge"
    assert posted["config"] == {
        "ipv4.address": "auto",
        "ipv4.nat": "false",
        "ipv6.address": "none",
        "security.acls": "pinka-run-default",
    }
    assert log(settings) == [
        {
            "at": "2026-05-01T12:00:00Z",
            "network": NAME,
            "outcome": "created",
            "peer": helper._peer_name(CONTROLLER),
            "peer_uid": CONTROLLER,
            "request": "create",
        }
    ]
    assert journal.startswith("pinka-run-network: {")
    assert settings.log.stat().st_mode & 0o777 == 0o600


def test_create_twice_changes_nothing(settings: helper.Settings) -> None:
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")
    code, answer, _ = serve(settings, incus, f"create {NAME}\n")
    assert (code, answer["changed"]) == (0, False)
    assert log(settings)[-1]["outcome"] == "exists"


@pytest.mark.parametrize(
    "config",
    [
        # Exactly the fixed settings, as Incus lists them.
        {**helper.NETWORK_CONFIG, "ipv4.address": SUBNET},
        # Extra settings the controller could set on a bridge it made itself.
        {**helper.NETWORK_CONFIG, "ipv4.address": SUBNET, "ipv4.nat": "true"},
        {
            **helper.NETWORK_CONFIG,
            "ipv4.address": SUBNET,
            "security.acls.default.egress.action": "allow",
        },
    ],
)
def test_a_network_the_helper_did_not_create_is_refused(
    settings: helper.Settings, config: dict[str, str]
) -> None:
    # The controller's restricted certificate can create a bridge of any name
    # and settings in the default project: the helper never answers for one
    # its own log does not show it created, and logs the refusal.
    incus = FakeIncus()
    incus.networks[NAME] = {"name": NAME, "type": "bridge", "config": config, "managed": True}
    code, answer, _ = serve(settings, incus, f"create {NAME}\n")
    assert code == 1
    assert answer == {
        "ok": False,
        "error": f"{NAME} exists, and this helper's log does not show it created it",
    }
    assert log(settings)[-1]["outcome"] == "refused"
    assert checks.recorded_run_networks(settings.log.read_text().splitlines()) == set()
    # Nor one it created and deleted, that something else created again.
    other = "r-zzzzzzzzzzzz"
    serve(settings, incus, f"create {other}\n")
    serve(settings, incus, f"delete {other}\n")
    incus.networks[other] = {"name": other, "type": "bridge", "config": config, "managed": True}
    code, answer, _ = serve(settings, incus, f"create {other}\n")
    assert code == 1
    assert "log does not show it created it" in answer["error"]
    assert log(settings)[-1]["outcome"] == "refused"
    assert checks.recorded_run_networks(settings.log.read_text().splitlines()) == set()


@pytest.mark.parametrize(
    "change",
    [
        {"ipv4.nat": "true"},
        {"bridge.external_interfaces": "eth0"},
        {"security.acls.default.egress.action": "allow"},
        {"ipv4.routes": "198.51.100.0/24"},
        {"raw.dnsmasq": "dhcp-option=3"},
        {"ipv4.address": "10.20.30.1"},
        {"ipv4.address": "fd00::1/64"},
        {"ipv4.address": "auto"},
        {"ipv4.address": "none"},
        {"ipv6.address": "fd00::1/64"},
        {"security.acls": "other"},
    ],
)
def test_the_helpers_network_with_other_settings_is_refused(
    settings: helper.Settings, change: dict[str, str]
) -> None:
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")
    incus.networks[NAME]["config"].update(change)
    code, answer, _ = serve(settings, incus, f"create {NAME}\n")
    assert code == 1
    assert answer == {"ok": False, "error": f"{NAME} exists with other settings"}
    assert log(settings)[-1]["outcome"] == "refused"
    # Doctor reports the same network.
    assert checks._run_settings_problem(incus.networks[NAME]) is not None
    # A missing key is another setting too.
    for key in helper.NETWORK_CONFIG:
        config = {**helper.NETWORK_CONFIG, "ipv4.address": SUBNET}
        del config[key]
        incus.networks[NAME]["config"] = config
        code, answer, _ = serve(settings, incus, f"create {NAME}\n")
        assert (code, answer["error"]) == (1, f"{NAME} exists with other settings"), key
        assert checks._run_settings_problem(incus.networks[NAME]) == f"{key} missing"


def test_each_request_holds_the_log_locked(
    settings: helper.Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No other request can take the log, even shared, during any Incus call
    # or while any entry is written, and the lock is free after each request.
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")
    held: list[bool] = []

    def locked(kind: int) -> bool:
        # Whether another open file cannot take the lock of this kind now.
        with settings.log.open("rb") as other:
            try:
                fcntl.flock(other, kind | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(other, fcntl.LOCK_UN)
            return False

    def query(method: str, path: str, body: Any) -> Any:
        # Exclusive: not even a shared lock can be taken while a request runs.
        held.append(locked(fcntl.LOCK_SH) and locked(fcntl.LOCK_EX))
        return incus(method, path, body)

    def recording(log: Any, entry: Any, journal: Any) -> None:
        held.append(locked(fcntl.LOCK_SH))
        real_record(log, entry, journal)

    real_record = helper.record
    monkeypatch.setattr(helper, "record", recording)
    answers = []
    for line in (f"create {NAME}\n", f"delete {NAME}\n", f"create {NAME}\n"):
        out = io.StringIO()
        helper.serve(
            settings,
            io.StringIO(line),
            out,
            uid=CONTROLLER,
            allowed_uid=CONTROLLER,
            query=query,
            journal=io.StringIO(),
            now=lambda: NOW,
        )
        answers.append(json.loads(out.getvalue())["changed"])
        assert not locked(fcntl.LOCK_EX)  # released after each request
    assert answers == [False, True, True]
    assert [e["outcome"] for e in log(settings)] == [
        "created",
        "exists",
        "deleting",
        "deleted",
        "created",
    ]
    assert held and all(held)


def test_an_exists_answer_never_makes_a_network_the_helpers() -> None:
    # Only a creation counts: an "exists" entry after a deletion (or with no
    # creation before it) leaves the network unowned, for both sides.
    lines = [
        json.dumps({"network": "r-eeeeeeeeeeee", "outcome": "created"}),
        json.dumps({"network": "r-eeeeeeeeeeee", "outcome": "deleted"}),
        json.dumps({"network": "r-eeeeeeeeeeee", "outcome": "exists"}),
        json.dumps({"network": "r-ffffffffffff", "outcome": "exists"}),
        json.dumps({"network": "r-gggggggggggg", "outcome": "created"}),
        json.dumps({"network": "r-gggggggggggg", "outcome": "exists"}),
    ]
    assert helper.owned_networks(lines) == {"r-gggggggggggg"}
    assert checks.recorded_run_networks(lines) == {"r-gggggggggggg"}


def test_a_damaged_log_refuses_every_creation(settings: helper.Settings) -> None:
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")
    with settings.log.open("ab") as damaged:
        damaged.write(b"\xff\xfe\n")
    code, answer, journal = serve(settings, incus, f"create {NAME}\n")
    assert (code, answer["error"]) == (1, "the operation log is damaged (not UTF-8)")
    assert settings.log.read_bytes().splitlines()[-1].startswith(b"{")
    assert '"outcome": "refused"' in journal
    assert json.loads(settings.log.read_bytes().splitlines()[-1])["outcome"] == "refused"
    # Nor is an absent network created while the log is damaged.
    other = "r-yyyyyyyyyyyy"
    calls = len(incus.calls)
    assert serve(settings, incus, f"create {other}\n")[0] == 1
    assert other not in incus.networks
    assert all(method != "POST" for method, _, _ in incus.calls[calls:])


def test_a_log_that_cannot_be_opened_fails_and_is_journalled(settings: helper.Settings) -> None:
    settings.log.mkdir(parents=True)  # a directory where the log belongs
    incus = FakeIncus()
    code, answer, journal = serve(settings, incus, f"create {NAME}\n")
    assert code == 1
    assert answer["error"].startswith("cannot write the operation log:")
    assert journal.startswith("pinka-run-network: {") and '"outcome": "failed"' in journal
    assert incus.calls == []  # nothing changed without a log


def test_the_deleting_entry_is_synced_before_incus_deletes(
    settings: helper.Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")
    order: list[str] = []
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        real_fsync(fd)
        assert Path(f"/proc/self/fd/{fd}").resolve() == settings.log.resolve()
        last = settings.log.read_text().splitlines()[-1]
        order.append(f"synced {json.loads(last)['outcome']}")

    def query(method: str, path: str, body: Any) -> Any:
        order.append(method)
        return incus(method, path, body)

    monkeypatch.setattr(os, "fsync", fsync)
    out = io.StringIO()
    helper.serve(
        settings,
        io.StringIO(f"delete {NAME}\n"),
        out,
        uid=CONTROLLER,
        allowed_uid=CONTROLLER,
        query=query,
        journal=io.StringIO(),
        now=lambda: NOW,
    )
    assert order == ["GET", "synced deleting", "DELETE", "synced deleted"]


def test_a_request_that_cannot_be_read_is_logged(settings: helper.Settings) -> None:
    class Broken:
        def readline(self, size: int = -1) -> str:
            raise ConnectionResetError(104, "Connection reset by peer")

    incus = FakeIncus()
    cases = [
        (cast(TextIO, Broken()), "failed", "[Errno 104] Connection reset by peer"),
        (
            io.TextIOWrapper(io.BytesIO(b"create \xff\n"), encoding="utf-8"),
            "refused",
            "the request is not UTF-8",
        ),
    ]
    for count, (stdin, outcome, error) in enumerate(cases, start=1):
        out = io.StringIO()
        code = helper.serve(
            settings,
            stdin,
            out,
            uid=CONTROLLER,
            allowed_uid=CONTROLLER,
            query=incus,
            journal=io.StringIO(),
            now=lambda: NOW,
        )
        assert (code, json.loads(out.getvalue())) == (1, {"ok": False, "error": error})
        entries = log(settings)
        assert len(entries) == count
        assert (entries[-1]["outcome"], entries[-1]["error"]) == (outcome, error)
        assert (entries[-1]["request"], entries[-1]["network"]) == (None, None)
    assert incus.calls == []


def test_an_undecodable_answer_from_incus_is_a_failure(settings: helper.Settings) -> None:
    # Only an undecodable request is refused as such; one from Incus fails.
    incus = FakeIncus()

    def garbled(method: str, path: str, body: Any) -> Any:
        if method == "POST":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return incus(method, path, body)

    out = io.StringIO()
    code = helper.serve(
        settings,
        io.StringIO(f"create {NAME}\n"),
        out,
        uid=CONTROLLER,
        allowed_uid=CONTROLLER,
        query=garbled,
        journal=io.StringIO(),
        now=lambda: NOW,
    )
    assert code == 1
    assert log(settings)[-1]["outcome"] == "failed"
    assert "not UTF-8" not in log(settings)[-1]["error"]


def test_a_deletion_is_in_the_log_before_incus_deletes(
    settings: helper.Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Whatever fails after Incus deleted a network, the log already says it
    # is gone, so the name can never come back as the helper's.
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")
    real_record = helper.record

    def failing(log: Any, entry: Any, journal: Any) -> None:
        if entry.get("outcome") == "deleted":
            raise OSError(28, "No space left on device")
        real_record(log, entry, journal)

    monkeypatch.setattr(helper, "record", failing)
    code, answer, journal = serve(settings, incus, f"delete {NAME}\n")
    assert code == 1 and answer["error"].startswith("cannot write the operation log:")
    assert NAME not in incus.networks
    assert '"outcome": "deleted"' in journal  # the journal says what happened
    lines = settings.log.read_text().splitlines()
    assert json.loads(lines[-1])["outcome"] == "deleting"
    assert helper.owned_networks(lines) == checks.recorded_run_networks(lines) == set()
    # The controller makes the name again itself: refused.
    monkeypatch.setattr(helper, "record", real_record)
    incus.networks[NAME] = {
        "name": NAME,
        "type": "bridge",
        "config": {**helper.NETWORK_CONFIG, "ipv4.address": "192.0.2.1/24"},
    }
    assert (
        "log does not show it created it" in serve(settings, incus, f"create {NAME}\n")[1]["error"]
    )


def test_nothing_is_deleted_unless_the_log_says_so_first(
    settings: helper.Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")
    real_record = helper.record

    def failing(log: Any, entry: Any, journal: Any) -> None:
        if entry.get("outcome") == "deleting":
            raise OSError(5, "Input/output error")
        real_record(log, entry, journal)

    monkeypatch.setattr(helper, "record", failing)
    assert serve(settings, incus, f"delete {NAME}\n")[0] == 1
    assert NAME in incus.networks
    assert all(method != "DELETE" for method, _, _ in incus.calls)
    assert log(settings)[-1]["outcome"] == "failed"
    # Nothing was deleted, so the network is still the helper's.
    assert helper.owned_networks(settings.log.read_text().splitlines()) == {NAME}


def test_a_deletion_incus_refuses_leaves_the_network_unowned(settings: helper.Settings) -> None:
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")

    def refusing(method: str, path: str, body: Any) -> Any:
        if method == "DELETE":
            raise helper.IncusError("Network is in use", 400)
        return incus(method, path, body)

    code, answer, _ = serve(settings, refusing, f"delete {NAME}\n")  # type: ignore[arg-type]
    assert (code, answer["error"]) == (1, "Network is in use")
    assert [e["outcome"] for e in log(settings)] == ["created", "deleting", "failed"]
    assert helper.owned_networks(settings.log.read_text().splitlines()) == set()
    assert serve(settings, incus, f"create {NAME}\n")[0] == 1


def test_an_entry_is_never_glued_to_a_torn_line(settings: helper.Settings) -> None:
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")
    with settings.log.open("ab") as torn:
        torn.write(b'{"network": "r-abcdefgh1234", "outco')
    serve(settings, incus, f"delete {NAME}\n")
    lines = settings.log.read_text().splitlines()
    assert [json.loads(x)["outcome"] for x in lines if x.endswith("}")] == [
        "created",
        "deleting",
        "deleted",
    ]
    assert helper.owned_networks(lines) == checks.recorded_run_networks(lines) == set()


def test_delete_and_reconcile_an_orphan(settings: helper.Settings) -> None:
    incus = FakeIncus()
    serve(settings, incus, f"create {NAME}\n")
    # The platform's reconcile hook finds the network orphaned and deletes it.
    code, answer, _ = serve(settings, incus, f"delete {NAME}\n")
    assert (code, answer) == (0, {"ok": True, "network": NAME, "changed": True})
    assert NAME not in incus.networks
    code, answer, _ = serve(settings, incus, f"delete {NAME}\n")
    assert (code, answer["changed"]) == (0, False)
    assert [e["outcome"] for e in log(settings)] == ["created", "deleting", "deleted", "absent"]


@pytest.mark.parametrize(
    "line",
    [
        "create r-short\n",
        "create r-ABCDEFGH1234\n",
        "create pinka-build0\n",
        "create incusbr-1000\n",
        "delete r-abcdefgh12345\n",
        "rename r-abcdefgh1234\n",
        "create r-abcdefgh1234 ipv4.nat=true\n",
        "create\n",
        '{"request": "create", "network": "r-abcdefgh1234"}\n',
        "",
    ],
)
def test_other_names_requests_and_settings_are_refused(
    settings: helper.Settings, line: str
) -> None:
    incus = FakeIncus()
    code, answer, _ = serve(settings, incus, line)
    assert code == 1
    assert answer["ok"] is False
    assert incus.calls == []
    assert log(settings)[-1]["outcome"] == "refused"


def test_a_long_request_is_refused(settings: helper.Settings) -> None:
    code, answer, _ = serve(settings, FakeIncus(), "x" * 1000 + "\n")
    assert (code, answer["error"]) == (1, "the request is too long")


def test_other_peers_are_refused(settings: helper.Settings) -> None:
    incus = FakeIncus()
    code, answer, _ = serve(settings, incus, f"create {NAME}\n", uid=CONTROLLER + 1)
    assert code == 1
    assert "controller and root" in answer["error"]
    assert incus.calls == []
    assert log(settings)[-1]["peer_uid"] == CONTROLLER + 1


def test_root_may_always_connect(settings: helper.Settings) -> None:
    assert serve(settings, FakeIncus(), f"create {NAME}\n", uid=0)[0] == 0


def test_no_controller_without_an_active_platform(settings: helper.Settings) -> None:
    out = io.StringIO()
    code = helper.serve(
        settings,
        io.StringIO(f"create {NAME}\n"),
        out,
        uid=CONTROLLER,
        allowed_uid=None,
        query=FakeIncus(),
        journal=io.StringIO(),
    )
    assert code == 1


def test_an_incus_failure_is_logged(settings: helper.Settings) -> None:
    def broken(method: str, path: str, body: Any) -> Any:
        raise helper.IncusError("the daemon is down", 500)

    out = io.StringIO()
    code = helper.serve(
        settings,
        io.StringIO(f"create {NAME}\n"),
        out,
        uid=0,
        allowed_uid=None,
        query=broken,
        journal=io.StringIO(),
    )
    assert code == 1
    assert log(settings)[-1]["outcome"] == "failed"
    assert log(settings)[-1]["error"] == "the daemon is down"


def test_the_controller_comes_from_the_rendering(tmp_path: Path) -> None:
    rendered = tmp_path / "rendered.json"
    settings = helper.Settings(rendered=rendered)
    assert helper.controller_uid(settings) is None
    rendered.write_text(json.dumps({"controller": "root"}))
    assert helper.controller_uid(settings) == 0
    rendered.write_text("not json")
    assert helper.controller_uid(settings) is None


def test_doctor_reads_the_log_the_helper_writes(settings: helper.Settings) -> None:
    # The helper's own log, written by serve(): doctor's incus.networks counts
    # a run network while its last change says it is there.
    incus = FakeIncus()
    kept, gone, again = "r-aaaaaaaaaaaa", "r-bbbbbbbbbbbb", "r-cccccccccccc"
    serve(settings, incus, f"create {kept}\n")
    serve(settings, incus, f"create {kept}\n")  # exists: still there
    serve(settings, incus, f"create {gone}\n")
    serve(settings, incus, f"delete {gone}\n")
    serve(settings, incus, f"create {again}\n")
    serve(settings, incus, f"delete {again}\n")
    serve(settings, incus, "create sneaky\n")  # refused: never there
    serve(settings, incus, f"delete {kept}\n", uid=CONTROLLER + 1)  # refused: changes nothing
    lines = settings.log.read_text().splitlines()
    assert [entry["outcome"] for entry in map(json.loads, lines)] == [
        "created",
        "exists",
        "created",
        "deleting",
        "deleted",
        "created",
        "deleting",
        "deleted",
        "refused",
        "refused",
    ]
    # A name the helper deleted is not its, whoever creates it again.
    assert checks.recorded_run_networks(lines) == {kept}
    # Damaged lines are passed over.
    assert checks.recorded_run_networks(["{", "[]", '{"network": 1}', *lines]) == {kept}


def test_doctor_checks_by_the_helpers_rules() -> None:
    # incus.networks counts a run network by the helper's own two rules.
    assert checks.RUN_NETWORK_TYPE == helper.NETWORK_TYPE
    assert checks.RUN_NETWORK_CONFIG == helper.NETWORK_CONFIG
    assert checks.RUN_NETWORK_ADDRESS == helper.ADDRESS
    assert checks.RUN_NETWORK_PRESENT == helper.PRESENT
    assert checks.RUN_NETWORK_GONE == helper.GONE
    assert checks.RUN_NETWORK_CIDR_RE.pattern == helper.CIDR_RE.pattern
    # The same settings decision, for every case either side tests.
    exact = {**helper.NETWORK_CONFIG, "ipv4.address": SUBNET}
    cases: list[dict[str, Any]] = [
        exact,
        {**exact, "ipv4.address": "10.0.0.1/8"},
        {**exact, "ipv4.address": ""},
        {**exact, "ipv4.address": None},
        {**exact, "ipv4.address": "10.20.30.1"},
        {**exact, "ipv4.address": "fd00::1/64"},
        {**exact, "bridge.external_interfaces": "eth1"},
        {**exact, "security.acls.default.ingress.action": "allow"},
        {k: v for k, v in exact.items() if k != "ipv6.address"},
        {**exact, "ipv4.nat": "true"},
        {**exact, "ipv4.nat": "False"},
        {**exact, "ipv4.nat": False},
        {**exact, "ipv4.nat": " false"},
        {**exact, "ipv6.address": "fd00::1/64"},
        {**exact, "security.acls": "other"},
        {**exact, "security.acls": "pinka-run-default,other"},
        {**exact, "ipv4.address": "10.20.30.1/255.255.255.0"},
        {**exact, "ipv4.address": " 10.20.30.1/24"},
        {**exact, "ipv4.address": "010.20.30.1/24"},
        {**exact, "ipv4.address": "10.20.30.1/024"},
        {**exact, "ipv4.address": "10.20.30.256/24"},
        {**exact, "ipv4.address": "10.20.30.1/33"},
        {},
    ]
    for config in cases:
        for kind in ("bridge", "macvlan"):
            network = {"name": NAME, "type": kind, "config": config}
            assert (checks._run_settings_problem(network) is None) is helper._fixed(network), (
                kind,
                config,
            )
    # The same log decision.
    lines = [
        json.dumps({"network": "r-aaaaaaaaaaaa", "outcome": "created"}),
        json.dumps({"network": "r-aaaaaaaaaaaa", "outcome": "failed"}),
        json.dumps({"network": "r-bbbbbbbbbbbb", "outcome": "exists"}),
        json.dumps({"network": "r-bbbbbbbbbbbb", "outcome": "deleted"}),
        json.dumps({"network": "r-cccccccccccc", "outcome": "refused"}),
        json.dumps({"network": "r-dddddddddddd", "outcome": "absent"}),
        json.dumps({"network": "r-dddddddddddd", "outcome": "created"}),
        json.dumps({"network": "r-eeeeeeeeeeee", "outcome": "created"}),
        json.dumps({"network": "r-eeeeeeeeeeee", "outcome": "deleted"}),
        json.dumps({"network": "r-eeeeeeeeeeee", "outcome": "exists"}),
        "{",
        "[]",
    ]
    assert checks.recorded_run_networks(lines) == helper.owned_networks(lines)
    assert helper.owned_networks(lines) == {"r-aaaaaaaaaaaa", "r-dddddddddddd"}


def test_the_run_acls_name_is_the_helpers_alone() -> None:
    # Fixed, never a setting: the role converges the ACL the helper attaches,
    # doctor and the smoke test read it, uninstall removes it, the contract
    # reserves it.
    from pinka_uninstall import NAMES  # noqa: PLC0415 - only here

    from pinka_gen import contract as gen_contract  # noqa: PLC0415 - only here

    assert helper.ACL == helper.NETWORK_CONFIG["security.acls"] == "pinka-run-default"
    incus = ROLES / "incus"
    objects = {t["name"]: t for t in yaml.safe_load((incus / "tasks" / "objects.yml").read_text())}
    task = objects[f"Converge the run network ACL {helper.ACL}"]
    assert task["pinka_incus_object"]["name"] == helper.ACL
    record = {t["name"]: t for t in yaml.safe_load((incus / "tasks" / "record.yml").read_text())}
    desired = record["Record what pinka creates and changes in this Incus"]["vars"]["incus_desired"]
    assert desired["acls"] == [helper.ACL]
    doctor = yaml.safe_load((ROLES / "doctor" / "vars" / "main.yml").read_text())
    assert doctor["doctor_incus"]["run_acl"] == helper.ACL
    assert NAMES["incus"]["acls"] == [helper.ACL]
    assert gen_contract.RUN_ACL == helper.ACL
    assert checks.RUN_NETWORK_CONFIG["security.acls"] == helper.ACL
    # No variable names it any more (its egress rules stay a setting), in
    # anything the repository ships or tests.
    root = ROLES.parent.parent
    left = []
    for top in (
        "ansible",
        "bootstrap",
        "compose",
        "config",
        "contract",
        "contrib",
        "docs",
        "incus",
        "installer",
        "preflight",
        "tests",
        "tools",
    ):
        for path in (root / top).rglob("*"):
            if path.suffix not in {".yml", ".yaml", ".j2", ".py", ".md", ".json", ".sh"}:
                continue
            if {".venv", "node_modules", "__pycache__"} & set(path.parts) or path == Path(__file__):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "incus_run_acl" in text.replace("incus_run_acl_egress", ""):
                left.append(str(path.relative_to(root)))
    assert left == []


def test_peer_uid_of_a_unix_socket() -> None:
    left, right = socket.socketpair(socket.AF_UNIX)
    with left, right:
        assert helper.peer_uid(left.fileno()) == os.getuid()


def unit_settings(text: str) -> dict[str, str]:
    return dict(
        line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#")
    )


@pytest.mark.parametrize(
    ("rendered", "owner"),
    [({}, "root"), ({"run_network": {"socket_owner": "demo-ctl"}}, "demo-ctl")],
)
def test_the_socket_belongs_to_the_controller(rendered: dict[str, Any], owner: str) -> None:
    variables = ansible_vars(
        GROUP_VARS, ROLES / "incus" / "defaults" / "main.yml", active_platform=rendered
    )
    settings = unit_settings(render_template("incus", "pinka-run-network.socket.j2", variables))
    assert settings["ListenStream"] == "/run/pinka/run-network.sock"
    assert settings["SocketUser"] == owner
    assert settings["SocketGroup"] == "root"
    assert settings["SocketMode"] == "0600"
    assert settings["Accept"] == "yes"


def test_the_helper_unit() -> None:
    variables = ansible_vars(GROUP_VARS, ROLES / "incus" / "defaults" / "main.yml")
    settings = unit_settings(render_template("incus", "pinka-run-network@.service.j2", variables))
    assert settings["ExecStart"] == "/usr/local/libexec/pinka/run-network serve"
    assert settings["StandardInput"] == "socket"
    assert settings["PrivateNetwork"] == "yes"
    assert settings["RestrictAddressFamilies"] == "AF_UNIX"
    assert settings["CapabilityBoundingSet"] == ""
    assert settings["ReadWritePaths"] == "/var/lib/pinka/run-networks"
    assert settings["Slice"] == "pinka-services.slice"
    assert "run_network.yml" in (ROLES / "incus" / "tasks" / "main.yml").read_text()
