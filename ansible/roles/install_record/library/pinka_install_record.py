# Managed by pinka (ansible/roles/install_record/library/pinka_install_record.py). Local changes will be overwritten.
"""Ansible module: the install record.

The record ``/var/lib/pinka/install-record.json`` says what existed on the host
before pinka and what pinka added, so that no role changes a pre-existing
component and uninstall removes only pinka's part.

* ``state: init`` writes the record at the first install: the
  ``preexisting`` part (the components preflight found, the full package list
  with versions, the enabled and the masked units, the accounts and the groups
  with their members, and the content of each file pinka manages that already
  existed with its mode and owner, and the access to the host that existed:
  preflight's ``access``) and an empty ``added`` part. On a host that pinka provisioned
  before the record existed (its own files or enabled units are already
  there; how far an earlier run came does not matter) the record is marked
  ``legacy``: its ``preexisting`` part then includes pinka's own items, so it
  decides nothing and uninstall removes by pinka's names only. The
  ``preexisting`` part of an existing record is never rewritten. ``init``
  returns the access that existed before pinka as ``access``: empty for a
  legacy record, unless its ``preexisting`` part holds nothing of pinka's (an
  earlier version marked it so after a first run that had stopped early).

  An uninstall without ``--purge-data`` keeps the accounts and groups that
  own the lab's data, the accounts locked, and notes them in the
  kept-accounts file (``/var/lib/pinka/kept-accounts.json``) with their IDs
  and what the lock changed. ``init`` takes them over: each that still has
  the noted UID or GID is pinka's again (in ``added``, not in
  ``preexisting``; a group of Docker's or Incus's packages only leaves
  ``preexisting``), and the accounts' notes go into the record
  (``kept_accounts``). An existing record (an uninstall that did not
  finish) gets them added. Then the file goes. No lock is undone here.
* ``state: unlock`` undoes uninstall's lock of the kept accounts a role
  names (``accounts``): the roles that manage them (users_groups, the
  platform role), before they change them. The login shell and the expiry
  come back as noted; the password is unlocked only where uninstall locked
  it. An account whose lock someone changed since, or another account with
  the name, is left as it is. Each named note then leaves the record; a
  kept account no role names stays locked.
* ``state: add`` merges items into ``added``: components pinka installs or
  joins (recorded before it acts), packages (only those absent at the first
  install), holds, accounts, groups, memberships and keys added to
  pre-existing accounts, ``tailscale serve`` entries, the repository keys
  pinka imported into the package manager's keyring (``repo_keys``), the
  Incus objects pinka created on an Incus it did not install, and the
  networks and projects it creates on its own (``incus_objects``; uninstall
  reads them only on an Incus pinka did not install, doctor's
  ``incus.networks`` on both), the pre-existing access closed with the owner's
  consent (``closed_access``: ``tcp/8080``, ``install_path``), and
  ``changed``: a setting of the host as it was before pinka first changed it
  (the time zone, a sysctl value, a firewalld zone, Incus's server address),
  for uninstall to set back; the first value recorded for a setting
  stays. ``incus_preexisting_networks``: on an Incus pinka did not install,
  the managed networks it had when pinka adopted it, written once by the
  run that adopts it (the first list stays, so a network created later never
  joins it); doctor reports them as pre-existing, apart from unknown ones. It writes only when
  something is new, so a second run reports no change.
* ``state: remove`` takes listeners out of ``closed_access`` that are
  reachable again because the owner no longer consents to close them; it
  removes nothing else (what pinka added stays recorded until uninstall),
  and never ``install_path``.
* ``state: lab_root`` records the lab root's identity once (``lab_root``):
  its path, where its symbolic links lead, whether it is a mount point, the
  mount that holds it (for messages), and the id of a marker it writes
  first inside the lab root (``.pinka-lab-root``, root's, 0600; a marker
  already there is adopted). Once recorded, it only checks that the lab
  root is that one, and fails naming every difference.
* ``state: read`` returns the record without changing anything.

  ``init`` with ``pinka_root`` also records the lab root an uninstall kept
  under another path (the kept-accounts file's ``lab_root``, there or moved
  away) in ``kept_lab_roots``, with the IDs of the accounts and groups
  kept with it: kept data that no role writes into, whose IDs new accounts
  never take, and that uninstall keeps unless ``--purge-data``. ``init``
  also takes over what the note says of Incus: the pool and projects of
  pinka's that stayed (``incus_objects``), and that the data of pinka's own
  Incus stayed (``kept_incus_data``).

Check mode writes nothing and returns the record a real run would write.
"""

from __future__ import annotations

import datetime as dt
import grp
import json
import os
import posixpath
import pwd
import re
import secrets
import stat
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

DOCUMENTATION = r"""
module: pinka_install_record
short_description: Write and extend pinka's install record
description:
  - Records what existed before pinka's first install and what pinka added.
    Supports check mode.
options:
  path:
    description: The record file.
    type: path
    default: /var/lib/pinka/install-record.json
  state:
    description: >-
      init writes the record at the first install; add merges items into added; remove takes
      listeners reachable again out of closed_access; unlock undoes uninstall's lock of the kept
      accounts named; read returns it.
    type: str
    choices: [init, add, remove, unlock, lab_root, read]
    default: read
  pinka_root:
    description: >-
      init: the lab root this install uses (a kept lab root elsewhere goes into kept_lab_roots);
      lab_root: the lab root whose identity is recorded or checked.
    type: path
  check_only:
    description: >-
      lab_root only; check a recorded identity and record nothing (preflight_gate, before
      anything changes; nothing to check without a record or an identity).
    type: bool
    default: false
  components:
    description: init only; the components section of the host profile.
    type: dict
    default: {}
  access:
    description: init only; the access section of the host profile (listeners, firewall manager, session).
    type: dict
    default: {}
  pkg_manager:
    description: init only; the package manager whose package list is recorded.
    type: str
    choices: [apt, dnf, zypper, pacman]
  managed_files:
    description: init only; files pinka writes or edits, recorded with their content when they existed.
    type: list
    elements: path
    default: []
  originals:
    description: >-
      init only; managed files that bootstrap changed before the record existed, mapped to the
      copy it kept of the original (an empty file named <copy>.absent: there was none).
    type: dict
    default: {}
  kept_accounts:
    description: >-
      init only; the kept-accounts file an uninstall without --purge-data wrote: the accounts
      and groups it kept with the lab's data, taken over by init.
    type: path
    default: /var/lib/pinka/kept-accounts.json
  accounts:
    description: unlock only; the kept accounts the calling role manages.
    type: list
    elements: str
    default: []
  added:
    description: >-
      add only; the items to merge: components (name to true), packages, holds, accounts,
      groups, tailscale_serve, repo_keys, incus_objects, closed_access, paths (directories
      pinka created outside its own paths, removed by uninstall when empty) (lists of names),
      memberships ({user, group}), keys ({user, key}), changed (setting to its value
      before pinka changed it; the first value recorded stays) and incus_preexisting_networks
      (the networks an Incus pinka did not install had before; written once). remove only; closed_access,
      the listeners reachable again.
    type: dict
    default: {}
author: pinka
"""

