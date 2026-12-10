#!/opt/pinka/ansible-venv/bin/python3 -I
# Managed by pinka (ansible/roles/incus/files/pinka_run_network.py). Local changes will be overwritten.
"""The run-network helper.

Installed as ``/usr/local/libexec/pinka/run-network`` and run as root by
``pinka-run-network@.service``, one instance per connection on
``/run/pinka/run-network.sock`` (``pinka-run-network.socket``, ``Accept=yes``,
0600, owned by the active platform's controller account). Run networks live
in Incus's ``default`` project, where a certificate restricted to ``bench``
can create a network but neither change nor delete it, so the controller
creates and deletes them only through this helper.

It accepts exactly two requests, one line each: ``create r-<short>`` and
``delete r-<short>`` (``<short>``: 12 lowercase letters and digits). The peer
must be the controller account named in ``/etc/pinka/platform/rendered.json``
or root (``SO_PEERCRED``). ``create`` makes a bridge with fixed settings (no
NAT, no IPv6, no uplink, the ACL ``pinka-run-default``) and nothing else, and
answers that a network exists only for one its own log shows it created and
has not deleted since, still with exactly those settings (Incus replaces the
address ``auto`` with a CIDR and adds no key to them); any other network of
that name is refused. ``delete`` removes a run network. Any other name,
request or setting is refused. The answer is one JSON line: ``{"ok": true,
"network": ..., "changed": bool}`` or ``{"ok": false, "error": ...}``. Every
operation (time, request, network, peer, outcome) is appended to
``/var/lib/pinka/run-networks/operations.jsonl`` and printed to the journal.
One request at a time holds the log locked from reading it to writing its
entry, so concurrent requests cannot interleave their checks and entries.

Doctor's ``incus.networks`` reads the log: a network that neither infra
created nor this log records as there is reported, whatever its name.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import fcntl
import http.client
import ipaddress
import json
import os
import pwd
import re
import socket
import struct
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, BinaryIO, TextIO
from urllib.parse import quote

NAME_RE = re.compile(r"^r-[a-z0-9]{12}\Z")
REQUEST_RE = re.compile(r"^(?P<request>create|delete) (?P<network>\S+)\Z")
MAX_REQUEST = 256
ACL = "pinka-run-default"
DESCRIPTION = "pinka run network (created by pinka-run-network)"
# The fixed settings of every run network: Incus's bridge driver, IPv4 for
# the instances' DHCP and DNS, no NAT, no IPv6, the run ACL. No uplink
# (bridge.external_interfaces) is ever set.
NETWORK_TYPE = "bridge"
NETWORK_CONFIG = {
    "ipv4.address": "auto",
    "ipv4.nat": "false",
    "ipv6.address": "none",
    "security.acls": ACL,
}
# Query: (method, path, body) -> metadata; raises IncusError (status 404: missing).
Query = Callable[[str, str, Any], Any]


class HelperError(Exception):
    """A request the helper refuses or cannot carry out."""


class IncusError(Exception):
    """The Incus API answered with an error.

    Attributes:
        status: The HTTP status (404: the object does not exist).
    """

    def __init__(self, message: str, status: int) -> None:
        """Create the error.

        Args:
            message: Incus's error text.
            status: The HTTP status.
        """
        super().__init__(message)
        self.status = status


# Incus's API socket: /run/incus/unix.socket where the distribution's package
# has systemd listen there (Fedora's, openSUSE's), else
# /var/lib/incus/unix.socket, as Incus's own client chooses
# (client/connection.go, ConnectIncusUnixWithContext).
INCUS_SOCKETS = (Path("/run/incus/unix.socket"), Path("/var/lib/incus/unix.socket"))


def incus_socket(candidates: tuple[Path, ...] = INCUS_SOCKETS) -> Path:
    """The first of the candidates that exists (a link counts), else the last.

    Args:
        candidates: Where Incus's socket may be, in the order its client looks.

    Returns:
        The socket's path.
    """
    for path in candidates[:-1]:
        if os.path.lexists(path):
            return path
    return candidates[-1]


@dataclasses.dataclass(frozen=True)
class Settings:
    """Paths (tests point them at a temporary tree).

    Attributes:
        log: The operation log.
        rendered: What infra rendered for the active platform.
        incus_socket: The Incus API socket.
    """

    log: Path = Path("/var/lib/pinka/run-networks/operations.jsonl")
    rendered: Path = Path("/etc/pinka/platform/rendered.json")
    # Looked up through the module's name when made, which a test can replace.
    incus_socket: Path = dataclasses.field(default_factory=lambda: incus_socket())  # noqa: PLW0108


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


def incus_query(settings: Settings, timeout: float = 60.0) -> Query:
    """A client of the local Incus API.

    Args:
        settings: Paths.
        timeout: Seconds per request.

    Returns:
        The query function; it waits for background operations.
    """

    def query(method: str, path: str, body: Any) -> Any:  # noqa: ANN401 - JSON
        connection = _UnixConnection(str(settings.incus_socket), timeout)
        try:
            data = None if body is None else json.dumps(body).encode()
            headers = {"Content-Type": "application/json"} if data else {}
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            payload = json.loads(response.read() or b"{}")
        finally:
            connection.close()
        if payload.get("type") == "error" or response.status >= 400:  # noqa: PLR2004
            status = int(payload.get("error_code") or response.status)
            raise IncusError(str(payload.get("error") or response.reason), status)
        if payload.get("type") == "async":
            operation = payload.get("operation", "")
            return query("GET", f"{operation}/wait?timeout={int(timeout)}", None)
        return payload.get("metadata")

    return query


def controller_uid(settings: Settings) -> int | None:
    """The UID of the active platform's controller account.

    Args:
        settings: Paths.

    Returns:
        The UID, or None without an active platform.
    """
    try:
        rendered = json.loads(settings.rendered.read_text(encoding="utf-8"))
        return pwd.getpwnam(str(rendered["controller"])).pw_uid
    except (OSError, ValueError, KeyError, TypeError):
        return None


def peer_uid(fd: int = 0) -> int:
    """The UID of the process on the other end of a Unix socket.

    Args:
        fd: Socket file descriptor (stdin under ``Accept=yes``).

    Returns:
        The peer's UID.
    """
    with socket.socket(fileno=os.dup(fd)) as sock:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _, uid, _ = struct.unpack("3i", creds)
    return int(uid)


def parse(line: str) -> tuple[str, str]:
    """Parse one request line.

    Args:
        line: ``create r-<short>`` or ``delete r-<short>``.

    Returns:
        ``(request, network)``.

    Raises:
        HelperError: Any other request or name.
    """
    match = REQUEST_RE.match(line.rstrip("\n"))
    if not match:
        raise HelperError("the request must be 'create r-<short>' or 'delete r-<short>'")
    network = match.group("network")
    if not NAME_RE.match(network):
        raise HelperError(
            "a run network is named r-<short>, <short> 12 lowercase letters and digits"
        )
    return match.group("request"), network


def _get(query: Query, network: str) -> dict[str, Any] | None:
    try:
        found = query("GET", f"/1.0/networks/{quote(network)}", None)
    except IncusError as exc:
        if exc.status == 404:  # noqa: PLR2004
            return None
        raise
    return dict(found or {})


# Incus replaces ipv4.address "auto" with the subnet it picked and adds no
# key to these settings (Incus 6.0.7, internal/server/network/driver_bridge.go
# FillConfig and populateAutoConfig), so a network made with them lists
# exactly these keys, an IPv4 CIDR as its address.
ADDRESS = "ipv4.address"
# The outcomes of the log after which a network the helper created is there,
# and those after which it is gone; a refused or failed request changes
# nothing (doctor's incus.networks reads the log by the same rule). "exists"
# is answered only for a network the log already shows created, so it adds
# nothing and does not count: only a creation makes a network the helper's.
PRESENT = ("created",)
# "deleting" is written, durably, before the helper asks Incus to delete a
# network: a deletion that happens is never missing from the log, whatever
# fails after it (a failed deletion leaves a network that is no longer the
# helper's: refused from then on, and listed by doctor).
GONE = ("deleting", "deleted", "absent")


# a.b.c.d/nn as Incus writes it: no leading zeros, no netmask form, no spaces.
CIDR_RE = re.compile(r"(?:(?:0|[1-9][0-9]{0,2})\.){3}(?:0|[1-9][0-9]{0,2})/(?:0|[1-9][0-9]?)")


def _ipv4_cidr(value: object) -> bool:
    """Whether a value is an IPv4 address with a prefix length, as Incus writes it."""
    if not isinstance(value, str) or not CIDR_RE.fullmatch(value):
        return False
    try:
        return ipaddress.ip_interface(value).version == 4  # noqa: PLR2004 - IPv4
    except ValueError:
        return False


def _fixed(found: Mapping[str, Any]) -> bool:
    """Whether a network has exactly the fixed settings, as Incus lists them."""
    config = found.get("config") or {}
    return (
        found.get("type") == NETWORK_TYPE
        and set(config) == set(NETWORK_CONFIG)
        and _ipv4_cidr(config[ADDRESS])
        and all(str(config[k]) == v for k, v in NETWORK_CONFIG.items() if k != ADDRESS)
    )


def owned_networks(log: Iterable[str]) -> set[str]:
    """The networks the helper's log shows it created and has not deleted since.

    Args:
        log: The lines of the operation log.

    Returns:
        Their names (the last entry that changed something decides).
    """
    present: dict[str, bool] = {}
    for line in log:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("network"), str):
            continue
        if entry.get("outcome") in PRESENT:
            present[entry["network"]] = True
        elif entry.get("outcome") in GONE:
            present[entry["network"]] = False
    return {name for name, there in present.items() if there}


def create(query: Query, network: str, owned: bool) -> bool:
    """Create a run network with the fixed settings.

    Args:
        query: The Incus API.
        network: ``r-<short>``.
        owned: Whether the log shows the helper created it and has not deleted
            it since.

    Returns:
        True if it was created; False if it is the helper's and already
        exists with them.

    Raises:
        HelperError: It exists and the log does not show the helper created
            it, or it has other settings.
    """
    found = _get(query, network)
    if found is not None:
        if not owned:
            raise HelperError(
                f"{network} exists, and this helper's log does not show it created it"
            )
        if _fixed(found):
            return False
        raise HelperError(f"{network} exists with other settings")
    body = {
        "name": network,
        "type": NETWORK_TYPE,
        "description": DESCRIPTION,
        "config": dict(NETWORK_CONFIG),
    }
    query("POST", "/1.0/networks", body)
    return True


def delete(query: Query, network: str, before: Callable[[], None]) -> bool:
    """Delete a run network.

    Args:
        query: The Incus API.
        network: ``r-<short>``.
        before: Called once it exists, before Incus is asked to delete it
            (writes the log's ``deleting`` entry; nothing is deleted if it
            raises).

    Returns:
        True if it was deleted; False if it did not exist.
    """
    if _get(query, network) is None:
        return False
    before()
    query("DELETE", f"/1.0/networks/{quote(network)}", None)
    return True


@contextlib.contextmanager
def locked_log(settings: Settings) -> Iterator[BinaryIO]:
    """The operation log, open for reading and appending, locked for this request.

    Args:
        settings: Paths.

    Yields:
        The log (created 0600 if missing), held under an exclusive lock.
    """
    settings.log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(settings.log, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield handle


def record(log: BinaryIO, entry: Mapping[str, Any], journal: TextIO) -> None:
    """Append one operation to the log, durably, and print it to the journal.

    A last line that a crash left without its newline is ended first, so the
    entry is never glued to it.

    Args:
        log: The locked log.
        entry: The operation.
        journal: Where the journal line goes (stderr under systemd).
    """
    line = json.dumps(dict(entry), sort_keys=True)
    end = log.seek(0, os.SEEK_END)
    torn = False
    if end:
        log.seek(end - 1)
        torn = log.read(1) != b"\n"
    log.write((b"\n" if torn else b"") + line.encode("utf-8") + b"\n")
    log.flush()
    os.fsync(log.fileno())
    journal.write(f"pinka-run-network: {line}\n")
    journal.flush()


def log_lines(log: BinaryIO) -> list[str]:
    """The locked log's lines.

    Raises:
        HelperError: It is not UTF-8 (doctor cannot read it either).
    """
    log.seek(0)
    try:
        return log.read().decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise HelperError("the operation log is damaged (not UTF-8)") from exc


def _peer_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def serve(
    settings: Settings,
    stdin: TextIO,
    stdout: TextIO,
    *,
    uid: int,
    allowed_uid: int | None,
    query: Query,
    journal: TextIO,
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> int:
    """Answer one request.

    Args:
        settings: Paths.
        stdin: The connection, readable.
        stdout: The connection, writable.
        uid: The peer's UID.
        allowed_uid: The controller's UID (None: no active platform).
        query: The Incus API.
        journal: The journal stream.
        now: Clock.

    Returns:
        0 on success, 1 otherwise.
    """
    entry: dict[str, Any] = {
        "at": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "peer_uid": uid,
        "peer": _peer_name(uid),
        "request": None,
        "network": None,
    }
    failure: Exception | None = None
    try:  # before the lock: a peer that sends nothing holds up no one
        entry["request"], entry["network"] = _read(stdin, uid=uid, allowed_uid=allowed_uid)
    except UnicodeDecodeError:
        failure = HelperError("the request is not UTF-8")
    except (HelperError, OSError, ValueError) as exc:  # a reset connection too
        failure = exc
    try:
        with locked_log(settings) as log:
            if failure is None:
                answer = _answer(log, entry, query=query, journal=journal)
            else:
                answer = _failed(entry, failure)
            record(log, entry, journal)
    except OSError as exc:  # the log cannot be opened, locked or written
        entry["outcome"] = entry.get("outcome", "failed")
        entry["log_error"] = f"cannot write the operation log: {exc}"
        journal.write(f"pinka-run-network: {json.dumps(entry, sort_keys=True)}\n")
        journal.flush()
        answer = {"ok": False, "error": entry["log_error"]}
    stdout.write(json.dumps(answer) + "\n")
    stdout.flush()
    return 0 if answer["ok"] else 1


def _read(stdin: TextIO, *, uid: int, allowed_uid: int | None) -> tuple[str, str]:
    """Check the peer and read its request."""
    if uid not in {0, allowed_uid}:
        raise HelperError("only the active platform's controller and root may use this socket")
    line = stdin.readline(MAX_REQUEST + 1)
    if len(line) > MAX_REQUEST:
        raise HelperError("the request is too long")
    return parse(line)


def _failed(entry: dict[str, Any], exc: Exception) -> dict[str, Any]:
    entry["outcome"] = "refused" if isinstance(exc, HelperError) else "failed"
    entry["error"] = str(exc)
    return {"ok": False, "error": str(exc)}


def _answer(
    log: BinaryIO, entry: dict[str, Any], *, query: Query, journal: TextIO
) -> dict[str, Any]:
    """Carry out one request under the log's lock, filling in its log entry.

    Returns:
        The answer to the peer.
    """
    request, network = entry["request"], entry["network"]
    try:
        if request == "create":
            changed = create(query, network, network in owned_networks(log_lines(log)))
            entry["outcome"] = "created" if changed else "exists"
        else:
            changed = delete(
                query, network, lambda: record(log, {**entry, "outcome": "deleting"}, journal)
            )
            entry["outcome"] = "deleted" if changed else "absent"
    except (HelperError, IncusError, OSError, ValueError, http.client.HTTPException) as exc:
        return _failed(entry, exc)
    return {"ok": True, "network": network, "changed": changed}


def main(argv: list[str]) -> int:
    """Run a subcommand.

    Args:
        argv: Arguments without the program name.

    Returns:
        Exit status.
    """
    parser = argparse.ArgumentParser(prog="run-network", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="answer one request on stdin/stdout (socket activation)")
    parser.parse_args(argv)
    settings = Settings()
    return serve(
        settings,
        sys.stdin,
        sys.stdout,
        uid=peer_uid(0),
        allowed_uid=controller_uid(settings),
        query=incus_query(settings),
        journal=sys.stderr,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
