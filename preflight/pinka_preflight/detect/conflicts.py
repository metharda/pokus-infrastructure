"""Conflicting software and host state.

Each conflict has a severity: ``blocking`` (the host is unsupported),
``needs_action`` (the operator can fix it, then re-run) or ``warning``.
Informational findings (an active firewall manager, the MAC system) are
recorded separately and are not conflicts. Components that may exist before
pinka (Docker Engine, Tailscale, LXD, Podman) are judged in ``components``.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from pinka_preflight.detect.units import runs
from pinka_preflight.fs import FileSystem
from pinka_preflight.runner import Runner

MANAGED_MARKER = "Managed by pinka"
VM_REMEDIATION = (
    "Run a supported distribution in a VM on this host (vm provider) and install the lab "
    "inside it; see docs/providers/vm.md."
)
# What an uninstall without --purge-data kept with the lab's data
# (the uninstall module's NAMES["kept_accounts"]).
KEPT_ACCOUNTS = "/var/lib/pinka/kept-accounts.json"
PATH_MAX = 4096  # Linux: a longer path is not resolved
PKG_PROCESSES = frozenset(
    {"apt", "apt-get", "dpkg", "unattended-upgr", "dnf", "dnf5", "yum", "rpm", "zypper", "pacman"}
)
# The daemon of unattended-upgrades.service: it waits for the host's shutdown to
# stop a running upgrade or start one, always as a process of its own, and holds
# no package operation itself. The kernel cuts its name to the same 15 characters
# as that of unattended-upgrade, which does the upgrades, so only the command
# line tells them apart.
IDLE_DAEMON = ("unattended-upgrade-shutdown", "--wait-for-signal")


@dataclass
class Conflict:
    """One conflict.

    Attributes:
        id: Stable identifier.
        severity: ``blocking``, ``needs_action`` or ``warning``.
        message: What was found.
        remediation: What the operator should do.
    """

    id: str
    severity: str
    message: str
    remediation: str


@dataclass
class ConflictReport:
    """Conflicts and informational findings.

    Attributes:
        conflicts: Conflicts in detection order.
        firewall_manager: Active firewall manager (``firewalld`` or ``ufw``), if any.
        firewall_backend: Backend the firewall role will use.
        infos: Informational findings.
    """

    conflicts: list[Conflict] = field(default_factory=list)
    firewall_manager: str | None = None
    firewall_backend: str = "nftables"
    infos: list[str] = field(default_factory=list)


UFW_ENABLED_RE = re.compile(r"\s*(?:export\s+)?ENABLED=([^\s;]*)")


def _active(runner: Runner, unit: str) -> bool:
    res = runner.run(["systemctl", "is-active", unit])
    return res.stdout.strip() == "active"


def _ufw_active(fs: FileSystem, runner: Runner) -> bool:
    """Ufw filters now and after the next boot.

    ``ufw.service`` alone says less. Ubuntu starts it on every host, and with ufw
    turned off it loads nothing and stays active all the same. Only ufw itself can
    tell whether its rules are loaded; it answers root alone, so without root its
    service has to do. Its rules load at boot when ``ufw.conf`` turns it on (read
    here as the service's shell reads it) and the service is enabled, which
    ``ufw enable`` does not do. In every other case pinka's own table filters.
    """
    value = ""
    for line in (fs.read_text("/etc/ufw/ufw.conf") or "").splitlines():
        match = UFW_ENABLED_RE.match(line)
        if match:
            value = match.group(1).strip("\"'")
    if value not in ("yes", "YES"):
        return False
    if runner.run(["systemctl", "is-enabled", "ufw"]).stdout.strip() != "enabled":
        return False
    status = runner.run(["ufw", "status"]).stdout.splitlines()[:1]
    return status == ["Status: active"] or (not status and _active(runner, "ufw"))


def _docker_desktop(fs: FileSystem, runner: Runner) -> str | None:
    if fs.glob("/mnt/wsl/docker-desktop*"):
        return "/mnt/wsl/docker-desktop* exists"
    docker = runner.which("docker")
    if docker and docker.startswith("/mnt/wsl/"):
        return f"docker on PATH resolves into /mnt/wsl ({docker})"
    if docker:
        res = runner.run(["docker", "context", "ls", "--format", "{{.Name}}"])
        if res.ok and "desktop-linux" in res.stdout.split():
            return "docker context desktop-linux exists"
    target = fs.readlink("/var/run/docker.sock")
    if target and target.startswith("/mnt/wsl"):
        return "/var/run/docker.sock links into /mnt/wsl"
    return None


def _immutable(fs: FileSystem, os_id: str) -> str | None:
    if fs.exists("/run/ostree-booted"):
        return "image-based OS (/run/ostree-booted)"
    if fs.exists("/etc/NIXOS"):
        return "NixOS (/etc/NIXOS)"
    if os_id == "ubuntu-core" or (fs.is_dir("/writable") and os_id.startswith("ubuntu-core")):
        return "Ubuntu Core"
    if fs.exists("/usr/sbin/transactional-update"):
        for line in (fs.read_text("/proc/mounts") or "").splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[1] == "/" and "ro" in parts[3].split(","):  # noqa: PLR2004
                return "transactional-update with a read-only root"
    return None


def _musl(fs: FileSystem, runner: Runner) -> bool:
    if fs.glob("/lib/ld-musl-*"):
        return True
    res = runner.run(["ldd", "--version"])
    return "musl" in (res.stdout + res.stderr).lower()


def _waits_for_shutdown(fs: FileSystem, pid: str) -> bool:
    """Whether a process is surely the idle daemon of unattended-upgrades.service.

    False for a command line that is unreadable, empty or of any other form.
    """
    script, option = IDLE_DAEMON
    # Run through its shebang: the interpreter, the script, its only option.
    argv = (fs.read_text(f"/proc/{pid}/cmdline") or "").split("\0")
    return (
        argv[2:] == [option, ""]  # each ends with a NUL
        and posixpath.basename(argv[0]).startswith("python3")
        and posixpath.basename(argv[1]) == script
    )


def _package_manager_busy(fs: FileSystem) -> str | None:
    # TODO(verify): detection of an incomplete dnf transaction
    # needs the current dnf/dnf5 history output
    # format; until verified, only running package-manager processes are found.
    if fs.listdir("/var/lib/dpkg/updates"):
        return "dpkg was interrupted (/var/lib/dpkg/updates is not empty)"
    if fs.exists("/var/lib/pacman/db.lck"):
        return "pacman database lock /var/lib/pacman/db.lck exists"
    pid = fs.read_first_line("/run/zypp.pid")
    if pid and pid.isdigit() and fs.is_dir(f"/proc/{pid}"):
        return f"zypper is running (pid {pid})"
    for entry in fs.listdir("/proc"):
        if entry.isdigit():
            comm = fs.read_first_line(f"/proc/{entry}/comm")
            if comm in PKG_PROCESSES and not _waits_for_shutdown(fs, entry):
                return f"package manager process {comm} is running (pid {entry})"
    return None


def _unreadable_process(fs: FileSystem) -> str | None:
    """The first process that exists but whose name cannot be read, by its PID."""
    for entry in fs.listdir("/proc"):
        if (
            entry.isdigit()
            and fs.read_first_line(f"/proc/{entry}/comm") is None
            and fs.is_dir(f"/proc/{entry}")  # it did not just end
        ):
            return entry
    return None


def detect_conflicts(
    fs: FileSystem,
    runner: Runner,
    *,
    env_class: str,
    os_id: str,
    systemd_pid1: bool,
    gpu_linux_driver_in_wsl: bool,
    adopt_incus: bool,
) -> ConflictReport:
    """Detect every conflict and informational finding.

    Args:
        fs: Filesystem view.
        runner: Command runner.
        env_class: Environment class.
        os_id: ``ID`` from os-release.
        systemd_pid1: PID 1 is systemd.
        gpu_linux_driver_in_wsl: A Linux NVIDIA driver exists inside WSL.
        adopt_incus: ``--adopt-incus`` was given.

    Returns:
        Conflicts and informational findings.
    """
    report = ConflictReport()
    add = report.conflicts.append
    found = _docker_desktop(fs, runner)
    if found:
        add(
            Conflict(
                "docker_desktop_wsl",
                "blocking",
                f"Docker Desktop WSL integration detected: {found}",
                "Turn off Docker Desktop's WSL integration for this distribution in Docker "
                "Desktop's settings, then re-run preflight.",
            )
        )
    if runner.run(["snap", "list", "docker"]).ok:
        add(
            Conflict(
                "snap_docker",
                "blocking",
                "Docker is installed as a snap",
                "Remove the snap ('snap remove docker'); the lab installs Docker Engine itself.",
            )
        )
    for unit in ("firewalld", "ufw"):
        active = _ufw_active(fs, runner) if unit == "ufw" else _active(runner, unit)
        if report.firewall_manager is None and active:
            report.firewall_manager = unit
            report.firewall_backend = unit
            report.infos.append(f"{unit} is active; the firewall role integrates with it")
    immutable = _immutable(fs, os_id)
    if immutable:
        add(
            Conflict(
                "immutable_os",
                "blocking",
                f"Unsupported image-based OS: {immutable}",
                VM_REMEDIATION,
            )
        )
    if not systemd_pid1 and env_class != "wsl2":
        add(Conflict("non_systemd_init", "blocking", "PID 1 is not systemd", VM_REMEDIATION))
    if _musl(fs, runner):
        add(Conflict("musl_libc", "blocking", "The C library is musl, not glibc", VM_REMEDIATION))
    busy = _package_manager_busy(fs)
    if busy:
        add(
            Conflict(
                "package_manager_busy",
                "needs_action",
                busy,
                "Wait for the running package operation to finish or complete the interrupted one "
                "(for example 'dpkg --configure -a'), then re-run preflight.",
            )
        )
    elif unreadable := _unreadable_process(fs):
        add(
            Conflict(
                "package_manager_busy",
                "needs_action",
                f"process {unreadable} cannot be read, so a running package operation cannot be "
                "ruled out",
                "Run preflight with sudo.",
            )
        )
    if gpu_linux_driver_in_wsl:
        add(
            Conflict(
                "linux_nvidia_driver_in_wsl",
                "blocking",
                "A Linux NVIDIA kernel driver is installed inside WSL",
                "Remove the Linux NVIDIA driver packages from this WSL distribution; WSL uses the "
                "Windows NVIDIA driver through /dev/dxg. Never install a Linux NVIDIA driver "
                "in WSL.",
            )
        )
    if (
        runner.which("incus")
        and fs.listdir("/var/lib/incus")
        and not fs.exists("/etc/pinka/managed-incus")
    ):
        add(
            Conflict(
                "unmanaged_incus",
                "warning" if adopt_incus else "blocking",
                "Incus is installed with an existing configuration not managed by pinka",
                "Re-run with --adopt-incus to let pinka take over this Incus installation, "
                "or remove it first.",
            )
        )
    return report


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


def _within(path: str, root: str) -> bool:
    """Tell whether a normalized path is ``root`` or lies below it."""
    return path == root or path.startswith(root.rstrip("/") + "/")


def _resolved(fs: FileSystem, path: str, max_links: int = 40) -> str:
    """The path with every symbolic link in it followed, as far as the parts exist.

    Args:
        fs: Filesystem view.
        path: Absolute target path.
        max_links: Links followed at most (a loop ends there).

    Returns:
        The resolved path, or the normalized path when there are more links.
    """
    if len(path) > PATH_MAX:
        return fs.normalize(path)
    rest = [p for p in path.split("/") if p not in ("", ".")]
    done, links = "/", 0
    while rest:
        here = fs.normalize(posixpath.join(done, rest.pop(0)))
        target = fs.readlink(here) if fs.is_symlink(here) else None
        if target is None:
            done = here
            continue
        links += 1
        if links > max_links:
            return fs.normalize(path)
        rest = [p for p in target.split("/") if p not in ("", ".")] + rest
        if target.startswith("/"):
            done = "/"
    return done


def _relation(kept: str, srv: str) -> str | None:
    """How a research space lies to a kept lab root (both normalized), or None."""
    if kept == srv:
        return "is that directory"
    if _within(srv, kept):
        return "lies inside it"
    if _within(kept, srv):
        return "holds it"
    return None


def kept_lab(fs: FileSystem, srv_path: str) -> list[Conflict]:
    """A lab an uninstall kept where this install would put its research space.

    An uninstall without ``--purge-data`` keeps the lab's data and its
    accounts, locks the lab root to root, and names it in the kept-accounts
    file. An install into it would start on part of the old data
    (PostgreSQL's data directory) with new secrets, and nothing takes kept
    data over yet; a research space inside it or above it mixes the two
    labs, and a later ``--purge-data`` of the new lab would delete the kept
    one. The paths are compared as written and with their symbolic links
    followed (uninstall locks a linked lab root where it leads).

    Args:
        fs: Filesystem view.
        srv_path: The research space this install would use.

    Returns:
        A ``kept_lab`` conflict (needs action), or nothing.
    """
    if not srv_path.startswith("/"):
        return []
    for lab_root, last in _kept_roots(fs):
        found = _kept_lab_at(fs, lab_root, srv_path, last=last)
        if found:
            return found
    return []


def _json_object(fs: FileSystem, path: str) -> dict[str, object]:
    text = fs.read_text(path)
    try:
        data = json.loads(text) if text is not None else None
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _kept_roots(fs: FileSystem) -> list[tuple[str, bool]]:
    """The kept lab roots, each with whether it is the last uninstall's own.

    The kept-accounts note's lab root (the last uninstall's), then the lab roots earlier installs
    kept that the note and the install record carry on.
    """
    note, record = _json_object(fs, KEPT_ACCOUNTS), _json_object(fs, INSTALL_RECORD)
    roots: list[tuple[object, bool]] = [(note.get("lab_root"), True)]
    for source in (note, record):
        carried = source.get("kept_lab_roots")
        if isinstance(carried, list):
            roots += [(r.get("path"), False) for r in carried if isinstance(r, dict)]
    return [(r, last) for r, last in roots if isinstance(r, str) and r.startswith("/")]


def _kept_lab_at(fs: FileSystem, lab_root: str, srv_path: str, *, last: bool) -> list[Conflict]:
    """A ``kept_lab`` conflict when the research space meets this kept lab root, or nothing."""
    data = _resolved(fs, lab_root)  # uninstall locks a linked lab root where it leads
    if not (fs.exists(lab_root) or fs.exists(data)):
        return []
    kept, srv = fs.normalize(lab_root), fs.normalize(srv_path)
    where = _relation(kept, srv)
    if where is None:
        real_srv = _resolved(fs, srv_path)
        where = _relation(data, real_srv)
        if where is None:
            return []
        where += (
            f" with symbolic links followed (the research space is {real_srv}, "
            f"the kept lab root {data})"
        )
    message = _kept_lab_message(kept, srv, where)
    link = None if not fs.is_symlink(lab_root) else (data if fs.exists(data) else "")
    if last:
        remediation = _kept_lab_remediation(kept, srv, link)
    else:
        # An earlier install's kept data: its backups are not this lab's to restore there, and
        # an uninstall with --purge-data would delete the lab installed since as well.
        remediation = (
            f"{kept} holds the data an install before the last one kept. Choose a research "
            "space that is neither that directory nor inside it nor above it (pinka_root in the "
            "machine's host_vars file), or move or delete that data yourself, then re-run "
            "preflight. See docs/how-to/uninstall.md."
        )
    return [Conflict("kept_lab", "needs_action", message, remediation)]


# The install record (pinka_install_record): its lab_root names the lab root's identity.
INSTALL_RECORD = "/var/lib/pinka/install-record.json"
# The Incus projects pinka creates on every lab (incus/projects/); the
# researchers' personal ones are incus-user's too.
SHARED_PROJECTS = ("main", "build")
INCUS_DATA = "/var/lib/incus"
# What the operator does when pinka itself created what the record does not name.
_RECORD_LOST = (
    f"If pinka created it and the install record was lost, put {INSTALL_RECORD} back, or uninstall "
    "first (docs/how-to/uninstall.md)."
)


def unfinished_purge(fs: FileSystem) -> list[Conflict]:
    """An uninstall with --purge-data that did not finish, as the kept-accounts note marks it.

    Its identity marked ``purging`` must not travel into a new install's record, where a later
    purge would take the marked lab root by its path alone: the uninstall finishes first.

    Args:
        fs: Filesystem view.

    Returns:
        A ``kept_lab`` conflict (needs action), or nothing.
    """
    note, record = _json_object(fs, KEPT_ACCOUNTS), _json_object(fs, INSTALL_RECORD)
    found = [(note.get("lab_root"), note.get("lab_root_identity"))]
    for source in (note, record):  # an interrupted --purge-data marks the record's kept roots too
        carried = source.get("kept_lab_roots")
        if isinstance(carried, list):
            found += [(r.get("path"), r.get("identity")) for r in carried if isinstance(r, dict)]
    for path, identity in found:
        if isinstance(identity, dict) and identity.get("purging") is True and isinstance(path, str):
            return [
                Conflict(
                    "kept_lab",
                    "needs_action",
                    f"An uninstall with --purge-data was deleting the lab data in {path} and did "
                    "not finish",
                    "Finish it first: sudo ./bootstrap/bootstrap.sh --uninstall --purge-data "
                    "--machine <machine>, then re-run preflight. See docs/how-to/uninstall.md.",
                )
            ]
    return []


def _look(fs: FileSystem) -> Callable[[str], dict[str, object] | None]:
    """A path's link target, whether it is root's, and its mode, as preflight reads them."""

    def look(path: str) -> dict[str, object] | None:
        found = fs.owner_mode(path)
        if found is None:
            return None
        link = fs.readlink(path) if fs.is_symlink(path) else None
        return {"link": link, "root": found[0] == 0, "mode": found[1]}

    return look


def _marker(fs: FileSystem, root: str) -> tuple[str | None, str]:
    """The lab root's marker id as preflight can read it, or None and why there is none.

    Preflight reads no owner or mode; the install record module checks them before it
    records or accepts a marker.
    """
    marker = posixpath.join(root, LAB_ROOT_MARKER)
    if fs.is_symlink(marker):
        return None, "a symbolic link"
    if not fs.exists(marker):
        return None, "missing"
    if not fs.is_file(marker):
        return None, "no regular file"
    ident = lab_root_marker_id(fs.read_text(marker))
    return (ident, "") if ident else (None, "not a marker pinka wrote")


def lab_root(fs: FileSystem, srv_path: str, kept_found: bool) -> list[Conflict]:
    """The lab root this install would use is not the one pinka recorded, or another lab's.

    With an install record that names the lab root's identity (``lab_root``), the research
    space must be that lab root: the same path, its symbolic links leading where they led, a
    mount point exactly when it was one, and the marker pinka wrote inside it. Without a recorded
    identity (a first install, or the first run of one made before lab roots were recorded), the
    directories and links on the way that exist already must be root's alone, as on every later
    run, so a lab root another account could change is refused before anything on the host
    changes; a directory on the way that does not exist yet is no problem (the layout role creates
    it root's alone). And without a record, a marker at the research space is a lab an uninstall
    kept (``kept_lab``), unless the kept-accounts note already named it.

    Args:
        fs: Filesystem view.
        srv_path: The research space this install would use.
        kept_found: Whether ``kept_lab`` already reported a kept lab there.

    Returns:
        A ``lab_root`` conflict, a ``kept_lab`` one, both, or nothing (each needs action).
    """
    if not srv_path.startswith("/"):
        return []
    path = lab_root_path(fs.normalize(srv_path))
    real = _resolved(fs, path)
    text = fs.read_text(INSTALL_RECORD)
    record: object = None
    if text is not None:
        try:
            record = json.loads(text)
        except (ValueError, RecursionError):
            record = {"lab_root": "damaged"}
        if not isinstance(record, dict):
            record = {"lab_root": "damaged"}
    marker = _marker(fs, real)
    if isinstance(record, dict) and record.get("lab_root") is not None:
        mountinfo = fs.read_text(LAB_ROOT_MOUNTINFO)
        mounts = lab_root_mounts(mountinfo) if mountinfo is not None else None
        problems = lab_root_problems(record["lab_root"], path, real, mounts, marker)
        problems += lab_root_link_problems(path, _look(fs))
        if not problems:
            return []
        recorded = record["lab_root"] if isinstance(record["lab_root"], dict) else {}
        named = recorded.get("path") if isinstance(recorded.get("path"), str) else path
        return [
            Conflict(
                "lab_root",
                "needs_action",
                f"The lab root {path} is not the one pinka recorded: {'; '.join(problems)}",
                f"Nothing was changed. Make {named} the lab root pinka recorded again: mount its "
                "file system there (for a disk of its own, check /etc/fstab and run mount), or "
                f"put back the symbolic link as it was; {LAB_ROOT_OWNERSHIP_ADVICE}; if "
                "pinka_root in the machine's host_vars "
                f"file is wrong, set it to {named}. Then run bootstrap again. If an uninstall "
                "with --purge-data did not finish, run sudo ./bootstrap/bootstrap.sh --uninstall "
                "--purge-data --machine <machine> again first. See docs/how-to/uninstall.md (the "
                "lab root).",
            )
        ]
    found: list[Conflict] = []
    links = lab_root_link_problems(path, _look(fs), creating=True)
    if links:
        found.append(
            Conflict(
                "lab_root",
                "needs_action",
                f"The lab root {path} cannot be recorded safely: {'; '.join(links)}",
                "Nothing was changed. Set pinka_root in the machine's host_vars file to a path "
                "below directories only root can change, such as /srv/pinka (a directory on the "
                "way that does not exist yet is created root's alone); or "
                f"{LAB_ROOT_OWNERSHIP_ADVICE}. Then run bootstrap again. See "
                "docs/how-to/uninstall.md (the lab root).",
            )
        )
    if isinstance(record, dict) or marker[0] is None or kept_found:
        return found
    where = f"{real}, where the link {path} leads," if fs.is_symlink(path) else real
    return [
        *found,
        Conflict(
            "kept_lab",
            "needs_action",
            f"{path} holds the marker of a lab root pinka installed before ({LAB_ROOT_MARKER}), "
            "and no install record names it: an uninstall kept that lab's data there, and a new "
            "install does not take kept data over",
            f"Restore the lab from its backups into this research space: move {where} out of "
            f"the way (for example to {real}.kept), run sudo ./bootstrap/bootstrap.sh --machine "
            "<machine> --restore. Or, to use the directory for a new lab, move or delete the old "
            f"data yourself and then remove the marker {real}/{LAB_ROOT_MARKER} on purpose "
            "(--purge-data cannot: no install record names this lab root, and it never deletes "
            "a file system of its own). Then re-run preflight. See docs/how-to/uninstall.md.",
        ),
    ]


def _kept_lab_message(kept: str, srv: str, where: str) -> str:
    """The ``kept_lab`` message.

    Args:
        kept: The kept lab root, as the note names it (normalized).
        srv: The research space this install would use (normalized).
        where: How the research space lies to the kept lab root.

    Returns:
        The message.
    """
    return (
        f"An uninstall kept the lab's data in {kept}, and its accounts, and this install's "
        f"research space {srv} {where}; a new install does not take kept data over"
    )


def _kept_lab_remediation(kept: str, srv: str, link: str | None) -> str:
    """The two ways forward from a kept lab.

    A restore puts the files back below the research space it is given, so
    the lab comes back only into the one it had. The data of a lab root
    that is a symbolic link lies where the link leads, and ``--purge-data``
    removes only the link; a link above the lab root changes neither.

    Args:
        kept: The kept lab root, as the note names it (normalized).
        srv: The research space this install would use (normalized).
        link: Where the lab root leads when it is a symbolic link ("" when
            nothing is there any more), else None.

    Returns:
        The remediation.
    """
    if link is None:
        move, purged = f"move {kept} out of the way (for example to {kept}.kept)", ""
    elif not link:
        move, purged = f"remove the link {kept}", ""
    else:
        move = (
            f"move {link}, where the link {kept} leads, out of the way (for example to "
            f"{link}.kept) and remove the link"
        )
        purged = f" (it removes the link {kept}: delete {link} as well)"
    space = (
        ""
        if srv == kept
        else f", set pinka_root: {kept} in the machine's host_vars file (the research space "
        "the kept lab had)"
    )
    moved = (
        ""
        if link == ""
        else ", and delete the moved directory once the restored lab is verified (nothing "
        "names it any more)"
    )
    return (
        f"Restore the lab from its backups, into the research space it had: {move}{space}, "
        f"run sudo ./bootstrap/bootstrap.sh --machine <machine> --restore{moved}. Or "
        "delete the kept data on purpose: sudo ./bootstrap/bootstrap.sh --uninstall "
        f"--purge-data --machine <machine>{purged}, then re-run preflight. If the uninstall "
        "did not finish, run sudo ./bootstrap/bootstrap.sh --uninstall again first. See "
        "docs/how-to/uninstall.md."
    )


def foreign_pool(fs: FileSystem, runner: Runner, pool_file: str) -> list[Conflict]:
    """Something that has the name of pinka's Incus pool and is not pinka's.

    The name says nothing of pinka, since a target can read it, so others may
    use it too. Only the install record, or the note of an uninstall that kept
    the pool because something uses it, makes it pinka's: the incus role
    records the pool before it creates it. An Incus pool of any driver, LVM's
    volume group and the loop file are looked for without asking Incus.

    Args:
        fs: Filesystem view.
        runner: Command runner.
        pool_file: The loop file of pinka's pool, named after the pool.

    Returns:
        A ``foreign_pool`` conflict (needs action), or nothing; nothing either
        when the record or the note is there and this user may not read it.
    """
    name = posixpath.splitext(posixpath.basename(pool_file))[0]
    directory = posixpath.join(
        posixpath.dirname(posixpath.dirname(pool_file)), "storage-pools", name
    )
    found = []
    if fs.exists(directory):
        found.append(f"an Incus storage pool ({directory})")
    if fs.exists(pool_file):
        found.append(f"a loop file ({pool_file})")
    if runner.run(["vgs", "--noheadings", "-o", "vg_name", name]).ok:
        found.append(f"an LVM volume group ('vgs {name}')")
    recorded = _recorded_incus(fs)
    if not found or recorded is None or f"pool:{name}" in recorded:
        return []
    return [
        Conflict(
            "foreign_pool",
            "needs_action",
            f"{name}, the name of pinka's Incus pool, is taken on this host: "
            f"{' and '.join(found)}, which the install record does not name as pinka's",
            "pinka never uses or changes a pool it did not create. If it is yours, free the name: "
            "Incus cannot rename a storage pool, so move its instances and volumes to another "
            "pool and delete it; a volume group of your own can be renamed (vgrename) once "
            f"nothing uses it under its old name. {_RECORD_LOST} Then re-run preflight.",
        )
    ]


def _recorded_incus(fs: FileSystem) -> list[str] | None:
    """The Incus objects that are pinka's: the install record's, and those an uninstall left.

    Returns:
        ``kind:name`` of each; None when the record or the note of what an
        uninstall kept is there and this user may not read it.
    """
    if any(fs.exists(p) and fs.read_text(p) is None for p in (INSTALL_RECORD, KEPT_ACCOUNTS)):
        return None
    added = _json_object(fs, INSTALL_RECORD).get("added")
    named = [
        added.get("incus_objects") if isinstance(added, dict) else None,
        _json_object(fs, KEPT_ACCOUNTS).get("incus_objects"),
    ]
    return [str(o) for objects in named if isinstance(objects, list) for o in objects]


def foreign_projects(fs: FileSystem, runner: Runner) -> list[Conflict]:
    """Incus projects that have the names of pinka's shared ones and are not pinka's.

    As with the pool, a target can read the names, so they say nothing of
    pinka, and only the install record or the note of an uninstall makes a
    project pinka's (the incus role compares its description, too). Incus is
    asked only when it holds data and the record does not name the projects, and
    only while it runs: the question would start an idle one. The data
    of an Incus that is not installed any more cannot be asked: installing
    Incus again would open it, so it stops preflight too, unless it is the data
    of pinka's own Incus: the record says that pinka installed Incus, or the note
    of an uninstall says that it left the data (``incus_data``, which the next
    install's record takes over as ``kept_incus_data``).

    Args:
        fs: Filesystem view.
        runner: Command runner.

    Returns:
        A ``foreign_project`` conflict (needs action) that names them,
        ``leftover_incus_data`` or ``incus_not_running`` (needs action); a
        warning when Incus did not answer; or nothing.
    """
    recorded = _recorded_incus(fs)
    if recorded is None or not fs.exists(f"{INCUS_DATA}/database"):
        return []
    unnamed = [p for p in SHARED_PROJECTS if f"project:{p}" not in recorded]
    if not unnamed:
        return []
    if not runner.which("incus"):
        if _own_incus_data(fs):
            return []
        return [
            Conflict(
                "leftover_incus_data",
                "needs_action",
                f"{INCUS_DATA} holds the data of an Incus that is not installed any more, and "
                "the install record does not name it as pinka's",
                "Installing Incus would open that data again, with projects and pools pinka did "
                "not create. If you need it, install that Incus again and re-run with "
                f"--adopt-incus. If not, move {INCUS_DATA} away or delete it. If the install "
                f"record was lost, put {INSTALL_RECORD} back. Then re-run preflight.",
            )
        ]
    listed = _listed_projects(runner)
    if listed is None:
        return [_projects_unread(runner, unnamed)]
    return _foreign_projects([p for p in unnamed if p in listed])


def _listed_projects(runner: Runner) -> set[str] | None:
    """The names of a running Incus's projects; None when it does not run or answer."""
    if not runs(runner, "incus.service"):
        return None
    answer = runner.run(["incus", "query", "/1.0/projects"], timeout=60)
    try:
        listed = json.loads(answer.stdout) if answer.ok else None
    except ValueError:
        return None
    return {str(u).rsplit("/", 1)[-1] for u in listed} if isinstance(listed, list) else None


def _projects_unread(runner: Runner, names: list[str]) -> Conflict:
    """Incus did not say whether it has these projects: why, and what to do."""
    if not runs(runner, "incus.service"):
        return Conflict(
            "incus_not_running",
            "needs_action",
            "Incus holds data but is not running, so preflight cannot tell whether it has a "
            f"project {' or '.join(names)}, the names of pinka's own projects",
            "Start it with 'sudo systemctl start incus' (preflight does not start it), then "
            "re-run preflight.",
        )
    return Conflict(
        "incus_projects_unread",
        "warning",
        f"Incus did not say whether it has a project {' or '.join(names)}, the names of "
        "pinka's own projects",
        "Run preflight as root with Incus running. Bootstrap checks again before it "
        "changes Incus, and stops when such a project is not pinka's.",
    )


def _own_incus_data(fs: FileSystem) -> bool:
    """Whether the data of an Incus that is not installed is known as pinka's own Incus's.

    A note this user may not read, or one from before ``incus_data`` existed, counts as
    known: neither says that it is not.
    """
    record = _json_object(fs, INSTALL_RECORD)
    added = record.get("added")
    components = added.get("components") if isinstance(added, dict) else None
    if isinstance(components, dict) and components.get("incus") is True:
        return True
    if record.get("kept_incus_data") is True:
        return True
    if not fs.exists(KEPT_ACCOUNTS):
        return False
    return _json_object(fs, KEPT_ACCOUNTS).get("incus_data", True) is True


def _foreign_projects(taken: list[str]) -> list[Conflict]:
    """The conflict that names the projects somebody else has, when there are any."""
    if not taken:
        return []
    return [
        Conflict(
            "foreign_project",
            "needs_action",
            f"Incus has the project {' and the project '.join(taken)}, which the install record "
            "does not name as pinka's; pinka's own have these names",
            "pinka never uses or changes a project it did not create. If it is yours, free its "
            "name: move its instances, volumes and images to another project and delete it, or "
            f"rename it while it holds nothing (incus project rename). {_RECORD_LOST} Then re-run "
            "preflight.",
        )
    ]