SCHEMA_VERSION = 1
LIST_KEYS = (
    "packages",
    "holds",
    "accounts",
    "groups",
    "tailscale_serve",
    "repo_keys",
    "incus_objects",
    "closed_access",
    "paths",
)
# Settings pinka changes, with their value before the first change.
CHANGED = "changed"
# Lists written once: the first value stays.
ONCE_KEYS = ("incus_preexisting_networks",)
PAIR_KEYS = {"memberships": ("user", "group"), "keys": ("user", "key")}
PACKAGE_LIST = {
    "apt": ["dpkg-query", "-W", "-f", "${Package}\t${Version}\t${db:Status-Status}\n"],
    "dnf": ["rpm", "-qa", "--qf", "%{NAME}\t%{EPOCH}:%{VERSION}-%{RELEASE}\n"],
    "zypper": ["rpm", "-qa", "--qf", "%{NAME}\t%{EPOCH}:%{VERSION}-%{RELEASE}\n"],
    "pacman": ["pacman", "-Q"],
}
UNITS = ["systemctl", "list-unit-files", "--no-legend", "--plain", "--state"]
# What an uninstall without --purge-data kept with the lab's data
# (pinka_uninstall's NAMES["kept_accounts"]), and the shadow database the
# undoing of its lock reads.
KEPT_ACCOUNTS = "/var/lib/pinka/kept-accounts.json"
SHADOW = "/etc/shadow"
# The only items state=remove takes out: listeners reachable again.
REMOVABLE = "closed_access"
ONE_WAY = "install_path"
MAX_FILE_BYTES = 65536

RunCommand = Callable[[Sequence[str]], tuple[int, str, str]]


# --- The lab root's identity: the same text in preflight, the install record module,
# uninstall and doctor (a test compares them). A lab root is the one pinka recorded when
# the install record's ``lab_root`` names its path, where its symbolic links led, whether
# it was a mount point (``/proc/self/mountinfo``), and the id of the marker pinka wrote
# inside it; the mount's source and type are recorded for messages.
LAB_ROOT_MARKER = ".pinka-lab-root"
LAB_ROOT_MARKER_MAX = 4096  # bytes: a longer file is no marker pinka wrote
LAB_ROOT_MOUNTINFO = "/proc/self/mountinfo"
# What to do about a directory or link on the way that is not root's alone (the remediations).
LAB_ROOT_OWNERSHIP_ADVICE = (
    "give each directory or link on the way that a problem names to root (chown -h root) and "
    "take group's and others' write access from each such directory (chmod go-w), but only "
    "where no other account needs to write (never /tmp or another account's home: a lab root "
    "cannot stay below one), and only once you have checked what each such directory holds and "
    "where each such link leads, since another account could have changed them (or remove such "
    "a link and make it again as root)"
)
LAB_ROOT_ID = re.compile(r"[0-9a-f]{32}")
LAB_ROOT_ESCAPE = re.compile(r"\\([0-7]{3})")


def lab_root_path(path: str) -> str:
    """An absolute path normalized one way everywhere (``//`` at the start included)."""
    norm = posixpath.normpath(path)
    return "/" + norm.lstrip("/") if norm.startswith("/") else norm


def lab_root_mounts(text: str) -> list[dict[str, str]]:
    """The mounts of a mountinfo text, in the table's order, escapes decoded.

    Each has the mount's id and its parent's, its root within its file system, its point,
    major:minor, type and source.
    """
    mounts = []
    for line in text.splitlines():
        fields = line.split(" ")
        if "-" not in fields[6:]:  # six fixed fields, optional ones, then "-"
            continue
        rest = fields[fields.index("-", 6) + 1 :]
        mounts.append(
            {
                "id": fields[0],
                "parent": fields[1],
                "major_minor": fields[2],
                "root": LAB_ROOT_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), fields[3]),
                "point": LAB_ROOT_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), fields[4]),
                "fstype": rest[0] if rest else "",
                "source": LAB_ROOT_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), rest[1])
                if len(rest) > 1
                else "",
            }
        )
    return mounts


def _lab_root_holds(point: str, real: str) -> bool:
    return real == point or real.startswith(point.rstrip("/") + "/")


def _lab_root_self_bind(mount: Mapping[str, str], below: Mapping[str, str]) -> bool:
    """Whether a mount is a directory of the mount below bound onto itself (same content)."""
    if mount["major_minor"] != below["major_minor"] or not _lab_root_holds(
        below["point"], mount["point"]
    ):
        return False
    inner = mount["point"][len(below["point"].rstrip("/")) :] or "/"
    return lab_root_path(below["root"].rstrip("/") + inner) == lab_root_path(mount["root"])


