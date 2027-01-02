"""The network interface a UDP socket is bound to.

``/proc/net/udp*`` shows a socket bound to one interface (``SO_BINDTODEVICE``)
like one that listens on every address. That is how the DHCP server of every
LXD and Incus bridge is bound. ``ss`` of iproute2 shows the interface
(``0.0.0.0%lxdbr0:67``).

Standard library only and source-compatible with Python 3.9.
"""

from __future__ import annotations

from pinka_preflight.runner import Runner

LOCAL_FIELD = 3  # State, Recv-Q, Send-Q, Local Address:Port


def udp_devices(runner: Runner) -> dict[str, str]:
    """The UDP sockets that are bound to one interface.

    Args:
        runner: Command runner (``ss``).

    Returns:
        ``inode -> interface``, the inode as in ``/proc/net/udp*``. Empty when
        ``ss`` is missing or fails: then every socket counts as bound to none.
    """
    res = runner.run(["ss", "-H", "-uane"])
    found: dict[str, str] = {}
    for line in res.stdout.splitlines() if res.ok else []:
        fields = line.split()
        if len(fields) <= LOCAL_FIELD:
            continue
        address = fields[LOCAL_FIELD].rsplit(":", 1)[0]
        device = address.rsplit("%", 1)[1] if "%" in address else ""
        inode = next((f[4:] for f in fields if f.startswith("ino:")), "")
        if device and inode:
            found[inode] = device
    return found
