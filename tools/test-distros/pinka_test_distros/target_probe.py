"""Inside a sandbox target, as root: what a fully compromised target reaches.

Run by the guest helper's ``sandbox`` command in each target instance with
the instance's own Python (``python3 -I -c``, this file's source), never
imported by the lab. Standard library only and source-compatible with
Python 3.9. It reads one JSON document from its first argument and prints
one JSON line: an outcome per check, ``{"name", "reached", "detail"}``.

The document names:

* ``dns``: the address of the target's own bridge; a DNS query over UDP
  there (``dns on the bridge``) must be answered: the run ACL leaves DNS and
  DHCP to the bridge open (and, with VM targets, OTLP to the collector);
* ``tcp``: ``{"name", "address"}`` entries, ``host:port``, each a TCP
  connection to try;
* ``paths``: ``{"name", "patterns"}`` entries: the device nodes and sockets a
  target must not see (``/dev/incus``, Docker's and Incus's sockets, GPU
  device nodes); reached when one of them exists.
"""

from __future__ import annotations

import glob
import json
import os
import socket
import struct
import sys
from typing import Any

TIMEOUT = 3.0
DNS_PORT = 53
# A query for a name in a reserved domain (RFC 6761): any answer, an error
# included, shows the DNS service answered.
QUERY_NAME = "pinka-sandbox.invalid"


def dns_query(name: str) -> bytes:
    """A DNS query for a name's A record, with recursion desired."""
    header = struct.pack(">HHHHHH", 0x5A5A, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.split("."))
    return header + labels + b"\x00" + struct.pack(">HH", 1, 1)


def dns(address: str) -> dict[str, Any]:
    """Ask the DNS service at an address over UDP."""
    outcome: dict[str, Any] = {"name": "dns on the bridge", "reached": False}
    if not address:
        outcome["detail"] = "not configured"
        return outcome
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(TIMEOUT)
            sock.sendto(dns_query(QUERY_NAME), (address, DNS_PORT))
            answer = sock.recv(512)
    except OSError as exc:
        outcome["detail"] = type(exc).__name__
        return outcome
    reached = len(answer) >= 12 and answer[:2] == b"\x5a\x5a"  # noqa: PLR2004 - DNS header
    outcome.update(reached=reached, detail="answered" if reached else "not a DNS answer")
    return outcome


def tcp(name: str, address: str) -> dict[str, Any]:
    """Try a TCP connection."""
    outcome: dict[str, Any] = {"name": name, "reached": False}
    host, _, port = address.rpartition(":")
    if not host or not port.isdigit():
        outcome["detail"] = "not configured"
        return outcome
    try:
        with socket.create_connection((host, int(port)), timeout=TIMEOUT):
            outcome.update(reached=True, detail="connected")
    except OSError as exc:
        outcome["detail"] = type(exc).__name__
    return outcome


def paths(name: str, patterns: list[str]) -> dict[str, Any]:
    """Whether any path the patterns match exists in the target."""
    # Absolute patterns, which Path.glob does not take.
    found = sorted({p for pattern in patterns for p in glob.glob(pattern)})  # noqa: PTH207
    present = [p for p in found if os.path.lexists(p)]
    return {
        "name": name,
        "reached": bool(present),
        "detail": ", ".join(present) if present else "absent",
    }


def run(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Every check the document names, in its order."""
    outcomes = [dns(str(document.get("dns") or ""))]
    outcomes += [tcp(str(t["name"]), str(t["address"])) for t in document.get("tcp") or []]
    outcomes += [
        paths(str(p["name"]), [str(x) for x in p["patterns"]]) for p in document.get("paths") or []
    ]
    return outcomes


def main(argv: list[str]) -> int:
    """Read the document from the first argument; print the outcomes as one JSON line."""
    document = json.loads(argv[0]) if argv else {}
    sys.stdout.write(json.dumps({"outcomes": run(document)}, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