def lab_root_holding_mount(mounts: Sequence[Mapping[str, str]], real: str) -> dict[str, str]:
    """The mount a lookup of ``real`` reaches, following the mount tree (not the line order).

    From the one root mount down: of a mount's children whose points hold ``real``, the one with
    the shortest point covers the others (one mounted deeper first, then covered, keeps the same
    parent), and a mount stacked on the same point lies over the one below. A directory bound
    onto itself (uninstall's read-only guard, for one) shows the same content, so it is passed
    through: it neither makes ``real`` a mount point nor hides the mount below. A table without
    exactly one root mount, or with an id twice on the way down, gives nothing (undecided).
    """
    ids = {m["id"] for m in mounts}
    roots = [m for m in mounts if m["point"] == "/" and m["parent"] not in ids]
    if len(roots) != 1 or sum(1 for m in mounts if m["id"] == roots[0]["id"]) > 1:
        return {}
    found, shown = roots[0], roots[0]
    walked = {found["id"]}
    while True:
        children = [
            m
            for m in mounts
            if m["parent"] == found["id"] and m is not found and _lab_root_holds(m["point"], real)
        ]
        if not children:
            return dict(shown)
        found = min(children, key=lambda m: len(m["point"]))
        if found["id"] in walked or sum(1 for m in mounts if m["id"] == found["id"]) > 1:
            return {}  # an id twice on the way down: never followed in a loop
        walked.add(found["id"])
        if not _lab_root_self_bind(found, shown):
            shown = found


def lab_root_link_problems(
    path: str,
    look: Callable[[str], Mapping[str, object] | None],
    max_links: int = 40,
    creating: bool = False,
) -> list[str]:
    """Which directories and symbolic links on the way to ``path`` are not safe (empty: none).

    The path is followed as a lookup follows it, links in link targets included. Every directory
    the lookup passes through, on the way to the lab root and to every link's target, must be
    root's and writable by neither group nor others, and every link root's: otherwise another
    account could put another directory or link in the lab root's place. A directory on the way
    that does not exist or cannot be looked at is named too, and the walk ends there. The last
    part is not judged: it is the lab root (the identity check names it when it is gone).

    Args:
        path: The configured lab root (``lab_root_path``).
        look: A path's ``link`` (its target, or None for no link), ``root`` (root's) and ``mode``
            (permission bits), not following a link; None when it does not exist.
        max_links: Links followed at most (a loop ends there).
        creating: The lab root may still be created (preflight without a recorded identity, and
            the install record module's check mode): a part on the way that ``look`` gives None
            for (it does not exist, cannot be looked at, or is a link's missing target) ends the
            walk without a problem, unless a ``..`` follows it: a lookup cannot pass a directory
            that does not exist, while the layout role, which creates the missing ones, would
            fold the ``..`` and create another one. The recording judges the rest once the
            layout role has run.

    Returns:
        Each unsafe directory or link, named.
    """
    problems: list[str] = []
    rest = [p for p in path.split("/") if p not in ("", ".")]
    done, links = "/", 0
    while rest:
        holder = look(done)
        mode = (holder or {}).get("mode")
        if not (holder or {}).get("root") or not isinstance(mode, int) or mode & 0o022:
            problems.append(
                f"{done}, on the way to {path}, is not root's alone (root's and writable by "
                "neither group nor others)"
            )
        here = lab_root_path(posixpath.join(done, rest.pop(0)))
        info = look(here)
        if info is None:
            # A directory on the way, not the last part; one still to be created only when no
            # ".." follows it.
            if rest and (not creating or ".." in rest):
                problems.append(
                    f"{here}, on the way to {path}, does not exist or cannot be looked at"
                )
            break
        target = info.get("link")
        if not isinstance(target, str):
            done = here
            continue
        links += 1
        if links > max_links:
            problems.append(f"more than {max_links} symbolic links lead to {path}")
            break
        if not info.get("root"):
            problems.append(f"the symbolic link {here} is not root's")
        rest = [p for p in target.split("/") if p not in ("", ".")] + rest
        if target.startswith("/"):
            done = "/"
    return list(dict.fromkeys(problems))


def lab_root_marker_id(text: str | None) -> str | None:
    """The id in a marker's text, or None when it is no marker pinka writes."""
    if text is None or len(text.encode("utf-8", "surrogateescape")) > LAB_ROOT_MARKER_MAX:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    ident = data.get("id")
    return ident if isinstance(ident, str) and LAB_ROOT_ID.fullmatch(ident) else None


def lab_root_problems(
    recorded: object,
    path: str,
    real: str,
    mounts: Sequence[Mapping[str, str]] | None,
    marker: tuple[str | None, str],
) -> list[str]:
    """What makes the lab root at ``path`` another than the one recorded (empty: the same).

    Args:
        recorded: The install record's ``lab_root``.
        path: The configured lab root (``lab_root_path``).
        real: The same path with every symbolic link followed.
        mounts: The mount table (``lab_root_mounts``), or None when it cannot be read.
        marker: The marker's id (None when there is none pinka wrote) and why there is none.

    Returns:
        Each difference, named.
    """
    if (
        not isinstance(recorded, Mapping)
        or not all(isinstance(recorded.get(k), str) for k in ("path", "real", "id"))
        or not isinstance(recorded.get("mount_point"), bool)
    ):
        return ["the install record's lab_root entry is damaged"]
    if recorded.get("purging") is True:
        return [
            "an uninstall with --purge-data was deleting it and did not finish: run the "
            "uninstall again with --purge-data"
        ]
    problems = []
    if path != recorded["path"]:
        problems.append(f"the install record names the lab root {recorded['path']}")
    if real != recorded["real"]:
        problems.append(
            f"its symbolic links lead to {real}, and to {recorded['real']} when pinka recorded it"
        )
    found = recorded.get("mount")
    mount: Mapping[str, object] = found if isinstance(found, Mapping) else {}
    was = " ".join(str(mount.get(k) or "") for k in ("fstype", "source")).strip()
    if mounts is None:
        problems.append(f"the mount table ({LAB_ROOT_MOUNTINFO}) cannot be read")
    elif not lab_root_holding_mount(mounts, real):
        problems.append(
            f"the mount table ({LAB_ROOT_MOUNTINFO}) does not lead to it from one root mount "
            "(run this on the host itself, not in a chroot)"
        )
    else:
        now = lab_root_holding_mount(mounts, real).get("point") == real
        if now and not recorded["mount_point"]:
            problems.append(f"{real} is a mount point now, and was none when pinka recorded it")
        if not now and recorded["mount_point"]:
            problems.append(
                f"{real} is no mount point now, and was one when pinka recorded it"
                f"{f' ({was})' if was else ''}: is its file system mounted?"
            )
    ident, why = marker
    if ident is None:
        problems.append(f"its marker {LAB_ROOT_MARKER} is {why}")
    elif ident != recorded["id"]:
        problems.append(f"its marker {LAB_ROOT_MARKER} is another lab's")
    return problems


# --- end of the lab root's identity


def utc_now() -> str:
    """The current time, UTC ISO 8601 with Z.

    The module runs on the target's Python, which is 3.9 in the check-mode
    containers of the Red Hat family: ``datetime.UTC`` needs 3.11.
    """
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: UP017


def parse_packages(text: str) -> dict[str, str]:
    """Parse ``name<whitespace>version`` lines; rpm's ``(none):`` epoch is dropped.

    A package dpkg lists for its configuration only (state ``config-files``:
    removed, not purged) is not installed: an uninstall leaves such packages,
    and the next install's record must not take them for the host's own.

    Args:
        text: The package manager's listing, on dpkg with each package's state.

    Returns:
        Package names and versions.
    """
    found: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and "config-files" not in parts[2:]:  # noqa: PLR2004 - name, version
            found[parts[0]] = parts[1].replace("(none):", "")
    return found


def parse_units(text: str) -> list[str]:
    """The unit names of ``systemctl list-unit-files --no-legend --plain``."""
    return sorted(line.split()[0] for line in text.splitlines() if line.split())


def empty_added() -> dict[str, Any]:
    """The ``added`` part of a new record."""
    return {"components": {}, CHANGED: {}, **{key: [] for key in (*LIST_KEYS, *PAIR_KEYS)}}


def file_mode(path: str) -> dict[str, str]:
    """A managed file's mode, owner and group (the names, or the numbers without one)."""
    info = os.lstat(path)
    try:
        owner = pwd.getpwuid(info.st_uid).pw_name
    except KeyError:
        owner = str(info.st_uid)
    try:
        group = grp.getgrgid(info.st_gid).gr_name
    except KeyError:
        group = str(info.st_gid)
    return {"mode": f"{stat.S_IMODE(info.st_mode):04o}", "owner": owner, "group": group}


# What marks pinka's own on a host: its header, in a file named after it, and
# the names of its units. Not the header alone: an uninstall without a usable
# record leaves files of the distribution that pinka had written.
OWN_NAME = "pinka"
OWN_HEADER = "# Managed by pinka ("


def provisioned_before(preexisting: Mapping[str, Any]) -> bool:
    """Whether pinka's own items are among what existed when the record was written.

    Decided by what is on the host, never by how far an earlier run came: a run
    that stopped at the play's checks, before the record, provisioned nothing,
    and the next run is still the first install. Once the base role is through,
    journald's drop-in with pinka's header is there.

    Args:
        preexisting: What :func:`gather` read, or a record's ``preexisting``.

    Returns:
        True when pinka provisioned the host before the record existed, and
        when the record lacks what this is decided by.
    """
    files, units = preexisting.get("files"), preexisting.get("units_enabled")
    if not isinstance(files, Mapping) or not isinstance(units, list):
        return True
    return any(
        OWN_NAME in posixpath.basename(str(path)) and OWN_HEADER in str(text)
        for path, text in files.items()
    ) or any(str(unit).startswith(f"{OWN_NAME}-") for unit in units)


def known_access(record: Mapping[str, Any]) -> dict[str, Any]:
    """The access to the host before pinka, as far as the record can say it.

    A legacy record says nothing: the access it lists is pinka's own. But an
    earlier version marked a record legacy, too, when the first run had stopped
    before the record: nothing of pinka's was there yet, so the access is the
    host's own and stays kept. The rest of such a record decides nothing, as
    with any legacy one: the roles noted less while it was marked.
    """
    preexisting = record.get("preexisting") or {}
    if record.get("legacy") and provisioned_before(preexisting):
        return {}
    return dict(preexisting.get("access") or {})


def read_file(path: str) -> str | None:
    """A managed file's text, or a note when it is too large or not text."""
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        return f"<unreadable: {exc.strerror}>"
    if len(raw) > MAX_FILE_BYTES:
        return f"<larger than {MAX_FILE_BYTES} bytes, not kept>"
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return "<not UTF-8 text, not kept>"


def gather(
    run: RunCommand,
    pkg_manager: str,
    managed_files: Sequence[str],
    originals: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read the host's state for a new record.

    Args:
        run: Runs a command, returning ``(rc, stdout, stderr)``.
        pkg_manager: ``apt``, ``dnf``, ``zypper`` or ``pacman``.
        managed_files: Files pinka writes or edits.
        originals: Managed files bootstrap changed before the record existed,
            with the copy it kept of each original (``<copy>.absent``: there
            was none).

    Returns:
        ``packages``, ``units_enabled``, ``units_masked``, ``users``,
        ``groups``, ``files`` and ``file_modes``.

    Raises:
        RuntimeError: If the package list cannot be read.
    """
    rc, out, err = run(PACKAGE_LIST[pkg_manager])
    if rc != 0:
        raise RuntimeError(f"cannot list the installed packages: {err.strip()}")
    units: dict[str, list[str]] = {}
    for state in ("enabled", "masked"):
        rc, out_units, _ = run([*UNITS, state])
        units[state] = parse_units(out_units) if rc == 0 else []
    files, modes = {}, {}
    for path in managed_files:
        source = (originals or {}).get(path, path)
        if source != path and os.path.lexists(f"{source}.absent"):
            continue
        if not os.path.lexists(source):
            source = path
        if os.path.lexists(source):
            files[path] = read_file(source)
            modes[path] = file_mode(source)
    return {
        "packages": parse_packages(out),
        "units_enabled": units["enabled"],
        "units_masked": units["masked"],
        "users": [p.pw_name for p in pwd.getpwall()],
        "groups": {g.gr_name: list(g.gr_mem) for g in grp.getgrall()},
        "files": files,
        "file_modes": modes,
    }


def read_kept(path: str) -> dict[str, Any] | None:
    """The kept-accounts file, or None when there is none.

    Raises:
        ValueError: If the file is no regular file of this process's user
            (root on a host) that only it can write, or not a JSON object.
    """
    if not os.path.lexists(path):
        return None
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(
            f"{path} is no regular file of root's that only root can write: check it, then "
            "delete it or make it root's (chown root:root, chmod 0600)"
        )
    with Path(path).open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def noted(kept: Mapping[str, Any], key: str, ident: str) -> list[dict[str, Any]]:
    """The kept accounts or groups that still exist with the noted ID (``uid``, ``gid``)."""
    found = []
    for entry in kept.get(key) or []:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str):
            continue
        try:
            now = (
                pwd.getpwnam(entry["name"]).pw_uid
                if ident == "uid"
                else grp.getgrnam(entry["name"]).gr_gid
            )
        except KeyError:
            continue
        if str(now) == str(entry.get(ident)):
            found.append(dict(entry))
    return found


def shadow_entry(name: str) -> list[str]:
    """An account's fields in the shadow database (password, ..., expire at 6), or []."""
    text = Path(SHADOW).read_text(encoding="utf-8")
    for line in text.splitlines():
        fields = line.split(":")
        if fields[0] == name:
            return fields[1:]
    return []


def undo_lock(
    run: RunCommand, entry: Mapping[str, Any], lock: Mapping[str, Any], *, check_mode: bool
) -> bool:
    """Undo uninstall's lock of a kept account, where the account still carries it.

    The login shell and the expiry come back as noted; the password is
    unlocked only where uninstall locked it. An account whose shell or
    expiry is no longer the lock's (someone changed it since) is left as it
    is.

    Returns:
        Whether the account changed (in check mode: would change).

    Raises:
        RuntimeError: If usermod fails.
    """
    name = str(entry["name"])
    shell = pwd.getpwnam(name).pw_shell
    shadow = shadow_entry(name) + [""] * 7
    if (shell, shadow[6]) != (str(lock.get("shell")), str(lock.get("expire"))):
        return False
    before_shell, before_expire = str(entry.get("shell") or ""), str(entry.get("expire") or "")
    unlock = bool(entry.get("password_locked")) and shadow[0].startswith("!")
    if (shell, shadow[6]) == (before_shell, before_expire) and not unlock:
        return False
    if check_mode:
        return True
    argv = ["usermod", "-s", before_shell, "-e", before_expire]
    rc, out, err = run([*argv, *(["-U"] if unlock else []), name])
    if rc != 0:
        raise RuntimeError(
            f"cannot undo the lock of the kept account {name}: {(err or out).strip()}"
        )
    return True


def take_over(kept: Mapping[str, Any] | None) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
    """The kept accounts and groups that are pinka's again: those with the noted UID or GID.

    Args:
        kept: The kept-accounts file, or None.

    Returns:
        ``accounts``, ``groups`` (pinka's own) and ``component_groups``
        (Docker's or Incus's), the names taken over; and the notes of the
        accounts, for state=unlock.
    """
    taken: dict[str, list[str]] = {"accounts": [], "groups": [], "component_groups": []}
    if not kept:
        return taken, []
    notes = noted(kept, "accounts", "uid")
    taken["accounts"] = [e["name"] for e in notes]
    for entry in noted(kept, "groups", "gid"):
        key = "component_groups" if entry.get("component") else "groups"
        taken[key].append(entry["name"])
    return {k: sorted(v) for k, v in taken.items()}, notes


def keep_notes(
    record: dict[str, Any], kept: Mapping[str, Any], notes: Sequence[Mapping[str, Any]]
) -> None:
    """Put the taken accounts' notes into the record (``kept_accounts``).

    The note file's entry of an account wins over the record's: the later
    uninstall noted it.
    """
    if not notes:
        return
    part = record.setdefault(
        "kept_accounts", {"lock": dict(kept.get("lock") or {}), "accounts": []}
    )
    newer = {e["name"] for e in notes}
    part["accounts"] = [e for e in part["accounts"] if str(e.get("name")) not in newer] + [
        dict(e) for e in notes
    ]
    part["accounts"].sort(key=lambda e: str(e.get("name")))


def unlock(
    params: Mapping[str, Any],
    record: dict[str, Any] | None,
    *,
    check_mode: bool,
    run: RunCommand,
) -> dict[str, Any]:
    """Undo uninstall's lock of the kept accounts a role names; their notes leave the record.

    Returns:
        ``changed``, ``record``, ``exists`` and ``unlocked`` (the accounts
        whose lock is undone; in check mode, would be).

    Raises:
        ValueError: If the record is missing (outside check mode).
        RuntimeError: If usermod fails.
    """
    path = str(params["path"])
    if record is None:
        if check_mode:
            return {"changed": False, "record": {}, "exists": False, "unlocked": []}
        raise ValueError(f"{path} does not exist; the install_record role writes it first")
    names = {str(n) for n in params.get("accounts") or []}
    part = record.get("kept_accounts") or {}
    lock = part.get("lock") or {}
    left, unlocked, handled = [], [], False
    for entry in part.get("accounts") or []:
        name = str(entry.get("name"))
        if name not in names:
            left.append(entry)
            continue
        handled = True
        try:
            uid = pwd.getpwnam(name).pw_uid
        except KeyError:
            continue  # gone since: nothing to undo
        if str(uid) == str(entry.get("uid")) and undo_lock(run, entry, lock, check_mode=check_mode):
            unlocked.append(name)
    if handled and not check_mode:
        if left:
            record["kept_accounts"]["accounts"] = left
        else:
            del record["kept_accounts"]
        write_record(path, record)
    return {"changed": handled, "record": record, "exists": True, "unlocked": sorted(unlocked)}


def build_record(
    *,
    components: Mapping[str, Any],
    found: Mapping[str, Any],
    legacy: bool,
    created_at: str,
    access: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble a new record.

    Args:
        components: The host profile's ``components``.
        access: The host profile's ``access``.
        found: What :func:`gather` read.
        legacy: Pinka provisioned the host before the record existed.
        created_at: UTC time.

    Returns:
        The record.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "created_at": created_at,
        "legacy": legacy,
        "preexisting": {
            "components": dict(components),
            "access": dict(access or {}),
            "packages": dict(sorted(found["packages"].items())),
            "units_enabled": sorted(found["units_enabled"]),
            "units_masked": sorted(found["units_masked"]),
            "users": sorted(found["users"]),
            "groups": {n: sorted(m) for n, m in sorted(found["groups"].items())},
            "files": dict(sorted(found["files"].items())),
            "file_modes": dict(sorted(found.get("file_modes", {}).items())),
        },
        "added": empty_added(),
    }


def merge_components(added: dict[str, Any], value: Mapping[str, Any] | None) -> bool:
    """Note the components pinka joined or installed (a flag once set stays).

    Args:
        added: The record's ``added`` part, changed in place.
        value: ``{component: true}``.

    Returns:
        Whether a component was new.
    """
    current = added.setdefault("components", {})
    new = False
    for name, flag in (value or {}).items():
        if flag and not current.get(name):
            current[name] = True
            new = True
    return new


def merge_changed(added: dict[str, Any], value: object) -> bool:
    """Note settings with their values before pinka changed them; the first value stays.

    Args:
        added: The record's ``added`` part, changed in place.
        value: ``{setting: value before}``, each value text or null.

    Returns:
        Whether a setting was new.

    Raises:
        ValueError: If ``value`` is not such a mapping.
    """
    if not isinstance(value, Mapping):
        raise ValueError(f"{CHANGED} needs a mapping of settings to their values before")
    settings = added.setdefault(CHANGED, {})
    new = False
    for name, before in value.items():
        if before is not None and not isinstance(before, str):
            raise ValueError(f"{CHANGED}: the value of {name} before must be text or null")
        if str(name) not in settings:
            settings[str(name)] = before
            new = True
    return new


def merge_once(added: dict[str, Any], key: str, value: object) -> bool:
    """Write a list of :data:`ONCE_KEYS` unless it is there; the first list stays.

    Returns:
        Whether it was written.
    """
    if key in added:
        return False
    if not isinstance(value, Sequence) or isinstance(value, str):
        raise ValueError(f"{key} needs a list of names")
    added[key] = sorted({str(item) for item in value})
    return True


def merge(record: dict[str, Any], items: Mapping[str, Any]) -> bool:
    """Merge items into ``record['added']``.

    Args:
        record: The record, changed in place.
        items: Items to add (see the module's ``added`` option).

    Returns:
        Whether anything was new.

    Raises:
        ValueError: If an item has an unknown kind or shape.
    """
    added = record.setdefault("added", empty_added())
    before = record.get("preexisting", {}).get("packages", {})
    changed = False
    for key, value in items.items():
        if key == "components":
            changed = merge_components(added, value) or changed
        elif key == CHANGED:
            changed = merge_changed(added, value) or changed
        elif key in ONCE_KEYS:
            changed = merge_once(added, key, value) or changed
        elif key in LIST_KEYS:
            names = added.setdefault(key, [])
            for item in value or []:
                text = str(item)
                if (key == "packages" and text in before) or text in names:
                    continue
                names.append(text)
                changed = True
            names.sort()
        elif key in PAIR_KEYS:
            fields = PAIR_KEYS[key]
            pairs = added.setdefault(key, [])
            for item in value or []:
                if not isinstance(item, Mapping) or sorted(item) != sorted(fields):
                    raise ValueError(f"{key} entries need exactly {', '.join(fields)}")
                entry = {f: str(item[f]) for f in fields}
                if entry not in pairs:
                    pairs.append(entry)
                    changed = True
            pairs.sort(key=lambda e: tuple(e[f] for f in fields))
        else:
            raise ValueError(f"unknown kind of item: {key}")
    return changed


def unmerge(record: dict[str, Any], items: Mapping[str, Any]) -> bool:
    """Take listeners that are reachable again out of ``record['added']['closed_access']``.

    Args:
        record: The record, changed in place.
        items: ``{"closed_access": [names]}``.

    Returns:
        Whether anything was removed.

    Raises:
        ValueError: For any other kind of item, or for ``install_path``, which
            once closed stays closed.
    """
    for key in items:
        if key != REMOVABLE:
            raise ValueError(f"state=remove takes only {REMOVABLE}, not {key}")
    names = record.setdefault("added", empty_added()).setdefault(REMOVABLE, [])
    changed = False
    for item in items.get(REMOVABLE) or []:
        text = str(item)
        if text == ONE_WAY:
            raise ValueError(f"{ONE_WAY} stays closed once closed")
        if text in names:
            names.remove(text)
            changed = True
    return changed


def read_record(path: str) -> dict[str, Any] | None:
    """Read the record, or None when there is none.

    Raises:
        ValueError: If the file is not a JSON object.
    """
    if not Path(path).exists():
        return None
    with Path(path).open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def write_record(path: str, record: Mapping[str, Any]) -> None:
    """Write the record atomically, readable by root only."""
    directory = Path(path).parent
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=directory, prefix=".install-record.")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, indent=2, sort_keys=True)
            handle.write("\n")
        tmp.chmod(0o600)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def init(
    params: Mapping[str, Any],
    record: dict[str, Any] | None,
    *,
    check_mode: bool,
    run: RunCommand,
) -> dict[str, Any]:
    """Write the record at the first install, and take over what an uninstall kept with the data.

    Returns:
        ``changed``, ``record``, ``exists``, ``taken_over`` and ``access``
        (:func:`known_access`).

    Raises:
        ValueError: If ``pkg_manager`` is missing or the kept-accounts file is not an object.
    """
    path = str(params["path"])
    kept_path = str(params.get("kept_accounts") or KEPT_ACCOUNTS)
    kept = read_kept(kept_path)
    taken, notes = take_over(kept)
    if record is not None:
        # An uninstall that did not finish kept the record: what it kept is added.
        if kept is not None:
            merge(record, {"accounts": taken["accounts"], "groups": taken["groups"]})
            keep_notes(record, kept, notes)
            keep_lab_roots(record, kept, params.get("pinka_root"))
            keep_incus(record, kept)
            if not check_mode:
                write_record(path, record)
                Path(kept_path).unlink()
        return {
            "changed": kept is not None,
            "record": record,
            "exists": True,
            "taken_over": taken,
            "access": known_access(record),
        }
    if not params.get("pkg_manager"):
        raise ValueError("state=init needs pkg_manager")
    found = gather(
        run,
        str(params["pkg_manager"]),
        params.get("managed_files") or [],
        params.get("originals") or {},
    )
    found = {
        **found,
        "users": [u for u in found["users"] if u not in taken["accounts"]],
        "groups": {
            g: m
            for g, m in found["groups"].items()
            if g not in taken["groups"] and g not in taken["component_groups"]
        },
    }
    record = build_record(
        components=params.get("components") or {},
        found=found,
        legacy=provisioned_before(found),
        created_at=utc_now(),
        access=params.get("access") or {},
    )
    record["added"]["accounts"] = list(taken["accounts"])
    record["added"]["groups"] = list(taken["groups"])
    if kept is not None:
        keep_notes(record, kept, notes)
        keep_lab_roots(record, kept, params.get("pinka_root"))
        keep_incus(record, kept)
    if not check_mode:
        write_record(path, record)
        if kept is not None:
            Path(kept_path).unlink()
    return {
        "changed": True,
        "record": record,
        "exists": not check_mode,
        "taken_over": taken,
        "access": known_access(record),
    }


def _ids(entries: object, key: str) -> list[int]:
    """The decimal IDs under ``key`` in a list of notes."""
    found = []
    for entry in entries if isinstance(entries, list) else []:
        value = entry.get(key) if isinstance(entry, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            found.append(value)
        elif isinstance(value, str) and value.isdecimal():
            found.append(int(value))
    return sorted(set(found))


def keep_lab_roots(record: dict[str, Any], kept: Mapping[str, Any], pinka_root: object) -> None:
    """Note the lab roots an uninstall kept elsewhere than this install's (``kept_lab_roots``).

    The kept-accounts file's lab root, when it is another path than this install's and is still
    there or not (moved away, its data may live on elsewhere), with its identity and the IDs of
    the accounts and groups kept with it; and the kept lab roots that file carried on from
    earlier installs. A lab root at this install's path is not noted (preflight refuses a kept
    one there; the operator moved one away to restore).
    """
    roots = [dict(r) for r in record.get("kept_lab_roots") or [] if isinstance(r, dict)]
    known = {lab_root_path(str(r.get("path"))) for r in roots}
    here = lab_root_path(pinka_root) if isinstance(pinka_root, str) else None
    candidates = [r for r in kept.get("kept_lab_roots") or [] if isinstance(r, dict)]
    if isinstance(kept.get("lab_root"), str):
        candidates.append(
            {
                "path": kept["lab_root"],
                "identity": kept.get("lab_root_identity"),
                "uids": _ids(kept.get("accounts"), "uid"),
                "gids": sorted(
                    set(_ids(kept.get("accounts"), "gid")) | set(_ids(kept.get("groups"), "gid"))
                ),
            }
        )
    for root in candidates:
        path = root.get("path")
        if not isinstance(path, str) or not path.startswith("/"):
            continue
        path = lab_root_path(path)
        if path == here or path in known:
            continue
        known.add(path)
        roots.append(
            {
                "path": path,
                "identity": root.get("identity")
                if isinstance(root.get("identity"), dict)
                else None,
                "uids": _ids([{"id": i} for i in root.get("uids") or []], "id"),
                "gids": _ids([{"id": i} for i in root.get("gids") or []], "id"),
            }
        )
    if roots:
        record["kept_lab_roots"] = roots


def keep_incus(record: dict[str, Any], kept: Mapping[str, Any]) -> None:
    """Take over what an uninstall noted of Incus.

    The pool and projects it left in Incus are recorded as pinka's again. That it removed
    pinka's own Incus and left its data is noted (``kept_incus_data``), so that preflight
    still knows whose data it is when this install stops before it installs Incus. A note
    from before ``incus_data`` existed does not say, and counts as if it did.
    """
    objects = kept.get("incus_objects")
    if isinstance(objects, list):
        merge(record, {"incus_objects": [o for o in objects if isinstance(o, str)]})
    if kept.get("incus_data", True) is True:
        record["kept_incus_data"] = True


def look(path: str) -> dict[str, object] | None:
    """A path's link target, whether it is this process's user's (root on a host), its mode."""
    try:
        info = os.lstat(path)
        link = str(Path(path).readlink()) if stat.S_ISLNK(info.st_mode) else None
    except OSError:
        return None
    return {"link": link, "root": info.st_uid == os.geteuid(), "mode": stat.S_IMODE(info.st_mode)}


def read_marker(root: str) -> tuple[str | None, str]:
    """The lab root's marker id, or None and why there is none.

    A marker counts only as a regular file of this process's user (root on a host) that only it
    can read and write.
    """
    marker = str(Path(root) / LAB_ROOT_MARKER)
    try:
        info = os.lstat(marker)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, f"unreadable ({exc.strerror})"
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        return None, "no regular file of root's that only root can read and write"
    try:
        fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as handle:
            text = handle.read(LAB_ROOT_MARKER_MAX + 1)
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"unreadable ({exc})"
    ident = lab_root_marker_id(text)
    return (ident, "") if ident else (None, "not a marker pinka wrote")


def write_marker(root: str, ident: str) -> None:
    """Write the marker inside the lab root: root's, 0600, never through a link."""
    marker = str(Path(root) / LAB_ROOT_MARKER)
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"schema_version": 1, "id": ident}, handle)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_mounts(path: str = LAB_ROOT_MOUNTINFO) -> list[dict[str, str]] | None:
    """The mount table, or None when it cannot be read."""
    try:
        with Path(path).open(encoding="utf-8", errors="surrogateescape") as handle:
            return lab_root_mounts(handle.read())
    except OSError:
        return None


def lab_root(
    params: Mapping[str, Any], record: dict[str, Any] | None, *, check_mode: bool
) -> dict[str, Any]:
    """Record the lab root's identity once, or check that the lab root is the recorded one.

    Returns:
        ``changed``, ``record`` and ``exists``.

    Raises:
        ValueError: If there is no record, or the lab root is not the one recorded, or cannot be
            recorded (a marker that is not pinka's, an unreadable mount table).
    """
    if not isinstance(params.get("pinka_root"), str) or not params["pinka_root"].startswith("/"):
        raise ValueError("state=lab_root needs pinka_root, an absolute path")
    check_only = bool(params.get("check_only"))
    if record is None:
        if check_mode or check_only:
            return {"changed": False, "record": {}, "exists": False}
        raise ValueError(
            f"{params['path']} does not exist; the install_record role writes it first"
        )
    if check_only and record.get("lab_root") is None:
        return {"changed": False, "record": record, "exists": True}
    path = lab_root_path(params["pinka_root"])
    real = os.path.realpath(path)
    mounts = read_mounts(str(params.get("mountinfo") or LAB_ROOT_MOUNTINFO))  # tests name a file
    marker = read_marker(path)
    recorded = record.get("lab_root")
    if recorded is not None:
        problems = lab_root_problems(recorded, path, real, mounts, marker)
        problems += lab_root_link_problems(path, look)
        if problems:
            raise ValueError(
                f"The lab root {path} is not the one pinka recorded: {'; '.join(problems)}. "
                "Nothing was changed. See docs/how-to/uninstall.md (the lab root)."
            )
        return {"changed": False, "record": record, "exists": True}
    if mounts is None:
        raise ValueError(f"cannot record the lab root {path}: {LAB_ROOT_MOUNTINFO} cannot be read")
    # In check mode the layout role has not created the research space: parts may be missing.
    links = lab_root_link_problems(path, look, creating=check_mode)
    if links:
        raise ValueError(
            f"cannot record the lab root {path}: {'; '.join(links)}. Nothing was recorded. Set "
            "pinka_root in the machine's host_vars file to a path below directories only root "
            f"can change, such as /srv/pinka; or {LAB_ROOT_OWNERSHIP_ADVICE}. Then run bootstrap "
            "again. See docs/how-to/uninstall.md (the lab root)."
        )
    ident, why = marker
    if ident is None and why != "missing":
        raise ValueError(
            f"cannot record the lab root {path}: its marker {LAB_ROOT_MARKER} is {why}"
        )
    holding = lab_root_holding_mount(mounts, real)
    if not holding:
        raise ValueError(
            f"cannot record the lab root {path}: {LAB_ROOT_MOUNTINFO} does not lead to it from "
            "one root mount (run this on the host itself, not in a chroot)"
        )
    record["lab_root"] = {
        "path": path,
        "real": real,
        "id": ident or secrets.token_hex(16),
        "mount_point": holding.get("point") == real,
        "mount": {k: holding.get(k, "") for k in ("point", "source", "fstype", "major_minor")},
        "recorded_at": utc_now(),
    }
    if not check_mode:
        if ident is None:
            write_marker(path, record["lab_root"]["id"])  # the marker first, then the record
        write_record(str(params["path"]), record)
    return {"changed": True, "record": record, "exists": True}


def run_module(params: Mapping[str, Any], *, check_mode: bool, run: RunCommand) -> dict[str, Any]:
    """Do what the module's parameters ask.

    Args:
        params: The module's parameters.
        check_mode: Ansible's check mode: nothing is written.
        run: Runs a command (init only).

    Returns:
        The result: ``changed``, ``record`` and ``exists``.

    Raises:
        ValueError: If the record is unreadable, missing for ``add`` or
            ``remove``, or an item is malformed.
        RuntimeError: If the host's state cannot be read.
    """
    path, state = str(params["path"]), str(params["state"])
    record = read_record(path)
    if state == "read":
        return {"changed": False, "record": record or {}, "exists": record is not None}
    if state == "init":
        return init(params, record, check_mode=check_mode, run=run)
    if state == "unlock":
        return unlock(params, record, check_mode=check_mode, run=run)
    if state == "lab_root":
        return lab_root(params, record, check_mode=check_mode)
    if record is None:
        if check_mode:
            return {"changed": False, "record": {}, "exists": False}
        raise ValueError(f"{path} does not exist; the install_record role writes it first")
    items = params.get("added") or {}
    changed = unmerge(record, items) if state == "remove" else merge(record, items)
    if changed and not check_mode:
        write_record(path, record)
    return {"changed": changed, "record": record, "exists": True}


def main() -> None:  # pragma: no cover - exercised on hosts
    """Run the module."""
    from ansible.module_utils.basic import AnsibleModule  # noqa: PLC0415 - only on the host

    module = AnsibleModule(
        argument_spec={
            "path": {"type": "path", "default": "/var/lib/pinka/install-record.json"},
            "state": {
                "type": "str",
                "choices": ["init", "add", "remove", "unlock", "lab_root", "read"],
                "default": "read",
            },
            "pinka_root": {"type": "path"},
            "check_only": {"type": "bool", "default": False},
            "components": {"type": "dict", "default": {}},
            "access": {"type": "dict", "default": {}},
            "pkg_manager": {"type": "str", "choices": sorted(PACKAGE_LIST)},
            "managed_files": {"type": "list", "elements": "path", "default": []},
            "originals": {"type": "dict", "default": {}},
            "kept_accounts": {"type": "path", "default": KEPT_ACCOUNTS},
            "accounts": {"type": "list", "elements": "str", "default": []},
            "added": {"type": "dict", "default": {}},
        },
        supports_check_mode=True,
    )

    def run(argv: Sequence[str]) -> tuple[int, str, str]:
        rc, out, err = module.run_command(list(argv))
        return int(rc), str(out), str(err)

    try:
        result = run_module(module.params, check_mode=module.check_mode, run=run)
    except (OSError, ValueError, RuntimeError) as exc:
        module.fail_json(msg=str(exc))
        return
    module.exit_json(**result)


if __name__ == "__main__":
    main()
