# Managed by pinka (ansible/roles/uninstall/library/pinka_uninstall.py). Local changes will be overwritten.
"""Ansible module: uninstall's plan, its removal and its report.

* ``state: plan`` reads the install record, the lab description, the
  active and retired platforms and the host, and writes the plan: every item
  pinka would remove, restore or keep, in removal order, with the reason. It
  changes nothing; ``--dry-run`` stops after it.
* ``state: apply`` carries out one phase of the confirmed plan. Every item
  ends with a result: ``removed``, ``restored``, ``locked``, ``kept``,
  ``already_gone`` or ``failed`` (an item it should have removed or locked
  and could not, which makes bootstrap exit with 81). A second run finds what
  is already gone. Uninstall's own records (``/etc/pinka``, pinka's state
  with the install record) go last, and only when no item before them
  failed: a run that did not finish keeps them and can run again.
* ``state: report`` writes the report (``/var/log/pinka-uninstall/<UTC>.json``)
  from the results. Its one ``pending`` item is ``/opt/pinka``, which
  bootstrap removes after the play that runs from it.

What is pinka's comes from the install record. A legacy record (the host was
provisioned before the record existed) or no record at all decides nothing:
then only what carries pinka's names goes, and Docker, Incus, Tailscale and
the NVIDIA packages stay ("kept: origin unknown") unless the owner names them
with ``--remove-component``. The lab's data stays unless ``purge_data``, and
with it every account and group uninstall would remove: the accounts locked
(password locked, no login shell, expired), so that no UID or GID that owns
kept data is ever free for another account. They are noted, with what the
lock changed, in the kept-accounts file, which the next install reads to
take them over; accounts, groups and data go together, with ``purge_data``.

The module runs on the target's Python (3.9 in the Red Hat family's
check-mode containers) and uses the standard library only. Commands that
depend on the package manager come from the role's family variables.
"""

from __future__ import annotations

import datetime as dt
import errno
import fnmatch
import json
import os
import posixpath
import re
import secrets
import shutil
import stat
import tempfile
import textwrap
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

DOCUMENTATION = r"""
module: pinka_uninstall
short_description: Plan, carry out and report uninstall
description:
  - Computes uninstall's plan from the install record and the host, removes
    one phase of a confirmed plan, or writes the report.
options:
  state:
    description: plan computes and writes the plan; apply removes one phase; report writes the report.
    type: str
    choices: [plan, apply, report]
    required: true
  root:
    description: The host's file system root (tests use a fixture directory).
    type: path
    default: /
  machine:
    description: The machine name, for the plan and the report.
    type: str
    default: ""
  purge_data:
    description: Also remove the lab's data.
    type: bool
    default: false
  remove_components:
    description: On a host without a usable install record, also remove these (docker, incus, tailscale, nvidia).
    type: list
    elements: str
    default: []
  family:
    description: The package manager's commands (the role's family variables).
    type: dict
    default: {}
  component_packages:
    description: The packages of each component across the component source matrix, for --remove-component.
    type: dict
    default: {}
  component_repos:
    description: The repositories of each component across the component source matrix (pinka-<name> files).
    type: dict
    default: {}
  plan_file:
    description: plan writes, apply reads the plan (JSON).
    type: path
  plan_text:
    description: plan writes the plan for people.
    type: path
  phase:
    description: apply only; the phase to carry out.
    type: str
  results:
    description: >-
      apply and report; the results of the phases so far (apply keeps uninstall's own records
      when one failed), of every phase (report).
    type: list
    elements: dict
    default: []
  report_file:
    description: report only; where the report goes.
    type: path
  started_at:
    description: report only; when uninstall began (UTC).
    type: str
    default: ""
  repo_commit:
    description: report only; the commit of the repository uninstall ran from.
    type: str
    default: ""
  log_file:
    description: report only; bootstrap's log of this run.
    type: str
    default: ""
author: pinka
"""

SCHEMA_VERSION = 1
PHASES = (
    "platform",
    "keep",
    "units",
    "compose",
    "incus",
    "firewall",
    "tailscale",
    "packages",
    "accounts",
    "dropins",
    "paths",
)
PHASE_TITLES = {
    "platform": "the platform",
    "keep": "what stays: copied out of pinka's paths first",
    "units": "pinka's units",
    "compose": "containers, networks and images",
    "incus": "Incus objects",
    "firewall": "firewall",
    "tailscale": "Tailscale",
    "packages": "packages, holds, repositories and keys",
    "accounts": "accounts, groups, memberships and keys",
    "dropins": "drop-in files and settings",
    "paths": "pinka's paths",
}
ACTIONS = ("remove", "restore", "lock", "keep")
RESULTS = ("removed", "restored", "locked", "kept", "already_gone", "failed", "pending")
# The item bootstrap finishes after the play (bootstrap/lib/stages.sh).
PENDING_REASON = "bootstrap removes it after the play"
COMPONENTS = ("docker", "incus", "tailscale", "nvidia")
# The install record's key of the No_COW attribute pinka set on an existing
# directory (the Incus loop pool's on btrfs): nocow:<path>, before "off".
NOCOW = "nocow:"
# The install record's key of a project's setting pinka changed:
# incus:project:<project>:<key> (the server's: incus:config:<key>).
INCUS_PROJECT_CONFIG = "incus:project:"
# Record component names for the --remove-component names.
RECORD_COMPONENT = {
    "docker": "docker",
    "incus": "incus",
    "tailscale": "tailscale",
    "nvidia": "nvidia_driver",
}

# What uninstall knows of pinka: the paths, names and objects it removes or
# keeps. ansible/tests/test_uninstall.py keeps them in step with the
# roles that create each item.
NAMES: dict[str, Any] = {
    "record": "/var/lib/pinka/install-record.json",
    "lab": "/etc/pinka/lab.json",
    "active_platform": "/etc/pinka/platform/active.json",
    "rendered_platform": "/etc/pinka/platform/rendered.json",
    "retired_platforms": "/var/lib/pinka/platforms/*/retired.json",
    "pinka_root": "/srv/pinka",
    "pinka_cli": "/usr/local/bin/pinka",
    "opt_dir": "/opt/pinka",
    "state_dir": "/var/lib/pinka",
    # Uninstall's own records go last (with the install record): the
    # configuration, the machine name, the lab's description, the platform's.
    "config_dir": "/etc/pinka",
    # The accounts and groups kept with the lab's data, their IDs and what
    # the lock changed (root only); pinka_install_record reads it (its
    # KEPT_ACCOUNTS) to take them over at the next install.
    "kept_accounts": "/var/lib/pinka/kept-accounts.json",
    # The lock of a kept account: the login shell and the expiry (shadow's
    # day number) usermod sets with the password lock.
    "nologin": "/usr/sbin/nologin",
    "lock_expire": "1",
    "deploy_key": "/var/lib/pinka/git/deploy_key.pub",
    "bin_dir": "/usr/local/bin",
    "unit_dir": "/etc/systemd/system",
    "unit_prefix": "pinka-",
    "paths": [
        "/usr/local/bin/pinka",
        "/usr/local/lib/pinka",
        "/usr/local/libexec/pinka",
        "/usr/local/share/pinka",
        "/etc/pinka",
        "/run/pinka",
        "/var/cache/pinka",
    ],
    "links": ["/usr/local/bin/restic", "/usr/local/bin/quarto"],
    "link_targets": ["/opt/pinka/", "/usr/local/lib/pinka/"],
    "logs": ["/var/log/pinka-bootstrap", "/var/log/pinka-uninstall"],
    # What uninstall keeps outside pinka's paths, root only:
    # copied there before the paths go. "always": also with --purge-data,
    # because the backups, which are never deleted, need it. "secret": what
    # grants access to the backups; the first follow-up says to take it off
    # the host and delete it.
    "keep_dir": "/var/lib/pinka-kept",
    # The record of the accounts uninstall removed (name, UID, GID, primary
    # group, home), written before each removal: a later uninstall keeps their
    # homes that are still there, and a later install gives new researchers
    # UIDs and GIDs above every recorded one (users_groups). No secret in it.
    "removed_accounts": "/var/lib/pinka-kept/removed-accounts.json",
    "kept_copies": [
        {
            "source": "/etc/pinka/secrets/backup",
            "dest": "backup/secrets",
            "what": "the restic repository's location, its password and the SFTP key",
            "always": True,
            "secret": "the restic repository's password and location and the SFTP key of the "
            "backup server",
        },
        {
            "source": "/etc/pinka/backup",
            "dest": "backup/config",
            "what": "the backup helper's settings and the backup server's host keys",
            "always": True,
        },
        {
            "source": "/var/lib/pinka/backup",
            "dest": "backup/state",
            "what": "the state of the last backup",
            "always": True,
        },
        {
            "source": "/usr/local/bin/restic",
            "dest": "backup/restic",
            "what": "the restic binary the backups were written with",
            "always": True,
        },
        {
            "source": "/etc/pinka/secrets/vault-pass",
            "dest": "vault-pass",
            "what": "the vault password bootstrap stored: the vault in the checkout opens with it",
            "always": True,
            "secret": "the vault password, which opens the vault with the repository's password",
        },
        {
            "source": "/etc/pinka/qa",
            "dest": "qa",
            "what": "the QA trusted keys and the attestations",
            "always": False,
        },
        {
            "source": "/var/lib/pinka/gpu",
            "dest": "records/gpu",
            "what": "the GPU arbiter's run records and transition log",
            "always": False,
        },
        {
            "source": "/var/lib/pinka/sessions",
            "dest": "records/sessions",
            "what": "the lab's session records",
            "always": False,
        },
        {
            "source": "/var/lib/pinka/fingerprint",
            "dest": "records/fingerprint",
            "what": "the environment fingerprints",
            "always": False,
        },
        {
            "source": "/var/lib/pinka/platforms",
            "dest": "records/platforms",
            "what": "the platforms' deployment and retirement records",
            "always": False,
        },
        {
            "source": "/var/lib/pinka/verify",
            "dest": "records/verify",
            "what": "the verification results of the GPU containers and of each served model",
            "always": False,
        },
    ],
    # Read-only while packages are removed, so that no package script can
    # delete kept data: which bind mounts are in place.
    "guard_state": "/run/pinka-uninstall-guards",
    # The units of a component, stopped before its packages go and its data
    # directory is guarded.
    "component_units": {
        "docker": ["docker.socket", "docker.service", "containerd.service"],
        "incus": [
            "incus-user.socket",
            "incus-user.service",
            "incus.socket",
            "incus.service",
            "incus-startup.service",
            "incus-lxcfs.service",
        ],
        "tailscale": ["tailscaled.service"],
    },
    # Never removed: the SSH server (uninstall never stops SSH, and the
    # purge of openssh-server deletes the host keys).
    "never_remove_packages": ["openssh-server", "openssh"],
    # Docker's data root is docker info's (docker_data_root may move it).
    "component_data": {
        "docker": ["/var/lib/docker", "/var/lib/containerd"],
        "incus": ["/var/lib/incus"],
        "tailscale": ["/var/lib/tailscale"],
    },
    "container_prefix": "pinka-",
    "compose_projects": ["pinka-core", "pinka-observability", "pinka-inference"],
    "docker_networks": ["pinka-core_default"],
    "incus": {
        "pools": ["pool0"],
        # The descriptions the incus role writes: anyone may use these names,
        # so the name alone, or a record of what was about to be created,
        # makes none of them pinka's.
        "descriptions": {
            "pool:pool0": "pinka instances",
            "project:main": "pinka official benchmark runs",
            "project:build": "pinka golden image builds",
        },
        "projects": ["main", "build"],
        "networks": ["pinka-build0"],
        "acls": ["pinka-run-default"],
        # A run network is pinka's only with the description its helper gives it.
        "run_network_patterns": ["r-*"],
        "run_network_description": "pinka run network (created by pinka-run-network)",
        "personal_project_patterns": ["user-*"],
        "personal_network_patterns": ["incusbr-*"],
        "certificate_prefix": "pinka-",
        "image_property": "pinka.recipe_commit",
    },
    "nft_table_prefix": "pinka_",
    "interfaces": ["pinka-otlp0"],
    "bridge_patterns": ["r-+", "pinka-build0", "incusbr-+"],
    "firewalld_zones": ["pinka-tailnet", "pinka-run"],
    "firewalld_trusted_interfaces": ["pinka-build0", "incusbr-+"],
    "ufw_comment": "pinka",
    "infra_accounts": [
        "pinka-build",
        "pinka-inference",
        "pinka-query-proxy",
        "pinka-otelcol",
        "pinka-otel-journald",
        "pinka-prometheus",
        "pinka-loki",
        "pinka-tempo",
        "pinka-grafana",
        "pinka-node-exporter",
        "pinka-gpu-exporter",
        "pinka-postgres",
        "pinka-monitor",
        "pinka-opa",
        "pinka-vllm",
    ],
    "reserved_groups": [
        "pinka",
        "pinka-admin",
        "pinka-restricted",
        "pinka-datasets",
        "pinka-query",
    ],
    "account_home_prefix": "/var/lib/pinka/",
    "component_groups": {"docker": ["docker"], "incus": ["incus", "incus-admin"]},
    # Accounts (each with its group of the same name) that a package creates
    # and its removal leaves: nvidia-persistenced's (the RHEL-compatible
    # releases' %pre). Removed with the component when the install record
    # names the package as pinka's; otherwise named in the report.
    "package_accounts": {
        "nvidia-persistenced": {"package": "nvidia-persistenced", "component": "nvidia"}
    },
    "restored_memberships": ["docker", "incus-admin"],
    "mok_keys": ["/var/lib/shim-signed/mok/MOK.der", "/var/lib/dkms/mok.pub"],
    "dropins": [
        {"path": "/etc/ssh/sshd_config.d/10-pinka.conf", "reload": "sshd"},
        {"path": "/etc/sudoers.d/90-pinka-admin", "reload": "sudoers"},
        {"path": "/etc/systemd/journald.conf.d/60-pinka.conf", "reload": "journald"},
        {"path": "/etc/sysctl.d/60-pinka.conf", "reload": "sysctl"},
        {"path": "/etc/modprobe.d/pinka-blacklist-nouveau.conf", "reload": "initramfs"},
        {"path": "/etc/apt/apt.conf.d/52pinka-unattended-upgrades", "reload": ""},
        {"path": "/etc/apt/apt.conf.d/20auto-upgrades", "reload": ""},
        {"path": "/etc/dnf/automatic.conf", "reload": ""},
        {"path": "/etc/docker/daemon.json", "reload": "", "component": "docker"},
        {"path": "/etc/wsl.conf", "reload": ""},
        {"path": "/etc/ld.so.conf.d/pinka-wsl.conf", "reload": "ldconfig"},
        {"path": "/etc/tmpfiles.d/pinka-postgres.conf", "reload": ""},
        {"path": "/etc/tmpfiles.d/pinka-query.conf", "reload": ""},
        {"path": "/etc/tmpfiles.d/pinka-observability.conf", "reload": ""},
    ],
    "dropin_modes": {
        "/etc/sudoers.d/90-pinka-admin": {"mode": "0440", "owner": "root", "group": "root"}
    },
    "edited": {
        "/etc/ssh/sshd_config": {"line": "Include /etc/ssh/sshd_config.d/*.conf", "reload": "sshd"}
    },
    "dropin_globs": ["/etc/systemd/system/*.d/*pinka*.conf"],
    "distribution_units": [
        "docker.service",
        "incus.service",
        "incus-user.socket",
        "tailscaled.service",
        "nvidia-cdi-refresh.path",
        "nvidia-cdi-refresh.service",
        "systemd-timesyncd.service",
        "chrony.service",
        "chronyd.service",
        "dnf-automatic.timer",
        "qemu-guest-agent.service",
        "open-vm-tools.service",
        "vmtoolsd.service",
        "hv-kvp-daemon.service",
        "hypervkvpd.service",
        "hv_kvp_daemon.service",
        "ssh.service",
        "sshd.service",
    ],
    "never_stop": ["ssh.service", "sshd.service"],
    "sleep_targets": ["sleep.target", "suspend.target", "hibernate.target", "hybrid-sleep.target"],
    "sleep_marker": "/etc/pinka/power-policy-masked",
}

RunCommand = Callable[[Sequence[str]], "tuple[int, str, str]"]
Item = dict[str, Any]  # an item of the plan: phase, kind, name, action, reason and its details


def utc_now() -> str:
    """The current time, UTC ISO 8601 with Z (``datetime.UTC`` needs 3.11)."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: UP017


class Host:
    """The host as the module sees it: its commands and its files below ``root``.

    Attributes:
        root: The file system root (``/`` on a host).
    """

    def __init__(self, run: RunCommand, root: str = "/") -> None:
        """Wrap a command runner.

        Args:
            run: Runs a command, returning ``(rc, stdout, stderr)``.
            root: The file system root.
        """
        self._run = run
        self.root = root

    def path(self, name: str) -> Path:
        """The real path of a host path."""
        return Path(name) if self.root == "/" else Path(self.root, name.lstrip("/"))

    def real(self, name: str) -> str:
        """A host path with its links resolved, as a host path."""
        resolved = os.path.realpath(self.path(name))
        if self.root == "/":
            return resolved
        base = os.path.realpath(self.root)
        if resolved == base:
            return "/"
        return (
            "/" + os.path.relpath(resolved, base)
            if resolved.startswith(base + os.sep)
            else resolved
        )

    def exists(self, name: str) -> bool:
        """Whether a path exists (a dangling link counts)."""
        return os.path.lexists(self.path(name))

    def is_dir(self, name: str) -> bool:
        """Whether a path is a directory (not a link to one)."""
        real = self.path(name)
        return real.is_dir() and not real.is_symlink()

    def read(self, name: str) -> str | None:
        """A text file's content, or None."""
        try:
            return self.path(name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def read_db(self, name: str) -> str | None:
        """An account database's content, a byte that is not UTF-8 kept as is; or None."""
        try:
            return self.path(name).read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            return None

    def link_target(self, name: str) -> str | None:
        """Where a symbolic link points, or None."""
        try:
            return str(self.path(name).readlink())
        except OSError:
            return None

    def glob(self, pattern: str) -> list[str]:
        """Host paths matching a pattern, sorted."""
        base = Path(self.root)
        return sorted("/" + str(p.relative_to(base)) for p in base.glob(pattern.lstrip("/")))

    def has(self, command: str) -> bool:
        """Whether a command is on the PATH."""
        return shutil.which(command) is not None

    def run(self, argv: Sequence[str]) -> tuple[int, str, str]:
        """Run a command."""
        return self._run([str(a) for a in argv])

    def ok(self, argv: Sequence[str]) -> bool:
        """Whether a command succeeds."""
        return self.run(argv)[0] == 0

    def remove(self, name: str) -> None:
        """Remove a file, a link or a whole directory."""
        real = self.path(name)
        if real.is_dir() and not real.is_symlink():
            shutil.rmtree(real)
        else:
            real.unlink()

    def write(self, name: str, text: str, mode: int, owner: str = "", group: str = "") -> None:
        """Write a file atomically with its mode (and owner, on a host)."""
        real = self.path(name)
        real.parent.mkdir(parents=True, exist_ok=True)
        fd, name_tmp = tempfile.mkstemp(dir=real.parent, prefix=".pinka-uninstall.")
        tmp = Path(name_tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            tmp.chmod(mode)
            if self.root == "/" and owner and group:
                shutil.chown(tmp, owner, group)
            tmp.replace(real)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def mode(self, name: str) -> int:
        """A path's permission bits."""
        return self.path(name).stat().st_mode & 0o7777

    def is_empty_dir(self, name: str) -> bool:
        """Whether a path is an empty directory."""
        return self.is_dir(name) and not any(self.path(name).iterdir())


def item(phase: str, kind: str, name: str, action: str, reason: str, **details: Any) -> Item:  # noqa: ANN401 - JSON details
    """One item of the plan.

    Args:
        phase: One of :data:`PHASES`.
        kind: What it is (``unit``, ``package``, ``path``, ...).
        name: What the report calls it.
        action: ``remove``, ``restore``, ``lock`` or ``keep``.
        reason: Why, in a few words.
        **details: What the removal needs (a project, a value to set back, ...).

    Returns:
        The item.
    """
    if phase not in PHASES or action not in ACTIONS:
        raise ValueError(f"no such phase or action: {phase} {action}")
    return {
        "phase": phase,
        "kind": kind,
        "name": name,
        "action": action,
        "reason": reason,
        **details,
    }


def read_json(host: Host, name: str) -> Any:  # noqa: ANN401 - JSON value
    """A JSON file's content, or None when it is missing or unreadable."""
    text = host.read(name)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def removed_record(host: Host, path: str) -> tuple[list[dict[str, Any]], str]:
    """The record of removed accounts' entries, and why it cannot be trusted or read, or ""."""
    if not host.exists(path):
        return [], ""
    why = untrusted(host, path)
    if why:
        return [], why
    data = read_json(host, path)
    entries = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not all(
        isinstance(e, dict)
        and re.fullmatch(r"[0-9]+", str(e.get("uid", "")))
        and re.fullmatch(r"[0-9]+", str(e.get("gid", "")))
        for e in entries
    ):
        return [], f"{path} cannot be read as the record of removed accounts"
    return [dict(e) for e in entries], ""


def passwd_homes(text: str | None) -> list[tuple[str, str]]:
    """Every /etc/passwd entry's name and home as written, a repeated name included."""
    found = []
    for line in (text or "").splitlines():
        parts = line.split(":")
        if len(parts) > PASSWD_HOME + 1 and parts[0] and not line.startswith("#"):
            found.append((parts[0], parts[PASSWD_HOME + 1]))
    return found


def parse_db(text: str | None, fields: int) -> dict[str, list[str]]:
    """``/etc/passwd`` or ``/etc/group``: the first field to the others."""
    found = {}
    for line in (text or "").splitlines():
        parts = line.split(":")
        if len(parts) >= fields and parts[0] and not line.startswith("#"):
            found[parts[0]] = parts[1:]
    return found


def members(groups: Mapping[str, list[str]], name: str) -> list[str]:
    """The members of a group in a parsed ``/etc/group``."""
    entry = groups.get(name) or ["", "", ""]
    return [m for m in entry[2].split(",") if m] if len(entry) > 2 else []  # noqa: PLR2004 - x, gid, members


def query_json(host: Host, argv: Sequence[str]) -> Any:  # noqa: ANN401 - JSON value
    """A command's JSON output, or None when it fails."""
    rc, out, _ = host.run(argv)
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def json_lines(text: str) -> list[dict[str, Any]]:
    """Objects of a one-object-per-line output (``docker ... --format json``)."""
    found = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def matches(name: str, patterns: Iterable[str]) -> bool:
    """Whether a name matches one of the shell patterns."""
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def untrusted(host: Host, name: str) -> str:
    """Why a root-only file uninstall reads is not to be trusted, or "" (also when it is missing).

    It must be a regular file that root owns (on the host) and nobody else
    can write.
    """
    try:
        info = host.path(name).lstat()
    except OSError:
        return ""
    if not stat.S_ISREG(info.st_mode):
        return f"{name} is no regular file"
    if info.st_mode & 0o022 or (host.root == "/" and info.st_uid != 0):
        return f"{name} is not root's own, or others can write it"
    return ""


def docker_root(host: Host) -> str:
    """Docker's data root: what it says itself, else its configuration, else its default."""
    root = ""
    if host.has("docker"):
        rc, out, _ = host.run(["docker", "info", "--format", "{{.DockerRootDir}}"])
        root = out.strip() if rc == 0 else ""
    if not root.startswith("/"):
        daemon = read_json(host, "/etc/docker/daemon.json")
        root = str(daemon.get("data-root") or "") if isinstance(daemon, dict) else ""
    return root if root.startswith("/") else "/var/lib/docker"


class Context:
    """What the plan is computed from: the record, the lab, the platforms, the host.

    Attributes:
        host: The host.
        names: Pinka's names, paths and objects.
        family: The package manager's commands.
        record: The install record, or None.
        usable: The record decides (present and not legacy).
        pre: Its ``preexisting`` part ({} when not usable).
        added: Its ``added`` part ({} when not usable).
        changed: Settings pinka changed, with their value before.
        lab: The lab description ({} when missing).
        active: The active platform record, or None.
        rendered: What was rendered for the active platform, or None.
        retired: The retired platforms' records.
        kept: The kept-accounts file an earlier uninstall wrote ({} when missing
            or not to be trusted).
        kept_notes: The notes of kept accounts: the record's (taken over by
            the last install, not unlocked), the file's over them.
        kept_refused: Why that file is not trusted, or "".
        passwd: ``/etc/passwd`` by account.
        shadow: ``/etc/shadow`` by account.
        groups: ``/etc/group`` by group.
        pinka_root: The research space (the kept-accounts file names it when
            the lab description is gone).
        purge: Remove the lab's data too.
        remove_components: The components named with --remove-component.
        component_packages: Each component's packages (every source group).
        component_repos: Each component's repositories (every source group).
        keep_for_data: Components uninstall would remove that stay: for the researchers' work,
            for what is not pinka's in them, or because they did not tell what they hold; with why.
        incus_listed: Incus answered every question (plan_incus), so the plan knows all it holds.
        incus_unread: Why the plan does not know what Incus holds, or "".
        packages_unread: Why the plan does not know which packages are installed, or "".
        docker_unread: Why the plan does not know what Docker holds, or "".
        pool_sources: The paths the storage pools that are not pinka's keep their data at; None
            when Incus did not say.
        kept_data: At apply time, from the plan: the data of what stays (all_kept_places).
        personal_networks: The researchers' networks in Incus, whosever they are.
        docker_root: Docker's data root (``docker info``), /var/lib/docker by default.
    """

    incus_listed = False
    incus_unread = ""
    packages_unread = ""
    docker_unread = ""
    pool_sources: Sequence[str] | None = None
    personal_networks: Sequence[str] = ()
    kept_data: Sequence[Sequence[str]] | None = None

    def __init__(self, host: Host, params: Mapping[str, Any]) -> None:
        """Read everything the plan needs."""
        self.host = host
        self.names: dict[str, Any] = NAMES
        self.family: dict[str, Any] = dict(params.get("family") or {})
        self.component_packages: dict[str, list[str]] = dict(params.get("component_packages") or {})
        self.component_repos: dict[str, list[str]] = dict(params.get("component_repos") or {})
        # See above; plan_compose and plan_incus fill it, apply takes it from the plan.
        self.keep_for_data: dict[str, str] = {}
        # The items planned so far (build_plan fills it phase by phase).
        self.planned: list[Item] = []
        # At apply time, from the plan: the accounts whose homes may go, and the
        # homes of the accounts the plan names (deletion_refusal).
        self.exempt: set[str] | None = None
        self.plan_homes: list[tuple[str, str]] = []
        # At apply time, the plan's run mark: the entries this run writes carry it.
        self.run = ""
        self.purge = bool(params.get("purge_data"))
        self.remove_components = [str(c) for c in params.get("remove_components") or []]
        self.machine = str(params.get("machine") or "")
        self.session: dict[str, Any] = dict(params.get("session") or {})
        self.opt_existed = bool(params.get("opt_existed", True))
        record = read_json(host, self.names["record"])
        self.record = record if isinstance(record, dict) else None
        self.legacy = bool(self.record and self.record.get("legacy"))
        self.usable = self.record is not None and not self.legacy
        self.pre: dict[str, Any] = (self.record or {}).get("preexisting", {}) if self.usable else {}
        self.added: dict[str, Any] = (self.record or {}).get("added", {}) if self.usable else {}
        self.changed: dict[str, Any] = dict(self.added.get("changed") or {})
        lab = read_json(host, self.names["lab"])
        self.lab: dict[str, Any] = lab if isinstance(lab, dict) else {}
        active = read_json(host, self.names["active_platform"])
        self.active = active if isinstance(active, dict) and active.get("name") else None
        rendered = read_json(host, self.names["rendered_platform"])
        self.rendered = (
            rendered
            if isinstance(rendered, dict)
            and self.active
            and rendered.get("platform") == self.active["name"]
            else None
        )
        self.retired = [
            r
            for r in (read_json(host, p) for p in host.glob(self.names["retired_platforms"]))
            if isinstance(r, dict) and isinstance(r.get("active"), dict)
        ]
        self.kept_refused = untrusted(host, self.names["kept_accounts"])
        kept = None if self.kept_refused else read_json(host, self.names["kept_accounts"])
        self.kept: dict[str, Any] = kept if isinstance(kept, dict) else {}
        # The notes of kept accounts the last install took over and no role
        # unlocked (the record's kept_accounts), then the note file's. Only an
        # entry with the account's UID now counts (kept_entries), and where
        # both count, the file's, which comes later, wins (plan_kept_accounts).
        part = (self.record or {}).get("kept_accounts")
        found = part.get("accounts") if isinstance(part, dict) else None
        from_record: list[Any] = found if isinstance(found, list) else []
        found = self.kept.get("accounts")
        from_file: list[Any] = found if isinstance(found, list) else []
        self.kept_notes: list[Any] = [*from_record, *from_file]
        passwd = host.read_db("/etc/passwd")
        self.passwd = parse_db(passwd, 6)
        # Every entry's home as written, a repeated name included (the deletion rule);
        # None when a host's /etc/passwd cannot be read (every path stays then).
        self.passwd_homes: list[tuple[str, str]] | None = (
            None if passwd is None and host.root == "/" else passwd_homes(passwd)
        )
        # The accounts earlier uninstalls removed (record_removed writes it).
        self.removed, self.removed_refused = removed_record(host, self.names["removed_accounts"])
        self.shadow = parse_db(host.read_db("/etc/shadow"), 8)
        self.groups = parse_db(host.read_db("/etc/group"), 3)
        self.pinka_root = str(
            self.lab.get("pinka_root") or self.kept.get("lab_root") or self.names["pinka_root"]
        )
        # The lab root's identity (the install record's lab_root, or the one an earlier
        # uninstall copied into the kept-accounts note), and the lab roots kept elsewhere.
        self.lab_root_identity, self.kept_lab_roots = lab_root_sources(self.record, self.kept)
        self.docker_root = docker_root(host)

    def component_data(self, component: str) -> list[str]:
        """Where a component keeps its data on this host."""
        data = list(self.names["component_data"].get(component, []))
        if component == "docker":
            data[0] = self.docker_root
        return data

    def delete(self, path: str) -> str:
        """Delete a path, file or tree, if the deletion rule lets it go; else why it stays.

        Every deletion of uninstall goes through here (deletion_refusal).
        """
        why = deletion_refusal(self, path)
        if not why:
            self.host.remove(path)
        return why

    def delete_empty_dir(self, path: str) -> str:
        """Delete an empty directory, if the deletion rule lets it go; else why it stays."""
        why = deletion_refusal(self, path)
        if not why:
            self.host.path(path).rmdir()
        return why

    @property
    def record_state(self) -> str:
        """``present``, ``legacy`` or ``missing``."""
        if self.record is None:
            return "missing"
        return "legacy" if self.legacy else "present"

    def origin(self, component: str) -> str:
        """Who installed a component: ``pinka``, ``pre-existing`` or ``unknown`` (no usable record)."""
        if not self.usable:
            return "unknown"
        added = self.added.get("components") or {}
        return "pinka" if added.get(RECORD_COMPONENT.get(component, component)) else "pre-existing"

    def removes(self, component: str) -> bool:
        """Whether uninstall removes a component: pinka's, or named with --remove-component.

        Never one that the plan keeps (keep_for_data).
        """
        if component in self.keep_for_data:
            return False
        origin = self.origin(component)
        return origin == "pinka" or (origin == "unknown" and component in self.remove_components)

    def platforms(self) -> list[dict[str, Any]]:
        """The active platform's record and every retired one's."""
        found = [self.active] if self.active else []
        return found + [r["active"] for r in self.retired]

    def unit_file(self, name: str) -> str:
        """The path of a unit file pinka writes."""
        return f"{self.names['unit_dir']}/{name}"


# The command that tells whether a shared component is on the host.
COMPONENT_COMMANDS = {
    "docker": "docker",
    "incus": "incus",
    "tailscale": "tailscale",
    "nvidia": "nvidia-smi",
}


def kept_component(ctx: Context, phase: str, component: str, title: str) -> list[Item]:
    """The keep item of a shared component uninstall leaves, when it is there and has none yet."""
    named = any(i["kind"] == "component" and i["name"] == title for i in ctx.planned)
    if named or not ctx.host.has(COMPONENT_COMMANDS[component]):
        return []
    origin = ctx.origin(component)
    if origin == "pre-existing":
        return [item(phase, "component", title, "keep", "it existed before pinka; kept as it is")]
    if origin == "unknown" and component not in ctx.remove_components:
        return [
            item(
                phase,
                "component",
                title,
                "keep",
                f"origin unknown (no install record); --remove-component {component} removes it",
            )
        ]
    return []


# --- the plan, phase by phase ------------------------------------------------------------------


def kept_copies(ctx: Context) -> list[dict[str, Any]]:
    """The copies uninstall keeps of files below pinka's paths that exist here.

    A link counts when its target does. The backup's access (its key and settings) is kept also with
    --purge-data, because uninstall never deletes the backups; the records
    and attestations are the lab's data and go with --purge-data.
    """
    return [
        c
        for c in ctx.names["kept_copies"]
        if (c["always"] or not ctx.purge) and ctx.host.path(c["source"]).exists()
    ]


def plan_keep(ctx: Context) -> list[Item]:
    """What stays though it lies below pinka's paths: copied to the keep directory first."""
    keep_dir = ctx.names["keep_dir"]
    return [
        item(
            "keep",
            "keep_copy",
            c["source"],
            "keep",
            f"{c['what']}: copied to {keep_dir}/{c['dest']} (root only) before the path goes",
            dest=f"{keep_dir}/{c['dest']}",
        )
        for c in kept_copies(ctx)
    ]


def plan_platform(ctx: Context) -> list[Item]:
    """Drain the platform and stop the lab: ``pinka stop``."""
    if not (ctx.active or ctx.host.exists(ctx.unit_file("pinka-lab.target"))):
        return []
    what = f"drain the platform {ctx.active['name']}, " if ctx.active else ""
    return [
        item(
            "platform",
            "stop",
            "pinka stop",
            "remove",
            f"{what}idle the GPU arbiter, stop pinka-platform.target and pinka-lab.target",
            platform=ctx.active["name"] if ctx.active else "",
        )
    ]


def platform_units(ctx: Context) -> list[str]:
    """The unit names of the active and the retired platforms, with their suffixes."""
    found = set()
    for platform in ctx.platforms():
        for unit in (platform.get("names") or {}).get("units", []):
            for suffix in (".service", ".socket", ".timer", ".path", ".target"):
                if ctx.host.exists(ctx.unit_file(f"{unit}{suffix}")):
                    found.add(f"{unit}{suffix}")
    for unit in (ctx.rendered or {}).get("units", []):
        name = str(unit.get("name", ""))
        if name and ctx.host.exists(ctx.unit_file(name)):
            found.add(name)
    return sorted(found)


def plan_units(ctx: Context) -> list[Item]:
    """Pinka's units, timers, sockets, slices and targets, and the platforms'."""
    prefix = ctx.names["unit_prefix"]
    pinka = [
        Path(p).name
        for p in ctx.host.glob(f"{ctx.names['unit_dir']}/{prefix}*")
        if not p.endswith(".d") and not ctx.host.is_dir(p)
    ]
    platform = set(platform_units(ctx))
    units = sorted(set(pinka) | platform)
    order = {"target": 0, "timer": 1, "socket": 2, "path": 2, "service": 3, "slice": 4}
    units.sort(key=lambda u: (order.get(u.rsplit(".", 1)[-1], 3), u))
    return [
        item(
            "units",
            "unit",
            u,
            "remove",
            "the platform's unit" if u in platform else "pinka's unit",
            template=u.split(".", 1)[0].endswith("@"),
        )
        for u in units
    ]


def compose_images(ctx: Context, containers: Sequence[Mapping[str, Any]]) -> list[str]:
    """The image references pinka pulled: the lab's pins, the platforms' job images, its containers'."""
    refs = {str(v) for v in (ctx.lab.get("containers") or {}).values()}
    gpu = (ctx.lab.get("gpu") or {}).get("image")
    if gpu:
        refs.add(str(gpu))
    for job in ((ctx.rendered or {}).get("training") or {}).get("jobs", []):
        if job.get("image"):
            refs.add(str(job["image"]))
    refs.update(str(c.get("Image")) for c in containers if c.get("Image"))
    return sorted(r for r in refs if r)


def labels(container: Mapping[str, Any]) -> dict[str, str]:
    """A container's labels from ``docker ps --format json`` (``a=b,c=d``)."""
    found = {}
    for pair in str(container.get("Labels") or "").split(","):
        key, sep, value = pair.partition("=")
        if sep:
            found[key] = value
    return found


def is_pinka_container(ctx: Context, container: Mapping[str, Any]) -> bool:
    """A container of pinka's Compose projects, or one named like pinka's."""
    project = labels(container).get("com.docker.compose.project", "")
    return (
        shown_name(container).startswith(ctx.names["container_prefix"])
        or project in ctx.names["compose_projects"]
    )


class DockerUnreadError(Exception):
    """Docker did not answer a question: what it holds is not known."""


def shown_name(container: Mapping[str, Any]) -> str:
    """A container's own name; ``docker ps`` lists the names its links give it too (``web/db``)."""
    names = str(container.get("Names") or "").split(",")
    return next((n for n in names if n and "/" not in n), names[0])


def docker_list(ctx: Context, what: str, *argv: str) -> list[dict[str, Any]]:
    """A listing of Docker's, one JSON object per line; empty only when Docker says so.

    Args:
        ctx: The host.
        what: What is listed, for the operator.
        *argv: The command after ``docker``.

    Raises:
        DockerUnreadError: The command failed, or a line of its answer is no object.
    """
    rc, out, _ = ctx.host.run(["docker", *argv, "--format", "{{json .}}"])
    found = json_lines(out)
    if rc != 0 or len(found) != sum(1 for line in out.splitlines() if line.strip()):
        raise DockerUnreadError(what)
    return found


def docker_gone_answer(rc: int, out: str, err: str) -> bool:
    """Whether Docker said that the object asked for is not there, and nothing else."""
    return rc != COMMAND_MISSING and all(
        re.search(GONE["docker"], line, re.IGNORECASE) for line in error_lines(rc, out, err)
    )


def docker_container(ctx: Context, container: Mapping[str, Any]) -> dict[str, Any]:
    """What ``docker inspect`` says of a listed container; {} when it has gone since.

    Raises:
        DockerUnreadError: Docker did not say it.
    """
    rc, out, err = ctx.host.run(
        ["docker", "container", "inspect", "--format", "{{json .}}", str(container.get("ID"))]
    )
    if rc != 0 and docker_gone_answer(rc, out, err):
        return {}
    found = json_lines(out)
    if rc != 0 or len(found) != 1:
        raise DockerUnreadError(f"container {shown_name(container)}")
    return found[0]


def plan_compose(ctx: Context) -> list[Item]:
    """What goes of Docker; neither it nor its data while it holds what is not pinka's.

    As with Incus (plan_incus), a question that Docker does not answer never
    counts as "there is none".
    """
    if not ctx.host.has("docker"):
        return docker_gone(ctx)
    if not ctx.host.ok(["docker", "info", "--format", "{{.ID}}"]):
        return not_read(
            ctx,
            "docker",
            "Docker does not answer",
            "start it ('sudo systemctl start docker.socket docker.service'; then 'sudo docker ps "
            "--all' answers)",
        )
    try:
        return docker_objects(ctx)
    except DockerUnreadError as unread:
        return not_read(
            ctx,
            "docker",
            f"Docker did not list its {unread}",
            "find out why ('sudo journalctl -u docker.service')",
        )


def docker_gone(ctx: Context) -> list[Item]:
    """A Docker that is not installed any more: its data stays while it holds containers or volumes.

    Their directories tell without Docker. Pinka's own containers went with the
    uninstall that removed Docker, and they have no volumes.
    """
    if not (ctx.purge and ctx.removes("docker")):
        return []
    left = []
    for root in (ctx.docker_root, f"{ctx.docker_root}/[0-9]*.[0-9]*"):  # the second: userns-remap
        for kind in ("containers", "volumes"):
            count = sum(1 for p in ctx.host.glob(f"{root}/{kind}/*") if ctx.host.is_dir(p))
            if count:
                left.append(f"{count} {kind if count > 1 else kind[:-1]}")
    if not left:
        return []
    ctx.keep_for_data["docker"] = (
        f"Docker is not installed any more, and its data ({ctx.docker_root}) still holds "
        f"{' and '.join(left)}, which may not be pinka's: it stays, with any package left of it. "
        "If you need nothing in it, remove it yourself (docs/how-to/uninstall.md, What is not "
        "pinka's in Docker or Incus)"
    )
    return [item("compose", "component", "Docker Engine", "keep", ctx.keep_for_data["docker"])]


def docker_strangers(
    ctx: Context, ours: Sequence[Mapping[str, Any]], others: Sequence[str]
) -> list[str]:
    """What Docker holds that is not pinka's: containers and volumes, by name.

    A volume is pinka's when a container of pinka's uses it or its Compose
    project is pinka's.
    """
    mounted = {
        str(mount.get("Name"))
        for container in ours
        for mount in docker_container(ctx, container).get("Mounts") or []
        if mount.get("Type") == "volume"
    }
    volumes = sorted(
        str(v.get("Name"))
        for v in docker_list(ctx, "volumes", "volume", "ls")
        if v.get("Name") not in mounted
        and labels(v).get("com.docker.compose.project", "") not in ctx.names["compose_projects"]
    )
    return [
        f"the {kind}{'' if len(names) == 1 else 's'} {', '.join(names)}"
        for kind, names in (("container", others), ("volume", volumes))
        if names
    ]


def delete_first(title: str) -> str:
    """What to do about what is not pinka's in a component that would go without it."""
    return (
        f"{title} and its data stay for it, also with --purge-data. If {title} is to go, stop "
        "here, delete that yourself (move what you need to another machine first), and start the "
        "uninstall again (docs/how-to/uninstall.md, What is not pinka's in Docker or Incus)"
    )


def docker_objects(ctx: Context) -> list[Item]:
    """Pinka's containers, Compose networks and images; nobody else's.

    Raises:
        DockerUnreadError: Docker did not answer one of the questions.
    """
    host = ctx.host
    containers = docker_list(ctx, "containers", "ps", "--all", "--no-trunc")
    ours = [c for c in containers if is_pinka_container(ctx, c)]
    items = [
        item(
            "compose", "container", shown_name(c), "remove", "pinka's container", object=c.get("ID")
        )
        for c in ours
    ]
    others = {shown_name(c): c for c in containers if c not in ours}
    used: dict[str, str] = {}
    attached: dict[str, str] = {}
    for name, listed in sorted(others.items()):
        container = docker_container(ctx, listed)
        used.setdefault(str(container.get("Image")), name)
        for network in (container.get("NetworkSettings") or {}).get("Networks") or {}:
            attached.setdefault(network, name)
    for network in docker_list(ctx, "networks", "network", "ls", "--no-trunc"):
        name = str(network.get("Name"))
        project = labels(network).get("com.docker.compose.project", "")
        if name in ctx.names["docker_networks"] or project in ctx.names["compose_projects"]:
            user = attached.get(name)
            why = f"the container {user}, which is not pinka's, is attached to it"
            items.append(
                item("compose", "network", name, "keep", why)
                if user
                else item("compose", "network", name, "remove", "pinka's network")
            )
    for ref in compose_images(ctx, ours):
        rc, out, err = host.run(["docker", "image", "inspect", "--format", "{{.Id}}", ref])
        if rc != 0:
            if not docker_gone_answer(rc, out, err):
                raise DockerUnreadError(f"image {ref}")
            continue
        user = used.get(out.strip(), "")
        if user:
            items.append(
                item(
                    "compose",
                    "image",
                    ref,
                    "keep",
                    f"the container {user}, which is not pinka's, uses it",
                )
            )
        else:
            items.append(item("compose", "image", ref, "remove", "pulled by pinka"))
    strangers = docker_strangers(ctx, ours, sorted(others))
    if strangers and ctx.removes("docker"):
        ctx.keep_for_data["docker"] = (
            f"it holds what is not pinka's: {'; '.join(strangers)}. {delete_first('Docker')}"
        )
        items.append(
            item("compose", "component", "Docker Engine", "keep", ctx.keep_for_data["docker"])
        )
    return items


def incus_query(ctx: Context, url: str) -> Any:  # noqa: ANN401 - JSON value
    """``incus query URL`` as JSON, or None."""
    return query_json(ctx.host, ["incus", "query", url])


class IncusUnreadError(Exception):
    """Incus did not answer a question: what it holds is not known."""


def incus_list(ctx: Context, what: str, url: str, kind: type = dict) -> list[Any]:
    """A listing of Incus's, empty only when Incus says so.

    Args:
        ctx: The host.
        what: What is listed, for the operator.
        url: The listing.
        kind: The type of its entries.

    Returns:
        The entries.

    Raises:
        IncusUnreadError: The query failed, or its answer is not such a list.
    """
    found = incus_query(ctx, url)
    if not isinstance(found, list) or not all(isinstance(e, kind) for e in found):
        raise IncusUnreadError(what)
    return found


def incus_scope(ctx: Context) -> tuple[str, set[str]]:
    """Which Incus objects are pinka's here.

    Returns:
        The mode (``all``: pinka installed Incus, every object of pinka's goes;
        ``recorded``: an Incus that existed before pinka, only what the record
        names; ``names``: no usable record, only pinka's reserved names) and
        the recorded objects (``kind:name``).
    """
    origin = ctx.origin("incus")
    if origin == "pinka":
        return "all", set()
    if origin == "pre-existing":
        return "recorded", {str(o) for o in ctx.added.get("incus_objects") or []}
    return "names", set()


def plan_incus(ctx: Context) -> list[Item]:
    """What goes of Incus; nothing in it, nor its data, unless Incus told all that it holds.

    A question that Incus does not answer never counts as "there is none": somebody
    else's work could go with the data.
    """
    data = ctx.names["component_data"]["incus"][0]
    if not ctx.host.has("incus"):
        # Without --purge-data the data stays anyway, and what is left of the packages goes.
        if not (ctx.purge and ctx.removes("incus") and ctx.host.exists(data)):
            return []
        ctx.incus_unread = "Incus is not installed any more"
        ctx.keep_for_data["incus"] = (
            f"{ctx.incus_unread}, so nobody can tell whether its data ({data}) is pinka's alone: "
            "it stays, with any package left of it. If you need nothing in it, remove it yourself "
            "(docs/how-to/uninstall.md, Incus that does not answer)"
        )
        return [item("incus", "component", "Incus", "keep", ctx.keep_for_data["incus"])]
    start = (
        "start it ('sudo systemctl start incus.socket incus.service'; then 'sudo incus list "
        "--all-projects' answers)"
    )
    if not isinstance(incus_query(ctx, "/1.0"), dict):
        return not_read(ctx, "incus", "Incus does not answer", start)
    try:
        items = incus_objects(ctx)
    except IncusUnreadError as unread:
        ctx.keep_for_data.pop("incus", None)
        return not_read(
            ctx,
            "incus",
            f"Incus did not list its {unread}",
            "find out why ('sudo journalctl -u incus.service')",
        )
    ctx.incus_listed = True
    return items


def not_read(ctx: Context, component: str, why: str, remedy: str) -> list[Item]:
    """Docker or Incus stays as it is, with its data: nobody can tell all that it holds.

    Args:
        ctx: The host; ``keep_for_data`` and ``docker_unread`` or ``incus_unread`` are set.
        component: ``docker`` or ``incus``.
        why: What it did not answer.
        remedy: What the operator can do about it.

    Returns:
        The one item that says so.
    """
    name = {"docker": "Docker", "incus": "Incus"}[component]
    phase, title = {"docker": ("compose", "Docker Engine"), "incus": ("incus", "Incus")}[component]
    setattr(ctx, f"{component}_unread", why)
    again = f"Stop here, {remedy}, and start the uninstall again"
    if ctx.removes(component):
        data = ", ".join(ctx.component_data(component))
        ctx.keep_for_data[component] = (
            f"{why}, so it may hold what is not pinka's: nothing in it is removed, and {name} and "
            f"its data ({data}) stay. {again}; or remove them yourself afterwards "
            f"(docs/how-to/uninstall.md, {name} that does not answer)"
        )
        return [item(phase, "component", title, "keep", ctx.keep_for_data[component])]
    whose = "its origin is unknown (no install record)"
    if ctx.origin(component) == "pre-existing":
        whose = "it existed before pinka"
    return [
        item(
            phase,
            "component",
            title,
            "keep",
            f"{whose}; {why}, so what pinka made in it stays too. {again} to have that removed",
        )
    ]


def directory_account(host: Host, uid: str) -> bool:
    """Whether an account has the UID, or nobody can tell (getent ends with 2 when none has)."""
    return host.has("getent") and host.run(["getent", "passwd", uid])[0] != GETENT_NONE


GETENT_NONE = 2


def personal_uids(ctx: Context) -> set[str]:
    """The UIDs of the lab's accounts, the removed ones too: incus-user names a project after each.

    Anyone in the group incus gets such a project, the host's other accounts too.
    """
    names = {*lab_researchers(ctx), *accounts_to_go(ctx)}
    # An account that is gone: no account that is there now has its UID.
    earlier = {str(e.get("uid")) for e in [*ctx.removed, *ctx.kept_notes] if isinstance(e, dict)}
    taken = {entry[1] for entry in ctx.passwd.values() if len(entry) > 1}
    # Also an account of a directory service, which is not in /etc/passwd.
    taken |= {uid for uid in earlier - taken if directory_account(ctx.host, uid)}
    return {ctx.passwd[n][1] for n in names if n in ctx.passwd} | (earlier - taken)


def incus_strangers(
    listed: Mapping[str, Mapping[str, Any]],
    lab: set[str],
    instances: Sequence[Mapping[str, Any]],
    volumes: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[str]:
    """The projects in Incus that are not pinka's, each with what it holds.

    Args:
        listed: The projects and storage pools as Incus lists them (``kind:name``).
        lab: Pinka's projects and the researchers'.
        instances: Every instance.
        volumes: Every pool's volumes.

    Returns:
        One phrase each. Incus's own project default counts only with an
        instance, a custom volume or a bucket in it, which are named.
    """
    held: dict[str, dict[str, list[str]]] = {}

    def add(project: object, kind: str, name: str) -> None:
        held.setdefault(str(project), {}).setdefault(kind, []).append(name)

    for instance in instances:
        add(instance.get("project"), "instance", str(instance.get("name")))
    for pool, entries in volumes.items():
        for volume in entries:
            if volume.get("type") == "custom":
                add(volume.get("project"), "volume", f"{pool}/{volume.get('name')}")
        for url in listed[f"pool:{pool}"].get("used_by") or []:
            parts = urlsplit(str(url))
            _, _, bucket = parts.path.partition("/buckets/")
            if bucket:
                project = parse_qs(parts.query).get("project", ["default"])[0]
                add(project, "bucket", f"{pool}/{bucket}")
    projects = {i.partition(":")[2] for i in listed if i.startswith("project:")} - {"default"}
    found = []
    for project in sorted((projects | set(held)) - lab):
        what = [
            f"{kind}{'' if len(names) == 1 else 's'} {', '.join(sorted(names))}"
            for kind, names in sorted(held.get(project, {}).items())
        ]
        found.append(f"the project {project} ({'; '.join(what) or 'no instance or volume'})")
    return found


def incus_objects(ctx: Context) -> list[Item]:  # noqa: PLR0912, PLR0915 - one pass over Incus's objects in removal order
    """The Incus objects pinka created, in removal order, the pool last.

    Raises:
        IncusUnreadError: Incus did not answer one of the questions.
    """
    host, names = ctx.host, ctx.names["incus"]
    mode, recorded = incus_scope(ctx)
    personal = names["personal_project_patterns"] + names["personal_network_patterns"]
    uids = personal_uids(ctx)

    def ours(kind: str, name: str, patterns: Sequence[str] = ()) -> bool:
        if not_described(f"{kind}:{name}"):
            return False
        if mode == "recorded":
            return f"{kind}:{name}" in recorded
        if matches(name, personal) and (mode == "names" or name.rpartition("-")[2] not in uids):
            return False
        return name in names[f"{kind}s"] or matches(name, patterns)

    listed = {
        f"{kind}:{entry.get('name', '')}": entry
        for kind, what, listing in (
            ("project", "projects", "projects"),
            ("pool", "storage pools", "storage-pools"),
        )
        for entry in incus_list(ctx, what, f"/1.0/{listing}?recursion=1")
    }

    def not_described(ident: str) -> bool:
        """Whether an object has a name of pinka's that others use too, and not its description."""
        wanted = names["descriptions"].get(ident)
        return wanted is not None and listed.get(ident, {}).get("description") != wanted

    pools = [i.partition(":")[2] for i in listed if i.startswith("pool:")]
    # Before any other question: where somebody's data is must be known even when one fails.
    ctx.pool_sources = [
        source
        for pool in pools
        if not ours("pool", pool)
        and (source := str((listed[f"pool:{pool}"].get("config") or {}).get("source") or ""))
        and source.startswith("/")
    ]
    projects = [i.partition(":")[2] for i in listed if i.startswith("project:")]
    our_projects = [p for p in projects if ours("project", p, names["personal_project_patterns"])]
    instances = incus_list(ctx, "instances", "/1.0/instances?all-projects=true&recursion=1")
    volumes = {
        pool: incus_list(
            ctx,
            f"volumes in the storage pool {pool}",
            f"/1.0/storage-pools/{pool}/volumes?all-projects=true&recursion=1",
        )
        for pool in pools
    }
    # A researcher's personal project with instances or volumes is their
    # work: kept without --purge-data, and Incus with it.
    held = researchers_work(ctx, our_projects, instances, volumes)
    our_projects = [p for p in our_projects if p not in held]
    items: list[Item] = [
        item("incus", "project", p, "keep", f"a researcher's work: {what}; --purge-data removes it")
        for p, what in sorted(held.items())
    ]
    # Incus deletes no pool that something uses; an image's volume goes with it.
    using = {p: pool_users(listed[f"pool:{p}"], our_projects) for p in pools if ours("pool", p)}
    others = sorted(i for i in listed if not_described(i))
    unknown = [
        f"project:{p}"
        for p in projects
        if mode == "names" and matches(p, names["personal_project_patterns"])
    ]
    strangers = [
        *(f"the storage pool {i.partition(':')[2]}" for i in others if i.startswith("pool:")),
        *incus_strangers(listed, {*our_projects, *held}, instances, volumes),
    ]
    if ctx.removes("incus"):
        # Its data would go with Incus now (--purge-data), or find no Incus to run it.
        if strangers:
            ctx.keep_for_data["incus"] = (
                f"it holds what is not, or may not be, pinka's: {'; '.join(strangers)}. "
                f"{delete_first('Incus')}"
            )
        elif held:
            ctx.keep_for_data["incus"] = (
                f"it holds the researchers' work ({', '.join(sorted(held))}); "
                "--purge-data removes it with Incus"
            )
        elif any(using.values()) and not ctx.purge:
            ctx.keep_for_data["incus"] = (
                "projects that stay use pinka's storage pool "
                f"({', '.join(sorted({p for users in using.values() for p in users}))}); "
                "--purge-data removes them with Incus"
            )
    items += [
        item(
            "incus",
            "project",
            ident.partition(":")[2],
            "keep",
            "a personal project's name is incus-user's too; origin unknown",
        )
        for ident in unknown
    ]
    items += [
        item(
            "incus",
            ident.partition(":")[0],
            ident.partition(":")[2],
            "keep",
            "others use this name too, and it does not carry pinka's description",
        )
        for ident in others
    ]
    for instance in instances:
        if instance.get("project") in our_projects:
            items.append(
                item(
                    "incus",
                    "instance",
                    f"{instance['project']}/{instance['name']}",
                    "remove",
                    "an instance in pinka's project",
                    project=instance["project"],
                    object=instance["name"],
                )
            )
    upstream = {Path(p).name for p in host.glob(f"{ctx.pinka_root}/images/_upstream/*/*")}
    for image in incus_list(ctx, "images", "/1.0/images?all-projects=true&recursion=1"):
        fingerprint = str(image.get("fingerprint", ""))
        properties = image.get("properties") or {}
        project = str(image.get("project") or "default")
        pinka_built = names["image_property"] in properties
        if mode == "recorded":
            mine = pinka_built or f"image:{fingerprint}" in recorded or project in our_projects
        else:
            mine = (
                pinka_built
                or project in our_projects
                or (mode == "all" and fingerprint in upstream)
            )
        if mine:
            aliases = ", ".join(a.get("name", "") for a in image.get("aliases") or [])
            items.append(
                item(
                    "incus",
                    "image",
                    f"{project}/{aliases or fingerprint[:12]}",
                    "remove",
                    "an image pinka built or brought in",
                    project=project,
                    object=fingerprint,
                )
            )
    for pool in pools:
        for volume in volumes[pool]:
            if volume.get("type") == "custom" and volume.get("project") in our_projects:
                items.append(
                    item(
                        "incus",
                        "volume",
                        f"{volume['project']}/{pool}/{volume['name']}",
                        "remove",
                        "a volume in pinka's project",
                        project=volume["project"],
                        pool=pool,
                        object=volume["name"],
                    )
                )
    for project in our_projects:
        for profile in incus_list(
            ctx,
            f"profiles of the project {project}",
            f"/1.0/profiles?project={project}&recursion=1",
        ):
            if profile.get("name") != "default":
                items.append(
                    item(
                        "incus",
                        "profile",
                        f"{project}/{profile['name']}",
                        "remove",
                        "a profile of pinka's project",
                        project=project,
                        object=profile["name"],
                    )
                )
    items += [
        item("incus", "project", p, "remove", "pinka's project", object=p)
        for p in our_projects
        if p != "default"
    ]
    managed = [
        n for n in incus_list(ctx, "networks", "/1.0/networks?recursion=1") if n.get("managed")
    ]
    networks = [str(n.get("name", "")) for n in managed]
    # Incus deletes no network that something uses either.
    attached = {str(n.get("name", "")): pool_users(n, our_projects) for n in managed}
    run_networks = {
        str(n.get("name", ""))
        for n in managed
        if matches(str(n.get("name", "")), names["run_network_patterns"])
        and n.get("description") == names["run_network_description"]
    }
    ctx.personal_networks = [n for n in networks if matches(n, names["personal_network_patterns"])]
    if mode == "names" and not ctx.removes("incus"):
        items += [
            item(
                "incus",
                "network",
                n,
                "keep",
                "a personal network's name is incus-user's too; origin unknown",
            )
            for n in ctx.personal_networks
        ]
    # A kept personal project keeps its network (incusbr-<uid> of user-<uid>).
    held_networks = {f"incusbr-{p.split('-', 1)[1]}" for p in held}
    items += [
        item("incus", "network", n, "keep", "the network of a researcher's kept project")
        for n in networks
        if n in held_networks
    ]
    our_networks = [
        n
        for n in networks
        if (n in run_networks or ours("network", n, names["personal_network_patterns"]))
        and n not in held_networks
    ]
    # Only Incus's own profiles are left then: anything more would keep Incus.
    ends_with_incus = (
        "a profile of Incus's own uses it, so it goes with Incus (a bridge that is left ends when "
        "the host restarts)"
    )
    our_networks.sort(key=lambda n: (n not in run_networks, n))
    for network in our_networks:
        users = attached[network]
        items.append(
            item(
                "incus",
                "network",
                network,
                "keep",
                ends_with_incus
                if ctx.removes("incus")
                else f"projects that stay use it ({', '.join(users)})",
            )
            if users
            else item("incus", "network", network, "remove", "pinka's network", object=network)
        )
    going = {n for n in our_networks if not attached[n] or ctx.removes("incus")}
    for acl in incus_list(ctx, "network ACLs", "/1.0/network-acls?recursion=1"):
        name = str(acl.get("name", ""))
        if not ours("acl", name):
            continue
        users = acl_users(acl, our_projects, going)
        items.append(
            item(
                "incus",
                "acl",
                name,
                "keep",
                ends_with_incus
                if ctx.removes("incus")
                else f"what stays uses it ({', '.join(users)})",
            )
            if users
            else item("incus", "acl", name, "remove", "pinka's network ACL", object=name)
        )
    platform_certificates = {
        str(c.get("name"))
        for c in (ctx.rendered or {}).get("incus_certificates", [])
        if c.get("name")
    }
    for certificate in incus_list(ctx, "certificates", "/1.0/certificates?recursion=1"):
        name = str(certificate.get("name", ""))
        if mode == "recorded":
            mine = f"certificate:{name}" in recorded or name in platform_certificates
        else:
            mine = name.startswith(names["certificate_prefix"]) or name in platform_certificates
        if mine:
            items.append(
                item(
                    "incus",
                    "certificate",
                    name,
                    "remove",
                    "a client certificate pinka trusted",
                    object=str(certificate.get("fingerprint", "")),
                )
            )
    for pool in pools:
        if not ours("pool", pool):
            continue
        # When Incus goes with its data, so does all it holds.
        if held or (using[pool] and not (ctx.purge and ctx.removes("incus"))):
            why = "the researchers' kept projects use it"
            if not held:
                why = f"projects that stay use it ({', '.join(using[pool])})"
            if ctx.purge:
                why += (
                    "; no note of it stays, so before another install move what uses it to a pool "
                    "of its own and delete it (docs/how-to/uninstall.md, What is not pinka's in "
                    "Docker or Incus)"
                )
            items.append(item("incus", "pool", pool, "keep", why, object=pool))
        else:
            items.append(
                item(
                    "incus",
                    "pool",
                    pool,
                    "remove",
                    "pinka's storage pool, removed last",
                    object=pool,
                )
            )
    for key, before in sorted(ctx.changed.items()):
        # Recorded on an Incus pinka adopted and on its own, which uninstall
        # may keep (the researchers' work) and whose data it keeps.
        if key.startswith("incus:config:") and mode in ("recorded", "all"):
            setting = key[len("incus:config:") :]
            items.append(
                item(
                    "incus",
                    "incus_config",
                    setting,
                    "restore",
                    f"set back to {before!r}, its value before pinka"
                    if before
                    else "unset, as before pinka",
                    value=before or "",
                )
            )
        elif key.startswith(INCUS_PROJECT_CONFIG) and mode in ("recorded", "all"):
            # incus:project:<project>:<key>; a project's name holds no colon.
            project, _, setting = key[len(INCUS_PROJECT_CONFIG) :].partition(":")
            if project and setting:
                items.append(
                    item(
                        "incus",
                        "incus_project_config",
                        f"{project} {setting}",
                        "restore",
                        f"set back to {before!r}, its value before pinka"
                        if before
                        else "unset, as before pinka",
                        project=project,
                        setting=setting,
                        value=before or "",
                    )
                )
    if "incus" in ctx.keep_for_data:
        items.append(item("incus", "component", "Incus", "keep", ctx.keep_for_data["incus"]))
    return items + kept_component(ctx, "incus", "incus", "Incus")


def acl_users(
    acl: Mapping[str, Any], removed: Sequence[str], networks: Collection[str]
) -> list[str]:
    """What stays and uses a network ACL: networks, and projects by their instances and profiles.

    Args:
        acl: The ACL, as Incus lists it.
        removed: The projects that are removed with what they hold.
        networks: The networks that are removed.
    """
    urls = [str(u) for u in acl.get("used_by") or []]
    of_networks = [u for u in urls if urlsplit(u).path.startswith("/1.0/networks/")]
    names = {urlsplit(u).path.rsplit("/", 1)[-1] for u in of_networks}
    return [
        *(f"the network {n}" for n in sorted(names - set(networks))),
        *pool_users({"used_by": [u for u in urls if u not in of_networks]}, removed),
    ]


def pool_users(pool: Mapping[str, Any], removed: Sequence[str]) -> list[str]:
    """The projects that stay and use a storage pool or a network; Incus does not delete it then.

    Args:
        pool: The pool, as Incus lists it (``used_by``: the URLs of what uses it).
        removed: The projects that are removed with what they hold.

    Returns:
        The projects, sorted. An image does not count: its volume goes with the pool.
    """
    found = set()
    for url in pool.get("used_by") or []:
        parts = urlsplit(str(url))
        project = parse_qs(parts.query).get("project", ["default"])[0]
        if not parts.path.startswith("/1.0/images/") and project not in removed:
            found.add(project)
    return sorted(found)


def researchers_work(
    ctx: Context,
    projects: Sequence[str],
    instances: Sequence[Mapping[str, Any]],
    volumes: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, str]:
    """The personal projects among pinka's that hold instances or volumes, unless --purge-data.

    Returns:
        Each such project with what it holds.
    """
    if ctx.purge:
        return {}
    held: dict[str, str] = {}
    for project in projects:
        if not matches(project, ctx.names["incus"]["personal_project_patterns"]):
            continue
        count = sum(1 for i in instances if i.get("project") == project)
        vols = sum(
            1
            for pool in volumes.values()
            for v in pool
            if v.get("type") == "custom" and v.get("project") == project
        )
        if count or vols:
            held[project] = f"{count} instance(s), {vols} volume(s)"
    return held


def firewall_cmd(ctx: Context) -> list[str] | None:
    """firewall-cmd when firewalld runs, firewall-offline-cmd when it does not, or None."""
    if ctx.host.has("firewall-cmd") and ctx.host.ok(["firewall-cmd", "--state"]):
        return ["firewall-cmd", "--permanent"]
    if ctx.host.has("firewall-offline-cmd"):
        return ["firewall-offline-cmd"]
    return None


def kept_bridges(ctx: Context) -> set[str]:
    """The bridge patterns of the networks that stay with Incus, whose rules stay with them.

    The personal networks' stays whenever Incus does with such a network in it, whosever
    it is, or with what nobody knows; the others' with a network of pinka's that something uses.
    """
    if ctx.removes("incus") or not ctx.host.has("incus"):
        return set()
    networks = [i for i in ctx.planned if i["phase"] == "incus" and i["kind"] == "network"]
    going = {i["name"] for i in networks if i["action"] == "remove"}
    staying = {i["name"] for i in networks if i["action"] == "keep"}
    kept = {
        pattern
        for pattern in ctx.names["bridge_patterns"]
        if any(matches(name, [pattern.replace("+", "*")]) for name in staying)
    }
    if ctx.incus_unread or set(ctx.personal_networks) - going:
        kept.add("incusbr-+")
    return kept


def docker_user_rules(ctx: Context) -> list[Item]:
    """The DOCKER-USER rules pinka inserted for its Incus bridges, nothing else."""
    items = []
    patterns = set(ctx.names["bridge_patterns"]) - kept_bridges(ctx)
    for tool in ("iptables", "ip6tables"):
        if not ctx.host.has(tool):
            continue
        rc, out, _ = ctx.host.run([tool, "-S", "DOCKER-USER"])
        for line in out.splitlines() if rc == 0 else []:
            words = line.split()
            if words[:2] != ["-A", "DOCKER-USER"]:
                continue
            interfaces = {words[i + 1] for i, w in enumerate(words[:-1]) if w in ("-i", "-o")}
            if interfaces & patterns and words[-2:] == ["-j", "ACCEPT"]:
                items.append(
                    item(
                        "firewall",
                        "docker_user_rule",
                        f"{tool} {' '.join(words[1:])}",
                        "remove",
                        "pinka's rule for its Incus bridges",
                        tool=tool,
                        rule=words[2:],
                    )
                )
    return items


def guard_reason(ctx: Context) -> str:
    """Why the access guard goes: what it closed with consent is reachable again."""
    closed = [
        "the install's access path" if str(c) == "install_path" else str(c)
        for c in ctx.added.get("closed_access") or []
    ]
    if not closed:
        return "the access guard: listeners closed with consent are reachable again"
    return f"the access guard: {', '.join(closed)}, closed with consent, reachable again"


def plan_firewall(ctx: Context) -> list[Item]:  # noqa: PLR0912 - one branch per firewall
    """The firewall objects pinka added, and what it changed in the owner's zones.

    After them the firewall is as it was before pinka: every listener closed
    with the owner's consent (the table ``inet pinka_access_guard``) and the
    install's access path are reachable again.
    """
    host, items = ctx.host, []
    if host.has("nft"):
        rc, out, _ = host.run(["nft", "list", "tables"])
        for line in out.splitlines() if rc == 0 else []:
            words = line.split()
            if (
                words[:1] == ["table"]
                and words[2:]
                and words[2].startswith(ctx.names["nft_table_prefix"])
            ):
                why = guard_reason(ctx) if words[2] == "pinka_access_guard" else "pinka's table"
                items.append(item("firewall", "nft_table", f"{words[1]} {words[2]}", "remove", why))
    items += docker_user_rules(ctx)
    for interface in ctx.names["interfaces"] if host.has("ip") else []:
        if host.ok(["ip", "-o", "link", "show", interface]):
            items.append(item("firewall", "interface", interface, "remove", "pinka's interface"))
    command = firewall_cmd(ctx)
    if command is not None:
        for key, before in sorted(ctx.changed.items()):
            if key.startswith("firewalld:zone-of:"):
                interface = key[len("firewalld:zone-of:") :]
                items.append(
                    item(
                        "firewall",
                        "firewalld_interface",
                        interface,
                        "restore",
                        f"back to the zone {before}" if before else "in no zone, as before pinka",
                        zone=before or "",
                    )
                )
            elif key.startswith("firewalld:service:") and before == "absent":
                zone, _, service = key[len("firewalld:service:") :].rpartition(":")
                items.append(
                    item(
                        "firewall",
                        "firewalld_service",
                        f"{service} in the zone {zone}",
                        "remove",
                        "pinka opened it there",
                        zone=zone,
                        service=service,
                    )
                )
        rc, out, _ = host.run([*command, "--zone=trusted", "--list-interfaces"])
        for interface in out.split() if rc == 0 else []:
            if interface in set(ctx.names["firewalld_trusted_interfaces"]) - kept_bridges(ctx):
                items.append(
                    item(
                        "firewall",
                        "firewalld_trusted",
                        interface,
                        "remove",
                        "pinka's bridge in the trusted zone",
                    )
                )
        rc, out, _ = host.run([*command, "--get-zones"])
        for zone in out.split() if rc == 0 else []:
            if zone in ctx.names["firewalld_zones"]:
                items.append(item("firewall", "firewalld_zone", zone, "remove", "pinka's zone"))
    if host.has("ufw"):
        rc, out, _ = host.run(["ufw", "show", "added"])
        marker = f"comment '{ctx.names['ufw_comment']}'"
        for raw in out.splitlines() if rc == 0 else []:
            rule = raw.strip()
            if rule.startswith("ufw ") and rule.endswith(marker):
                items.append(item("firewall", "ufw_rule", rule, "remove", "pinka's rule"))
    return items


def plan_tailscale(ctx: Context) -> list[Item]:
    """The serve entries pinka added; a logout only when pinka joined the node."""
    host = ctx.host
    if not host.has("tailscale"):
        return []
    items = [
        item("tailscale", "serve", entry, "remove", "pinka added this serve entry", entry=entry)
        for entry in ctx.added.get("tailscale_serve") or []
    ]
    joined = bool((ctx.added.get("components") or {}).get("tailscale"))
    if joined or (ctx.origin("tailscale") == "unknown" and "tailscale" in ctx.remove_components):
        items.append(
            item("tailscale", "logout", "the tailnet node", "remove", "pinka joined it: log it out")
        )
    elif ctx.origin("tailscale") == "pre-existing":
        items.append(
            item(
                "tailscale",
                "component",
                "Tailscale",
                "keep",
                "logged in before pinka; kept as it is",
            )
        )
    else:
        items += kept_component(ctx, "tailscale", "tailscale", "Tailscale")
    return items


class PackagesUnreadError(Exception):
    """The package manager did not list the packages: which are installed is not known."""


def listed_packages(ctx: Context) -> dict[str, bool]:
    """The packages the package manager lists, and whether each is installed.

    dpkg also lists a package that was removed and not purged, for its
    configuration only (state config-files): that one is not installed.

    Raises:
        PackagesUnreadError: The listing failed. It never counts as "none".
    """
    rc, out, err = ctx.host.run(ctx.family["list"])
    if rc != 0:
        raise PackagesUnreadError(said_by(ctx.family["list"][0], error_line(rc, out, err)))
    found: dict[str, bool] = {}
    for line in out.splitlines():
        name, _, state = [*line.split(), "", "", ""][:3]
        if name:
            # A name of two architectures is installed when one of them is.
            found[name] = found.get(name, False) or state != "config-files"
    return found


def hold_blocks(text: str | None) -> list[str]:
    """The names of pinka's blocks (``# BEGIN pinka <name>``) in a file."""
    return re.findall(r"^# BEGIN pinka (.+?)\s*$", text or "", re.MULTILINE)


def rpm_key_packages(ctx: Context, fingerprints: Iterable[str]) -> dict[str, list[str]]:
    """The ``gpg-pubkey`` packages of rpm's keyring that hold the given keys."""
    rc, out, _ = ctx.host.run(
        ["rpm", "-q", "gpg-pubkey", "--qf", "%{NAME}-%{VERSION}-%{RELEASE}\\n"]
    )
    keys = out.split() if rc == 0 else []
    found = {}
    for fingerprint in fingerprints:
        ids = {fingerprint[-8:].lower(), fingerprint.lower()}
        held = [k for k in keys if k.split("-")[2:3] and k.split("-")[2] in ids]
        if held:
            found[fingerprint] = held
    return found


def package_item(ctx: Context, name: str) -> Item:
    """A package pinka installed; one whose purge deletes kept data is removed without purging."""
    why = purge_kept(ctx, name)
    if why:
        return item(
            "packages",
            "package",
            name,
            "remove",
            f"pinka installed it; removed, not purged: {why}",
            keep_config=True,
        )
    return item("packages", "package", name, "remove", "pinka installed it")


def guard_candidates(ctx: Context) -> list[str]:
    """The kept data directories guarded read-only while packages are removed."""
    paths = [ctx.pinka_root, ctx.names["keep_dir"], *ctx.names["logs"]]
    for component in sorted(ctx.names["component_data"]):
        if ctx.removes(component):
            paths += ctx.component_data(component)
    kept = [place for _, place in kept_places(ctx) if ctx.host.exists(place)]
    return [part for path in paths for part in guard_around(ctx.host, path, kept)]


def guard_around(host: Host, path: str, kept: Sequence[str]) -> list[str]:
    """What is guarded of a path: all of it, or all but the data of what stays and goes on running.

    A path that lies inside that data is the lab's own there, and is guarded.

    Args:
        host: The host.
        path: A kept data directory.
        kept: Where a component that stays writes its data.
    """
    real = host.real(path)
    met = {meets(real, host.real(place)) for place in kept}
    if "same" in met:
        return []
    if "holds" not in met:
        return [path]
    below = sorted(
        f"{real}/{p.name}" for p in host.path(real).iterdir() if p.is_dir() and not p.is_symlink()
    )
    return [part for child in below for part in guard_around(host, child, kept)]


def plan_holds_and_repos(
    ctx: Context, removed_components: Sequence[str], kept_packages: set[str]
) -> list[Item]:
    """Pinka's holds, repositories and keys; a component that stays keeps its own."""
    host, family, items = ctx.host, ctx.family, []
    method = family["hold_method"]
    files_before = ctx.pre.get("files") or {}
    # Without a record, one that is there and was not named stays too (kept_component).
    unnamed = {
        c: "its origin is unknown (no install record)"
        for c in COMPONENTS
        if ctx.origin(c) == "unknown"
        and c not in ctx.remove_components
        and host.has(COMPONENT_COMMANDS[c])
    }
    stays = {**unnamed, **ctx.keep_for_data}
    kept = sorted(stays)
    kept_repos = {f"pinka-{r}." for c in kept for r in ctx.component_repos.get(c, [])}
    if method in ("apt_preferences", "pacman_ignorepkg"):
        path = family["hold_file"]
        blocks = hold_blocks(host.read(path))
        mine = [b for b in blocks if b not in kept]
        items += [
            item("packages", "hold", b, "keep", f"{b} stays: {stays[b]}")
            for b in blocks
            if b in kept
        ]
        if mine:
            items.append(
                item(
                    "packages",
                    "hold_file",
                    path,
                    "remove",
                    f"pinka's holds: {', '.join(mine)}",
                    path=path,
                    blocks=mine,
                    delete_if_empty=method == "apt_preferences" and path not in files_before,
                )
            )
    else:
        held = list(ctx.added.get("holds") or [])
        for component in removed_components:
            held += ctx.component_packages.get(component, [])
        before = files_before.get(family["lock_file"]) or ""
        for name in sorted(set(held)):
            if re.search(rf"(^|[\s:/]){re.escape(name)}([-:\s.]|$)", before):
                items.append(item("packages", "hold", name, "keep", "it was held before pinka"))
            elif name in kept_packages:
                items.append(item("packages", "hold", name, "keep", "its component stays"))
            else:
                items.append(item("packages", "hold", name, "remove", "pinka held it"))
    for pattern in family["repo_globs"]:
        for path in host.glob(pattern):
            if any(Path(path).name.startswith(r) for r in kept_repos):
                items.append(item("packages", "repo_file", path, "keep", "its component stays"))
            else:
                items.append(
                    item("packages", "repo_file", path, "remove", "pinka's repository or key file")
                )
    return items


def plan_packages(ctx: Context) -> list[Item]:
    """Holds first, then repositories and keys, then pinka's packages, then their dependencies."""
    host, family, items = ctx.host, ctx.family, []
    listed = listed_packages(ctx)
    removed_components = [
        c for c in COMPONENTS if ctx.origin(c) == "unknown" and c in ctx.remove_components
    ]
    kept_packages = {n for c in ctx.keep_for_data for n in ctx.component_packages.get(c, [])}
    items += plan_holds_and_repos(ctx, removed_components, kept_packages)
    if family.get("rpm_keys"):
        recorded = [str(k) for k in ctx.added.get("repo_keys") or []]
        for fingerprint, held in sorted(rpm_key_packages(ctx, recorded).items()):
            items.append(
                item(
                    "packages",
                    "repo_key",
                    fingerprint,
                    "remove",
                    "pinka imported this key into rpm",
                    packages=held,
                )
            )
    names = list(ctx.added.get("packages") or [])
    for component in removed_components:
        names += ctx.component_packages.get(component, [])
    for name in sorted(set(names)):
        if name.startswith("/"):
            items.append(
                item("packages", "package", name, "keep", "a file requirement, not a package name")
            )
        elif name not in listed or (not listed[name] and purge_kept(ctx, name)):
            # Not there, or removed already with only a configuration that stays.
            continue
        elif name in ctx.names["never_remove_packages"]:
            items.append(
                item(
                    "packages",
                    "package",
                    name,
                    "keep",
                    "the SSH server stays: uninstall never stops SSH, and the purge of the SSH "
                    "server deletes the host keys",
                )
            )
        elif name in kept_packages:
            items.append(item("packages", "package", name, "keep", "its component stays"))
        else:
            items.append(package_item(ctx, name))
    removing = any(i["kind"] == "package" and i["action"] == "remove" for i in items)
    # An earlier run that removed some of the packages may have left dependencies.
    removed_before = any(not n.startswith("/") and not listed.get(n) for n in names)
    dependencies = ctx.usable and (removing or removed_before)
    if dependencies:
        items.append(
            item(
                "packages",
                "dependencies",
                "dependencies of pinka's packages",
                "remove",
                "only those absent at the first install that no package needs any more",
                # Never a package of a component that stays, whatever needs it.
                keep=sorted(
                    n
                    for c in COMPONENTS
                    if not ctx.removes(c)
                    for n in ctx.component_packages.get(c, [])
                ),
            )
        )
    if (removing or dependencies) and not ctx.purge:
        guarded = guard_candidates(ctx)
        items.insert(
            0,
            item(
                "packages",
                "guard",
                "the kept data",
                "keep",
                "mounted read-only while packages are removed, so that no package script can "
                f"delete it: {', '.join(guarded)}",
                paths=guarded,
            ),
        )
    if ctx.removes("nvidia"):
        items += [
            item(
                "packages",
                "mok",
                key,
                "keep",
                f"the Machine Owner Key stays enrolled in the firmware: mokutil --delete {key}, "
                "then reboot and confirm it in the MOK Manager",
            )
            for key in ctx.names["mok_keys"]
            if host.exists(key)
        ]
    items += kept_component(ctx, "packages", "docker", "Docker Engine")
    items += kept_component(ctx, "packages", "nvidia", "the NVIDIA driver")
    return items


def plan_memberships(ctx: Context) -> list[Item]:
    """Memberships and keys pinka added to accounts that existed before it, and memberships it took away."""
    items: list[Item] = []
    passwd, groups = ctx.passwd, ctx.groups
    for entry in ctx.added.get("memberships") or []:
        user, group = entry["user"], entry["group"]
        if user in members(groups, group):
            items.append(
                item(
                    "accounts",
                    "membership",
                    f"{user} in {group}",
                    "remove",
                    "pinka added it",
                    user=user,
                    group=group,
                )
            )
    for entry in ctx.added.get("keys") or []:
        user = entry["user"]
        if user in passwd:
            items.append(
                item(
                    "accounts",
                    "key",
                    f"{user}: {entry['key'][:40]}...",
                    "remove",
                    "pinka added this key",
                    user=user,
                    key=entry["key"],
                    home=passwd[user][4],
                )
            )
    before = ctx.pre.get("groups") or {}
    for group in ctx.names["restored_memberships"]:
        for user in before.get(group) or []:
            if user in passwd and group in groups and user not in members(groups, group):
                items.append(
                    item(
                        "accounts",
                        "membership",
                        f"{user} in {group}",
                        "restore",
                        "pinka took it away",
                        user=user,
                        group=group,
                    )
                )
    return items


# Why an account or group an earlier uninstall kept is pinka's.
KEPT_EARLIER = "an earlier uninstall kept it with the lab's data"


def kept_entries(ctx: Context, key: str) -> list[dict[str, Any]]:
    """The noted accounts (the record's and the file's) or groups that are still there with the noted ID.

    An account or group with the name but another UID or GID is not the one
    uninstall kept: it is left out.
    """
    db, ident, field = (ctx.passwd, "uid", 1) if key == "accounts" else (ctx.groups, "gid", 1)
    source = ctx.kept_notes if key == "accounts" else ctx.kept.get(key)
    return [
        dict(e)
        for e in source or []
        if isinstance(e, Mapping)
        and isinstance(e.get("name"), str)
        and e["name"] in db
        and len(db[e["name"]]) > field
        and db[e["name"]][field] == str(e.get(ident))
    ]


def accounts_to_go(ctx: Context) -> dict[str, str]:
    """The accounts uninstall would remove, with why each is pinka's."""
    accounts: dict[str, str] = {}
    for platform in ctx.platforms():
        for name in (platform.get("names") or {}).get("accounts_groups", []):
            accounts.setdefault(name, f"the platform {platform.get('name')}'s account")
    if ctx.usable:
        for name in ctx.added.get("accounts") or []:
            accounts.setdefault(name, "pinka created it")
        for name, package in package_accounts_to_go(ctx).items():
            accounts.setdefault(
                name, f"its package {package} created it; pinka installed the package"
            )
    else:
        for name in ctx.names["infra_accounts"]:
            home = (ctx.passwd.get(name) or ["", "", "", "", ""])[4]
            if home.startswith(ctx.names["account_home_prefix"]):
                accounts.setdefault(name, "pinka's reserved account")
    for entry in kept_entries(ctx, "accounts"):
        accounts.setdefault(entry["name"], KEPT_EARLIER)
    return accounts


def package_accounts_to_go(ctx: Context) -> dict[str, str]:
    """The accounts a package created that go with it: the record names the package as pinka's.

    Returns:
        Each account with the package that created it; none without a usable record.
    """
    if not ctx.usable:
        return {}
    added = set(ctx.added.get("packages") or [])
    return {
        name: str(entry["package"])
        for name, entry in ctx.names["package_accounts"].items()
        if entry["package"] in added and ctx.removes(str(entry["component"]))
    }


def groups_to_go(ctx: Context) -> dict[str, str]:  # noqa: PLR0912 - one source of pinka's groups each
    """The groups uninstall would remove, with why each is pinka's."""
    before = ctx.pre.get("groups") or {}
    group_names: dict[str, str] = {}
    for platform in ctx.platforms():
        for name in (platform.get("names") or {}).get("accounts_groups", []):
            group_names.setdefault(name, f"the platform {platform.get('name')}'s group")
    if ctx.usable:
        for name in ctx.added.get("groups") or []:
            group_names.setdefault(name, "pinka created it")
        for name in ctx.added.get("accounts") or []:
            if name not in before:
                group_names.setdefault(name, "the primary group of an account pinka created")
        for name, package in package_accounts_to_go(ctx).items():
            if name not in before:
                group_names.setdefault(
                    name, f"its package {package} created it; pinka installed the package"
                )
        for component, names in ctx.names["component_groups"].items():
            if ctx.removes(component):
                for name in names:
                    if name not in before:
                        group_names.setdefault(
                            name, "its package created it; pinka installed the package"
                        )
    else:
        for name in ctx.names["reserved_groups"] + ctx.names["infra_accounts"]:
            group_names.setdefault(name, "pinka's reserved group")
    for entry in kept_entries(ctx, "groups"):
        group_names.setdefault(entry["name"], KEPT_EARLIER)
    return {n: w for n, w in group_names.items() if n in ctx.groups and n not in before}


def today() -> int:
    """Today as shadow counts days: since 1970-01-01, UTC."""
    return int(time.time() // 86400)


def account_state(ctx: Context, name: str) -> dict[str, str]:
    """An account's IDs, home and login shell, and its shadow password field and expiry."""
    entry = list(ctx.passwd.get(name) or []) + [""] * 6
    shadow = list(ctx.shadow.get(name) or []) + [""] * 8
    return {
        "uid": entry[1],
        "gid": entry[2],
        "home": entry[4],
        "shell": entry[5],
        "password": shadow[0],
        "expire": shadow[6],
    }


# Added to the reason of an account --purge-data removes while its home stays.
HOME_STAYS = "its home stays (uninstall never deletes a home)"
# The start of the reason of a path the deletion rule keeps.
RULE_KEEPS = "stays: "


def service_accounts(ctx: Context) -> set[str]:
    """Infra's accounts and the platforms' accounts and groups (not the researchers)."""
    found = set(ctx.names["infra_accounts"])
    for platform in ctx.platforms():
        found.update((platform.get("names") or {}).get("accounts_groups", []))
    return found


def exempt_accounts(ctx: Context) -> set[str]:
    """The accounts whose homes may go: infra's and the platforms' that this uninstall removes.

    At apply time they come from the plan (``ctx.exempt``): their passwd lines may be gone.
    """
    names = [n for n, _ in ctx.passwd_homes or []]
    # A name that appears more than once in /etc/passwd: no entry of it is exempt.
    repeated = {n for n in names if names.count(n) > 1}
    if ctx.exempt is not None:
        # At apply: only names gone from the current /etc/passwd (an account of the
        # name written again since the accounts phase is no exception).
        return set(ctx.exempt) - set(names)
    if not ctx.purge:
        return set()
    before = set(ctx.pre.get("users") or [])
    return {
        name
        for name in accounts_to_go(ctx)
        if name in service_accounts(ctx) and name in ctx.passwd and name not in before
    } - repeated


def rule_homes(ctx: Context, exempt: bool = True) -> list[tuple[str, str, str]] | None:
    """The homes the rule protects (name, normalized, as written); None: no /etc/passwd.

    Every /etc/passwd entry's home counts, a repeated name included; only a home
    written exactly as ``/`` is exempt (``/.`` or ``//`` hold everything), and an
    empty or relative home counts as ``/`` (it keeps every path). An
    account removed earlier in this run is gone from /etc/passwd, so the plan's
    account items (``ctx.plan_homes``) keep their homes protected. Without
    ``exempt`` no service account's home may go (a package's purge, before the
    accounts phase).
    """
    if ctx.passwd_homes is None:
        return None
    skip = exempt_accounts(ctx) if exempt else set()
    found = [*ctx.passwd_homes, *ctx.plan_homes]
    return sorted(
        {
            (n, os.path.normpath(h) if h.startswith("/") else "/", h)
            for n, h in found
            # A home that counts as / (empty, relative, /. or //) keeps every path,
            # whoever's it is: checked before the exemption.
            if h != "/" and (n not in skip or counts_as_slash(h))
        }
    )


def counts_as_slash(home: str) -> bool:
    """Whether a home as written, other than ``/`` itself, counts as ``/``."""
    return home != "/" and (not home.startswith("/") or os.path.normpath(home) in ("/", "//"))


def deletion_refusal(ctx: Context, path: str, exempt: bool = True) -> str:
    """Why uninstall must not delete a path, or "": the one rule for every deletion.

    A path goes only when (a) written and resolved it is not the home of an
    account in /etc/passwd (or of one this run removed), holds none and lies
    inside none, but for the homes of infra's and the platforms' accounts this
    uninstall removes, and only the written home ``/`` exempt; and (b) no mount
    point lies at it or below it, from the host's mount table read now; a mount
    table that cannot be read keeps it, and so does an /etc/passwd that cannot be
    read; and (c) it neither is nor holds the data of a component or a storage
    pool that stays. Without ``exempt`` no home is exempt (rule_homes).
    """
    paths = list(dict.fromkeys([os.path.normpath(path), ctx.host.real(path)]))
    return (
        home_refusal(ctx, paths, exempt)
        or mount_refusal(ctx.host, paths)
        or kept_data_refusal(ctx, paths)
    )


def all_kept_places(ctx: Context) -> list[tuple[str, str]]:
    """What rule (c) keeps, by what it is: the plan's at apply time, when Docker may be gone."""
    if ctx.kept_data is not None:
        return [(str(what), str(place)) for what, place in ctx.kept_data]
    return kept_places(ctx) + unsure_places(ctx)


def kept_places(ctx: Context) -> list[tuple[str, str]]:
    """The data of the components and storage pools that stay, by what it is."""
    kept = [
        (f"{component}'s data", place)
        for component in sorted(ctx.names["component_data"])
        if not ctx.removes(component)
        for place in ctx.component_data(component)
    ]
    if not ctx.removes("incus"):
        what = "the data of a storage pool in Incus"
        kept += [(what, place) for place in ctx.pool_sources or []]
    return kept


def unsure_places(ctx: Context) -> list[tuple[str, str]]:
    """The lab roots, while an Incus that stays does not say where its storage pools are."""
    if ctx.pool_sources is not None or ctx.removes("incus") or not ctx.host.has("incus"):
        return []
    if not ctx.host.glob(f"{ctx.names['component_data']['incus'][0]}/*"):
        return []  # only the client, or a server that was never started: no pool is here
    what = "a directory where somebody's storage pool may be, which Incus did not say"
    roots = [ctx.pinka_root, *(str(root["path"]) for root in ctx.kept_lab_roots)]
    return [(what, root) for root in dict.fromkeys(roots)]


def kept_data_refusal(ctx: Context, paths: Sequence[str]) -> str:
    """Rule (c): why the data of what stays keeps the paths, or "" (deletion_refusal)."""
    for what, place in all_kept_places(ctx):
        verb = home_met(ctx.host, paths, place) if ctx.host.exists(place) else ""
        # What lies inside is not the component's: a directory pinka made for its pool, say.
        if verb in ("is", "holds"):
            return f"it {verb} {what} ({place}), which stays"
    return ""


def home_refusal(ctx: Context, paths: Sequence[str], exempt: bool) -> str:
    """Rule (a): why the paths meet a home and stay, or "" (deletion_refusal)."""
    homes = rule_homes(ctx, exempt)
    if homes is None:
        return f"the host's accounts ({ACCOUNTS_FILE}) cannot be read"
    for name, home, written in homes:
        if not written.startswith("/"):
            return (
                f"the home of {name} in {ACCOUNTS_FILE} is {'relative' if written else 'empty'}"
                f"{f' ({written})' if written else ''}, which counts as /: fix its entry in "
                f"{ACCOUNTS_FILE}"
            )
        verb = home_met(ctx.host, paths, home)
        if verb:
            return f"it {verb} the home of {name} ({home}): {HOMES_NEVER}"
    if ctx.removed_refused:
        return f"the record of removed accounts cannot be trusted: {ctx.removed_refused}"
    for name, home in recorded_homes(ctx, exempt):
        verb = home_met(ctx.host, paths, home)
        if verb:
            return (
                f"it {verb} the kept home of {name} ({home}), whose account an earlier "
                f"uninstall removed: {HOMES_NEVER}"
            )
    return ""


def mount_refusal(host: Host, paths: Sequence[str]) -> str:
    """Rule (b): why a mount point keeps the paths, or "" (deletion_refusal)."""
    points = mount_points(host)
    if points is None:
        return f"the host's mount table ({MOUNTINFO}) cannot be read"
    for point in points:
        if any(meets(p, point) in ("same", "holds") for p in paths):
            return f"a mount point lies at it or below it ({point}): uninstall never deletes across one"
    return ""


def home_met(host: Host, paths: Sequence[str], home: str) -> str:
    """How a path (written and resolved) meets a home (written and resolved): a verb, or ""."""
    for there in dict.fromkeys([home, host.real(home)]):
        how = next((meets(p, there) for p in paths if meets(p, there)), "")
        if how:
            return {"same": "is", "holds": "holds", "inside": "lies inside"}[how]
    return ""


def recorded_homes(ctx: Context, exempt: bool = True) -> list[tuple[str, str]]:
    """The homes in the record of removed accounts that are still there, normalized.

    The exception covers only an entry this run wrote (its run mark) that is
    the home of an exempt account of this run (the same name and home, from
    /etc/passwd or the plan): this run records its accounts before it removes
    them. Every other entry, an earlier run's with the same name and home
    included, belongs to an account an earlier uninstall removed.
    """
    skip = exempt_accounts(ctx) if exempt else set()
    this_run = {
        (n, os.path.normpath(h))
        for n, h in [*(ctx.passwd_homes or []), *ctx.plan_homes]
        if n in skip and h.startswith("/")
    }
    found = []
    for entry in ctx.removed:
        name, home = str(entry.get("name") or ""), str(entry.get("home") or "")
        if not (home.startswith("/") and home != "/" and ctx.host.exists(home)):
            continue
        mine = bool(ctx.run) and entry.get("run") == ctx.run
        if not (mine and (name, os.path.normpath(home)) in this_run):
            found.append((name, os.path.normpath(home)))
    return sorted(set(found))


HOMES_NEVER = "uninstall never deletes a home or anything in one"
ACCOUNTS_FILE = "/etc/passwd"
# The mount table, and the mount point's field in one of its lines.
MOUNTINFO = "/proc/self/mountinfo"
MOUNTINFO_POINT = 4


def mount_points(host: Host) -> list[str] | None:
    """The host's mount points (octal escapes decoded); None when a host's cannot be read.

    A fixture without the file has no mounts.
    """
    text = host.read(MOUNTINFO)
    if text is None:
        return None if host.root == "/" else []
    points = []
    for line in text.splitlines():
        fields = line.split(" ")
        if len(fields) > MOUNTINFO_POINT:
            points.append(
                re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[MOUNTINFO_POINT])
            )
    return points


def kept_home(ctx: Context, name: str, home: str) -> bool:
    """Whether an account's home is one the report names: there, and not one that may go."""
    path = ctx.host.path(home) if home.startswith("/") else None
    return (
        path is not None
        and (path.exists() or path.is_symlink())
        and name not in exempt_accounts(ctx)
    )


# The home's field in a parsed /etc/passwd entry (the name is the key).
PASSWD_HOME = 4


def passwd_home(entry: Sequence[str]) -> str:
    """An entry's home, normalized, or "" when it has none or a relative one."""
    home = entry[PASSWD_HOME] if len(entry) > PASSWD_HOME else ""
    return os.path.normpath(home) if home.startswith("/") else ""


def meets(path: str, other: str) -> str:
    """How a path meets another: ``same``, ``holds`` (other below it), ``inside``, or ""."""
    if path == other:
        return "same"
    if other.startswith(f"{path.rstrip('/')}/"):
        return "holds"
    if path.startswith(f"{other.rstrip('/')}/"):
        return "inside"
    return ""


def home_follow_up(host: Host, it: Mapping[str, Any]) -> str:
    """A home that stays: its path, its owner UID, the removed account's UID; no command."""
    home = str(it["home"])
    try:
        owner = str(host.path(home).lstat().st_uid)
    except OSError:
        owner = "unknown"
    look = "uninstall never deletes a home. Look inside it before you remove it by hand"
    if it["action"] == "remove":
        uid = str(it.get("uid") or "unknown")
        return (
            f"The home {home} of the removed account {it['name']} stays (owner UID {owner}; the "
            f"account's UID was {uid}): {look}. Until it is gone, an account given UID {uid} "
            "later owns it."
        )
    return f"The home {home} of {it['name']} stays with the locked account (owner UID {owner}): {look}."


def account_locked(ctx: Context, state: Mapping[str, str]) -> bool:
    """Whether an account carries uninstall's lock: no password, no login shell, expired."""
    expire = state["expire"]
    return (
        state["password"].startswith("!")
        and state["shell"] == ctx.names["nologin"]
        and expire.isdigit()
        and 0 < int(expire) <= today()
    )


# What the lock of a kept account does, and how it goes.
LOCK_REASON = (
    "kept with the lab's data, locked: its password locked, a login shell that lets nobody "
    "in, and expired, so nobody logs in as it and its UID stays taken; --purge-data removes "
    "it with the data"
)


def primary_group(ctx: Context, name: str, gid: str) -> str:
    """The name of an account's primary group: the group of its own name when it has the GID."""
    if (ctx.groups.get(name) or [])[1:2] == [gid]:
        return name
    return next((g for g, e in sorted(ctx.groups.items()) if e[1:2] == [gid]), "")


def account_item(ctx: Context, name: str, why: str) -> Item:
    """An account uninstall would remove: removed with --purge-data, else locked and kept.

    Its home is never removed as such, also with --purge-data (the follow-ups
    name it); only the home of an infra or platform account that this
    uninstall removes may go with a path that holds it (deletion_refusal).
    """
    state = account_state(ctx, name)
    home = state["home"]
    if ctx.purge:
        if kept_home(ctx, name, home):
            why = f"{why}; {HOME_STAYS}"
        return item(
            "accounts",
            "account",
            name,
            "remove",
            why,
            home=home,
            uid=state["uid"],
            gid=state["gid"],
            group=primary_group(ctx, name, state["gid"]),
            exempt_home=name in exempt_accounts(ctx),
        )
    details = {"uid": state["uid"], "gid": state["gid"], "home": home}
    if account_locked(ctx, state):
        return item(
            "accounts", "account", name, "keep", f"{why}; {LOCK_REASON} (locked already)", **details
        )
    return item(
        "accounts",
        "account",
        name,
        "lock",
        f"{why}; {LOCK_REASON}",
        before={
            "shell": state["shell"],
            "expire": state["expire"],
            "password_locked": not state["password"].startswith("!"),
        },
        **details,
    )


# What a lab root may not be: the host's root and the directories that hold
# other things than pinka's (a link that resolves to one of them).
SYSTEM_DIRS = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/media",
        "/mnt",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/srv",
        "/sys",
        "/tmp",  # noqa: S108 - a directory a lab root may not be
        "/usr",
        "/usr/local",
        "/var",
        "/var/lib",
        "/var/log",
        "/var/tmp",  # noqa: S108 - a directory a lab root may not be
    }
)
LAB_ROOT_LOCK = (
    "the lab's data: its top locked to root (root:root 0700 without ACL entries) as an extra "
    "defense; the files inside keep their owners, groups, modes and ACLs"
)
# The reason of a lab root that is not locked: the report's follow-ups name it.
NOT_LOCKED = "the lab's data: not locked to root, "
# The reason of a lab root the run locked: a change.
LAB_ROOT_LOCKED = "locked (was "


def writable_parent(host: Host, real: str) -> str:
    """A directory above a path that a non-root account could change, or ""."""
    parent = Path(real).parent
    while True:
        try:
            info = host.path(str(parent)).lstat()
        except OSError:
            return str(parent)
        if info.st_mode & 0o022 or (host.root == "/" and info.st_uid != 0):
            return str(parent)
        if parent == parent.parent:
            return ""
        parent = parent.parent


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


def lab_root_sources(
    record: Mapping[str, Any] | None, kept: Mapping[str, Any]
) -> tuple[object, list[dict[str, Any]]]:
    """The lab root's identity and the lab roots earlier installs kept elsewhere.

    The identity is the record's ``lab_root``, else the kept note's ``lab_root_identity``; the
    kept lab roots are the record's, then the kept note's.
    """
    identity = (record or {}).get("lab_root", kept.get("lab_root_identity"))
    found: list[dict[str, Any]] = []
    for root in [
        *((record or {}).get("kept_lab_roots") or []),
        *(kept.get("kept_lab_roots") or []),
    ]:
        if (
            isinstance(root, dict)
            and isinstance(root.get("path"), str)
            and root["path"].startswith("/")
            and root["path"] not in {r["path"] for r in found}
        ):
            found.append(dict(root))
    return identity, found


def lab_root_look(host: Host) -> Callable[[str], dict[str, object] | None]:
    """A host path's link target, whether it is root's (this process's user's), its mode."""

    def look(path: str) -> dict[str, object] | None:
        try:
            info = os.lstat(host.path(path))
            link = str(host.path(path).readlink()) if stat.S_ISLNK(info.st_mode) else None
        except OSError:
            return None
        return {
            "link": link,
            "root": info.st_uid == os.geteuid(),
            "mode": stat.S_IMODE(info.st_mode),
        }

    return look


def lab_root_marker(host: Host, root: str) -> tuple[str | None, str]:
    """The lab root's marker id, or None and why there is none (root's 0600 file only)."""
    marker = host.path(str(Path(root) / LAB_ROOT_MARKER))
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


def kept_root_problems(ctx: Context, root: Mapping[str, Any]) -> list[str]:
    """What makes a kept lab root another than the one its install recorded (none recorded: none)."""
    identity = root.get("identity")
    path = lab_root_path(str(root["path"]))
    links = lab_root_link_problems(path, lab_root_look(ctx.host))  # always: a deletion follows them
    if identity is None or (isinstance(identity, dict) and identity.get("purging") is True):
        return links  # nothing recorded, or an earlier --purge-data was deleting it
    text = ctx.host.read_db(LAB_ROOT_MOUNTINFO)
    mounts: list[dict[str, str]] | None = (
        (None if ctx.host.root == "/" else []) if text is None else lab_root_mounts(text)
    )
    real = ctx.host.real(path)
    return lab_root_problems(identity, path, real, mounts, lab_root_marker(ctx.host, real)) + links


def lab_root_identity_problems(ctx: Context) -> list[str]:
    """What makes the lab root another than the one recorded (nothing recorded: nothing)."""
    identity = ctx.lab_root_identity
    if identity is None:
        return []
    path = lab_root_path(ctx.pinka_root)
    if ctx.purge and isinstance(identity, dict) and identity.get("purging") is True:
        # An earlier --purge-data was deleting it: this one finishes it, but never through a
        # link another account could have changed meanwhile.
        return lab_root_link_problems(path, lab_root_look(ctx.host))
    text = ctx.host.read_db(LAB_ROOT_MOUNTINFO)  # a byte that is not UTF-8 kept as is
    mounts: list[dict[str, str]] | None = (
        (None if ctx.host.root == "/" else []) if text is None else lab_root_mounts(text)
    )
    real = ctx.host.real(path)
    return lab_root_problems(
        ctx.lab_root_identity, path, real, mounts, lab_root_marker(ctx.host, real)
    ) + lab_root_link_problems(path, lab_root_look(ctx.host))


def lab_root_refusal(host: Host, real: str) -> str:
    """Why the lab root cannot be locked, or ""."""
    target = host.path(real)
    if real in SYSTEM_DIRS:
        return f"{real} is a system directory"
    if target.is_symlink() or not target.is_dir():
        return f"{real} is no directory"
    above = writable_parent(host, real)
    return f"{above}, above it, is open to other accounts than root" if above else ""


def plan_lab_root(ctx: Context) -> list[Item]:
    """The lab root locked to root as an extra defense (not with --purge-data), or why not.

    A file is unreachable without search permission on every directory above
    it, so the lock of the top reaches everything below it; nothing inside
    changes. Nothing waits for it: the accounts that own the data stay.
    """
    host, name = ctx.host, ctx.pinka_root
    if ctx.purge or not host.exists(name):
        return []
    real = host.real(name)
    why = lab_root_refusal(host, real)
    if why:
        return [item("accounts", "lab_root", name, "keep", f"{NOT_LOCKED}{why}", counted=False)]
    # Counted (as a lock) when the lock would change it.
    return [
        item(
            "accounts",
            "lab_root",
            name,
            "keep",
            LAB_ROOT_LOCK,
            real=real,
            counted=not dir_locked(host, real),
        )
    ]


def dir_locked(host: Host, real: str) -> bool:
    """Whether a directory is locked already: 0700 without ACL entries, root:root on a host."""
    path = host.path(real)
    try:
        info = path.lstat()
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            acls = acl_names(fd)
        finally:
            os.close(fd)
    except OSError:
        return False
    owner = host.root != "/" or (info.st_uid, info.st_gid) == (0, 0)
    return info.st_mode & 0o7777 == LOCKED_MODE and owner and not acls


def plan_kept_accounts(ctx: Context, kept: Sequence[Item]) -> list[Item]:
    """The kept-accounts file: what uninstall keeps with the data and what the lock changes.

    Written before any lock, so that the next install can undo exactly what
    the lock changed for the accounts it manages. An account locked already
    keeps an earlier note of it (the file's, else the record's): what it was
    before the first lock.
    """
    accounts = [i for i in kept if i["kind"] == "account"]
    groups = [i for i in kept if i["kind"] == "group"]
    identity = ctx.lab_root_identity if isinstance(ctx.lab_root_identity, dict) else None
    if ctx.purge or not (accounts or groups or identity or ctx.kept_lab_roots):
        return []
    # An earlier note of an account still there with the noted UID, and still
    # locked: what it was before the first lock. An account not locked now is
    # noted as it is now. The last entry wins: the file's over the record's.
    noted = {e["name"]: e for e in kept_entries(ctx, "accounts")}
    entries = []
    for it in accounts:
        if it["action"] == "keep" and it["name"] in noted:
            entries.append(noted[it["name"]])
            continue
        state = account_state(ctx, it["name"])
        before = it.get("before") or {
            "shell": state["shell"],
            "expire": state["expire"],
            "password_locked": False,
        }
        entries.append({"name": it["name"], "uid": it["uid"], "gid": it["gid"], **before})
    components = {g for names in ctx.names["component_groups"].values() for g in names}
    incus_data, incus_objects = kept_incus(ctx)
    return [
        item(
            "accounts",
            "kept_accounts",
            ctx.names["kept_accounts"],
            "keep",
            "the accounts and groups kept with the lab's data, their IDs and what the lock "
            "changed (root only), noted before the first lock: the next install on this host "
            "takes them over and undoes the lock of the accounts it manages; --purge-data "
            "removes them",
            entries={
                "lab_root": ctx.pinka_root,
                # The kept lab root's identity, which the next uninstall without a record
                # checks, and the lab roots earlier installs kept elsewhere, carried on.
                **({"lab_root_identity": identity} if identity else {}),
                **({"kept_lab_roots": ctx.kept_lab_roots} if ctx.kept_lab_roots else {}),
                # What the next install needs to know of Incus.
                "incus_data": incus_data,
                **({"incus_objects": incus_objects} if incus_objects else {}),
                "lock": {"shell": ctx.names["nologin"], "expire": ctx.names["lock_expire"]},
                "accounts": entries,
                "groups": [
                    {"name": g["name"], "gid": g["gid"], "component": g["name"] in components}
                    for g in groups
                ],
            },
        )
    ]


def kept_incus(ctx: Context) -> tuple[bool, list[str]]:
    """What stays of Incus and is pinka's, for the next install.

    Returns:
        Whether ``/var/lib/incus`` is the data of an Incus that pinka installed and that is
        not there after this uninstall, and the pool and projects of pinka's that stay in
        Incus (``kind:name``): a pool that something uses, or, where Incus does not answer,
        all that the record or an earlier note names.
    """
    record = ctx.record or {}
    data = ctx.host.exists(ctx.names["component_data"]["incus"][0])
    # A note from before incus_data existed does not say, and counts as if it did.
    known = record.get("kept_incus_data") is True or (
        bool(ctx.kept) and ctx.kept.get("incus_data", True) is True
    )
    gone = data and (ctx.removes("incus") or (known and not ctx.host.has("incus")))
    if ctx.incus_listed:
        # Pinka's own pool has an object here, one that merely has its name has none.
        pools = [i for i in ctx.planned if i["kind"] == "pool" and i["action"] == "keep"]
        return gone, [f"pool:{i['object']}" for i in pools if "object" in i]
    added = record.get("added")
    noted = [
        *((added.get("incus_objects") if isinstance(added, dict) else None) or []),
        *(ctx.kept.get("incus_objects") or []),
    ]
    return gone, [i for i in ctx.names["incus"]["descriptions"] if data and i in noted]


def primary_users(ctx: Context, gid: str) -> list[str]:
    """The accounts that stay and have a group as their primary one: the group cannot go."""
    before = set(ctx.pre.get("users") or [])
    going = {n for n in accounts_to_go(ctx) if n not in before}
    return sorted(
        name for name, entry in ctx.passwd.items() if entry[2] == gid and name not in going
    )


def group_item(ctx: Context, name: str, why: str) -> Item:
    """A group uninstall would remove: with --purge-data it goes, else it stays with the data.

    A group of Docker's or Incus's packages goes only with that component's
    data: while the data stays, so does the group that may own it.
    """
    component = next(
        (c for c, names in sorted(ctx.names["component_groups"].items()) if name in names), ""
    )
    if ctx.purge and not (component and not ctx.removes(component)):
        users = primary_users(ctx, ctx.groups[name][1])
        if users:
            stays = f"{why}; stays: it is the primary group of {', '.join(users)}, which stays"
            return item("accounts", "group", name, "keep", stays)
        return item("accounts", "group", name, "remove", why)
    if ctx.purge:
        named = ctx.usable or component in ctx.remove_components
        how = "" if named else f"; --remove-component {component} removes both"
        reason = f"{why}; kept while {component}'s data stays{how}"
    else:
        reason = (
            f"{why}; kept with the lab's data, so its GID stays taken; --purge-data removes it "
            "with the data"
        )
    return item("accounts", "group", name, "keep", reason, gid=ctx.groups[name][1])


def plan_accounts(ctx: Context) -> list[Item]:
    """The lab root's lock, the kept-accounts file, memberships and keys, accounts, groups.

    Without --purge-data no UID or GID that owns kept data is freed: every
    account uninstall would remove is locked and kept, and every group kept.
    """
    passwd = ctx.passwd
    users_before = set(ctx.pre.get("users") or [])
    researchers = set(lab_researchers(ctx))
    accounts: list[Item] = []
    for name, why in sorted(accounts_to_go(ctx).items()):
        if name not in passwd:
            continue
        if name in users_before:
            accounts.append(item("accounts", "account", name, "keep", "it existed before pinka"))
            continue
        accounts.append(account_item(ctx, name, why))
        researchers.discard(name)
    if not ctx.usable:
        accounts += [
            item("accounts", "account", name, "keep", "origin unknown (no install record)")
            for name in sorted(researchers)
            if name in passwd
        ]
    # An account a package created whose package the record does not name as
    # pinka's (or whose component stays) is named, not removed.
    going = package_accounts_to_go(ctx)
    for name, entry in sorted(ctx.names["package_accounts"].items()):
        if name in passwd and name not in going and name not in users_before:
            accounts.append(
                item(
                    "accounts",
                    "account",
                    name,
                    "keep",
                    f"its package {entry['package']} created it, and the install record does not"
                    " name the package as pinka's or the component stays; remove it yourself if"
                    " nothing needs it",
                )
            )
    groups = [group_item(ctx, name, why) for name, why in sorted(groups_to_go(ctx).items())]
    kept = [i for i in accounts if "uid" in i] + [i for i in groups if "gid" in i]
    return [
        *plan_lab_root(ctx),
        *plan_kept_accounts(ctx, kept),
        *plan_memberships(ctx),
        *accounts,
        *groups,
    ]


def lab_researchers(ctx: Context) -> list[str]:
    """The researchers the lab description names."""
    accounts = ctx.lab.get("accounts") or {}
    return [
        str(r.get("name", r)) if isinstance(r, Mapping) else str(r)
        for r in accounts.get("researchers") or []
    ]


def unit_state(ctx: Context, unit: str) -> str:
    """``systemctl is-enabled`` of a unit (``enabled``, ``masked``, ...), or empty."""
    _, out, _ = ctx.host.run(["systemctl", "is-enabled", unit])
    return out.strip().splitlines()[0] if out.strip() else ""


def file_mode_of(ctx: Context, path: str) -> dict[str, str]:
    """A shared file's mode and owner before pinka (the record), or the defaults."""
    recorded = (ctx.pre.get("file_modes") or {}).get(path) or {}
    default = ctx.names["dropin_modes"].get(path) or {
        "mode": "0644",
        "owner": "root",
        "group": "root",
    }
    return {**default, **recorded}


def plan_dropin(ctx: Context, dropin: Mapping[str, Any]) -> list[Item]:  # noqa: PLR0911 - one case each
    """Restore or remove one file pinka writes."""
    host, path = ctx.host, str(dropin["path"])
    reload = str(dropin.get("reload") or "")
    if dropin.get("component") and not ctx.removes(str(dropin["component"])):
        return []
    before = (ctx.pre.get("files") or {}).get(path)
    current = host.read(path) if host.exists(path) else None
    if ctx.usable and path in (ctx.pre.get("files") or {}):
        if before is not None and before.startswith("<") and before.endswith(">"):
            return [
                item(
                    "dropins",
                    "file",
                    path,
                    "keep",
                    f"its content before pinka was not kept: {before}",
                )
            ]
        if current == before:
            return []
        return [
            item(
                "dropins",
                "file",
                path,
                "restore",
                "as it was before pinka",
                content=before,
                reload=reload,
                **file_mode_of(ctx, path),
            )
        ]
    if current is None and not host.exists(path):
        return []
    if ctx.usable or "pinka" in Path(path).name:
        return [item("dropins", "file", path, "remove", "pinka wrote it", reload=reload)]
    return [item("dropins", "file", path, "keep", "origin unknown (no install record)")]


# The setting pinka turns on that the networks of Docker and of Incus need too.
FORWARDING = "net.ipv4.ip_forward"


def needs_forwarding(ctx: Context) -> str:
    """The component that stays and whose networks end without IP forwarding, or ""."""
    return next(
        (
            title
            for component, title in (("docker", "Docker"), ("incus", "Incus"))
            if ctx.host.has(component) and not ctx.removes(component)
        ),
        "",
    )


def plan_dropins(ctx: Context) -> list[Item]:  # noqa: PLR0912 - one kind of file or setting each
    """Drop-in files and edits, and the settings pinka changed, set back."""
    host, names, items = ctx.host, ctx.names, []
    for dropin in names["dropins"]:
        items += plan_dropin(ctx, dropin)
    for path, edit in sorted(names["edited"].items()):
        text = host.read(path)
        line = str(edit["line"])
        if text is None or line not in text.splitlines():
            continue
        before = (ctx.pre.get("files") or {}).get(path)
        if ctx.usable and before is not None and line not in before.splitlines():
            items.append(
                item(
                    "dropins",
                    "edited_line",
                    path,
                    "restore",
                    f"the line pinka added goes: {line}",
                    line=line,
                    reload=str(edit.get("reload") or ""),
                    **file_mode_of(ctx, path),
                )
            )
        elif not ctx.usable:
            items.append(
                item(
                    "dropins",
                    "edited_line",
                    path,
                    "keep",
                    f"origin unknown (no install record): {line}",
                )
            )
    for pattern in names["dropin_globs"]:
        for path in host.glob(pattern):
            if not Path(path).parent.name.startswith(names["unit_prefix"]):
                items.append(
                    item(
                        "dropins", "file", path, "remove", "pinka wrote it", reload="daemon-reload"
                    )
                )
    for key, before in sorted(ctx.changed.items()):
        if key == "timezone":
            items.append(
                item(
                    "dropins",
                    "timezone",
                    "the time zone",
                    "restore",
                    f"back to {before}",
                    value=before,
                )
            )
        elif key.startswith(NOCOW) and str(before) == "off":
            path = key[len(NOCOW) :]
            if host.exists(path):
                items.append(
                    item(
                        "dropins",
                        "nocow",
                        path,
                        "restore",
                        "No_COW off again, as before pinka (files already in it keep theirs)",
                    )
                )
        elif key.startswith("sysctl:"):
            setting = key[len("sysctl:") :]
            needed = needs_forwarding(ctx) if setting == FORWARDING and str(before) == "0" else ""
            if needed:
                why = f"{needed} and what runs in it need it; {before} before pinka"
                items.append(item("dropins", "sysctl", setting, "keep", why))
                continue
            items.append(
                item(
                    "dropins",
                    "sysctl",
                    setting,
                    "restore",
                    f"back to {before} now",
                    key=setting,
                    value=before,
                )
            )
    if host.has("semanage"):
        rc, out, _ = host.run(["semanage", "fcontext", "--list", "--locallist"])
        for line in out.splitlines() if rc == 0 else []:
            spec = line.split()[0] if line.split() else ""
            if spec.startswith(f"{ctx.pinka_root}/"):
                items.append(
                    item(
                        "dropins",
                        "selinux_fcontext",
                        spec,
                        "remove",
                        "pinka's SELinux file context",
                        spec=spec,
                    )
                )
    if ctx.usable:
        enabled_before = set(ctx.pre.get("units_enabled") or [])
        # A component that the plan keeps keeps its units running.
        staying = {u for c in ctx.keep_for_data for u in names["component_units"].get(c, [])}
        for unit in names["distribution_units"]:
            if unit in staying:
                continue
            if unit not in enabled_before and unit_state(ctx, unit) == "enabled":
                if unit in names["never_stop"]:
                    items.append(
                        item(
                            "dropins",
                            "unit_state",
                            unit,
                            "keep",
                            "pinka enabled it; uninstall never stops SSH: systemctl disable it yourself",
                        )
                    )
                else:
                    items.append(
                        item(
                            "dropins",
                            "unit_state",
                            unit,
                            "restore",
                            "disabled and stopped, as before pinka",
                        )
                    )
    masked_before = set(ctx.pre.get("units_masked") or [])
    marker = host.read(names["sleep_marker"]) or ""
    for target in names["sleep_targets"]:
        mine = target not in masked_before if ctx.usable else target in marker.split()
        if mine and unit_state(ctx, target) == "masked":
            items.append(item("dropins", "unmask", target, "restore", "unmasked, as before pinka"))
    if any(i.get("reload") == "initramfs" for i in items) or ctx.removes("nvidia"):
        items.append(
            item(
                "dropins",
                "initramfs",
                "the initramfs",
                "restore",
                "rebuilt without pinka's nouveau blacklist; reboot to load it",
            )
        )
    return items


def platform_links(ctx: Context) -> list[str]:
    """The platforms' CLI links in /usr/local/bin."""
    found = set()
    cli = (ctx.rendered or {}).get("cli") or {}
    if cli.get("link"):
        found.add(str(cli["link"]))
    for platform in ctx.platforms():
        for command in (platform.get("names") or {}).get("commands", []):
            found.add(f"{ctx.names['bin_dir']}/{command}")
    return sorted(found)


def plan_records(ctx: Context) -> list[Item]:
    """Uninstall's own records, last of all: they go only when everything before them went.

    Pinka's state (the install record stays for its own item), the
    configuration with the machine name and the lab's description, then the
    install record. The kept-accounts file stays without --purge-data.
    """
    host, names, items = ctx.host, ctx.names, []
    state_dir, kept_file = names["state_dir"], names["kept_accounts"]
    keep = [names["record"]] + ([] if ctx.purge else [kept_file])
    # An entry the deletion rule keeps stays too.
    if host.is_dir(state_dir):
        keep += [
            f"{state_dir}/{e.name}"
            for e in sorted(host.path(state_dir).iterdir(), key=lambda e: e.name)
            if deletion_refusal(ctx, f"{state_dir}/{e.name}")
        ]
    if host.exists(state_dir) and (
        not host.is_dir(state_dir)
        or any(f"{state_dir}/{e.name}" not in keep for e in host.path(state_dir).iterdir())
    ):
        items.append(
            item(
                "paths",
                "state_dir",
                state_dir,
                "remove",
                "pinka's state; the install record goes last",
                keep=keep,
            )
        )
    if host.exists(names["config_dir"]):
        items.append(
            item(
                "paths",
                "config",
                names["config_dir"],
                "remove",
                "pinka's configuration and records: the machine name, the lab's description, the "
                "platform's records",
            )
        )
    if host.exists(names["record"]):
        items.append(
            item("paths", "record", names["record"], "remove", "the install record, last of all")
        )
    if (
        not ctx.purge
        and host.exists(kept_file)
        and not any(i["kind"] == "kept_accounts" for i in ctx.planned)
    ):
        items.append(
            item(
                "paths",
                "kept",
                kept_file,
                "keep",
                "the accounts and groups kept with the lab's data (root only): the next install "
                "takes them over; --purge-data removes them with the data",
            )
        )
    return items


def plan_paths(ctx: Context) -> list[Item]:  # noqa: PLR0912 - one kind of path each
    """Pinka's paths, its records last; the data, the logs and the remote side kept."""
    host, names, items = ctx.host, ctx.names, []
    for link in sorted(set(names["links"]) | set(platform_links(ctx))):
        target = host.link_target(link)
        if target and target.startswith(tuple(names["link_targets"])):
            items.append(item("paths", "path", link, "remove", f"pinka's link to {target}"))
    for path in names["paths"]:
        if path != names["config_dir"] and host.exists(path):
            items.append(item("paths", "path", path, "remove", "pinka's path"))
    for path in sorted(str(p) for p in ctx.added.get("paths") or []):
        if host.exists(path):
            items.append(
                item(
                    "paths",
                    "created_dir",
                    path,
                    "remove",
                    "a directory pinka created (the install record); removed only when empty",
                )
            )
    data = [
        (ctx.pinka_root, "the lab's data: the database files, models, datasets, images, backups")
    ]
    for root in ctx.kept_lab_roots:
        path = lab_root_path(root["path"])
        if path == lab_root_path(ctx.pinka_root) or not host.exists(path):
            continue
        what = "the data an earlier install kept in its lab root (kept_lab_roots)"
        changed = kept_root_problems(ctx, root)
        if changed:
            # Not the lab root that install kept any more: never deleted, whatever it holds now.
            items.append(
                item("paths", "data", path, "keep", f"{what}; not deleted: {'; '.join(changed)}")
            )
        else:
            data.append((path, what))
    for component in sorted(names["component_data"]):
        if ctx.removes(component):
            data += [(p, f"{component}'s data") for p in ctx.component_data(component)]
    for path, what in data:
        if host.exists(path):
            if ctx.purge:
                items.append(item("paths", "data", path, "remove", f"{what} (--purge-data)"))
            else:
                purges = "--purge-data removes it"
                if path in names["component_data"]["incus"]:
                    purges = "once Incus is gone, nobody can tell what it holds, so a later "
                    purges += "--purge-data keeps it too"
                    if ctx.incus_listed:
                        purges = f"--purge-data would remove it with Incus now; {purges}"
                items.append(item("paths", "data", path, "keep", f"{what}; {purges}"))
    items += [
        item("paths", "log", path, "keep", "the logs of the install and of this uninstall")
        for path in names["logs"]
        if host.exists(path)
    ]
    if host.exists(names["keep_dir"]) or any(i["kind"] == "keep_copy" for i in ctx.planned):
        items.append(
            item(
                "paths",
                "kept",
                names["keep_dir"],
                "keep",
                "what uninstall kept outside pinka's paths (root only); --purge-data keeps it "
                "too: the backups need its key",
            )
        )
    if (ctx.lab.get("backup") or {}).get("configured"):
        items.append(
            item(
                "paths",
                "remote",
                "the restic repository",
                "keep",
                "uninstall never deletes the backups, wherever the repository is",
            )
        )
    if host.exists(names["deploy_key"]):
        items.append(
            item(
                "paths",
                "remote",
                "the platform's deploy key",
                "keep",
                "its public half stays registered on the Git host: remove it there",
            )
        )
    items += plan_records(ctx)
    # Bootstrap installed it for this run when it was missing: then it is no
    # reason to uninstall, though bootstrap removes it all the same.
    items.append(
        item(
            "paths", "tooling", names["opt_dir"], "remove", PENDING_REASON, counted=ctx.opt_existed
        )
    )
    return items


PLANNERS = {
    "platform": plan_platform,
    "keep": plan_keep,
    "units": plan_units,
    "compose": plan_compose,
    "incus": plan_incus,
    "firewall": plan_firewall,
    "tailscale": plan_tailscale,
    "packages": plan_packages,
    "accounts": plan_accounts,
    "dropins": plan_dropins,
    "paths": plan_paths,
}


def warnings_for(ctx: Context, items: Sequence[Item]) -> list[str]:
    """What the operator should know before confirming."""
    found = []
    session = ctx.session
    via_tailnet = session.get("via") == "ssh" and session.get("tailnet")
    if via_tailnet and any(i["kind"] == "logout" for i in items):
        found.append(
            "This SSH session comes over the tailnet, and uninstall logs the node out: the session "
            "ends then. Uninstall goes on; read its report afterwards in /var/log/pinka-uninstall."
        )
    if any(i["kind"] == "firewalld_service" for i in items) and session.get("via") == "ssh":
        found.append(
            "SSH closes again in the zones where pinka opened it; make sure this session does not "
            "depend on one of them."
        )
    if any(i["kind"] in ("initramfs", "mok") for i in items):
        found.append("A reboot is needed afterwards; uninstall never reboots.")
    if any(i["kind"] == "file" and i["name"] == "/etc/wsl.conf" for i in items):
        found.append(
            "WSL: restart the distribution afterwards (wsl --terminate <distro> on Windows)."
        )
    for name, unread in (("Docker Engine", ctx.docker_unread), ("Incus", ctx.incus_unread)):
        if unread:
            root = name == "Incus" and bool(unsure_places(ctx))
            found.append(
                f"{unread}: nothing of it is removed, and its data stays"
                f"{', and so does the lab root, where a storage pool may be' if root else ''}. "
                f"The plan's entry for {name} says what you can do about it."
            )
    if ctx.kept_refused:
        found.append(
            f"Uninstall ignores the note of the kept accounts: {ctx.kept_refused}. Check it: "
            "uninstall does not take from it which accounts and groups are pinka's."
        )
    return found


def changes_something(it: Mapping[str, Any]) -> bool:
    """Whether an item changes something: what bootstrap counts before it asks."""
    if it["kind"] == "lab_root":
        return bool(it.get("counted"))
    return it["action"] != "keep" and bool(it.get("counted", True))


def build_plan(ctx: Context) -> dict[str, Any]:
    """The whole plan, in removal order."""
    items: list[Item] = ctx.planned
    for phase in PHASES:
        try:
            items += PLANNERS[phase](ctx)
        except PackagesUnreadError as unread:
            ctx.packages_unread = str(unread)
    for it in items:
        rule_item(ctx, it)
    refusal = ""
    if ctx.usable and ctx.remove_components:
        refusal = (
            "--remove-component applies only on a host without a usable install record; "
            "this host's record says what pinka installed"
        )
    if ctx.packages_unread:
        refusal = (
            "the package manager does not list the installed packages "
            f"({ctx.packages_unread}), so uninstall cannot tell which of pinka's are there. "
            "Nothing is changed. Repair it, then run the uninstall again"
        )
    problems = lab_root_identity_problems(ctx)
    if problems:
        refusal = "; ".join(
            filter(
                None,
                [
                    refusal,
                    f"the lab root {lab_root_path(ctx.pinka_root)} is not the one pinka "
                    f"recorded: {'; '.join(problems)}. Nothing is changed: no lock, account, "
                    "group, home or file. Make it the recorded lab root again (mount its file "
                    "system there, put back the link as it was, or unmount a bind mount left on "
                    f"it); {LAB_ROOT_OWNERSHIP_ADVICE}. Then run the uninstall again; if an "
                    "uninstall with --purge-data did not "
                    "finish, run it again with --purge-data. See docs/how-to/uninstall.md (the "
                    "lab root)",
                ],
            )
        )
    backup = bool((ctx.lab.get("backup") or {}).get("configured")) and ctx.host.exists(
        ctx.names["pinka_cli"]
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "created_at": utc_now(),
        # This run's mark in the record of removed accounts (record_removed).
        "run": secrets.token_hex(8),
        "machine": ctx.machine,
        "record": ctx.record_state,
        "purge_data": ctx.purge,
        "remove_components": ctx.remove_components,
        "refusal": refusal,
        "warnings": warnings_for(ctx, items),
        "backup": backup,
        "to_remove": sum(1 for i in items if changes_something(i)),
        "keep_for_data": ctx.keep_for_data,
        "kept_data": all_kept_places(ctx),
        "opt_existed": ctx.opt_existed,
        "kept_dir": ctx.names["keep_dir"],
        "backup_access": backup_access(ctx, items),
        "follow_ups": follow_ups(ctx, items),
        "items": items,
    }


# The kinds of item whose removal deletes the path that names it.
DELETES_ITS_NAME = frozenset(
    {"data", "path", "config", "record", "created_dir", "tooling", "file", "repo_file"}
)


def rule_item(ctx: Context, it: Item) -> None:
    """Keep an item whose path the deletion rule keeps, with the reason (checked again at apply)."""
    if it["action"] != "remove" or it["kind"] not in DELETES_ITS_NAME:
        return
    if it["kind"] == "tooling" and not ctx.opt_existed:
        return  # this run created it: bootstrap's own working directory
    why = deletion_refusal(ctx, str(it["name"]))
    if not why:
        return
    it["action"] = "keep"
    it["reason"] = f"{it['reason']}; {RULE_KEEPS}{why}"
    if it["kind"] == "data" and ctx.purge:
        it["reason"] += "; the accounts that own it go all the same, so its files' UIDs become free"


# Why a package the family's purge_deletes does not list is removed without purging.
NOT_LISTED = "what its purge deletes is not listed, so it is not checked against the deletion rule"


def purge_kept(ctx: Context, name: str) -> str:
    """Why a package is removed without purging (its purge would delete a path that stays), or ""."""
    listed = ctx.family.get("purge_deletes") or {}
    if name not in listed:
        purges = list(ctx.family["remove"]) != list(ctx.family["remove_keeping_config"])
        return NOT_LISTED if purges else ""
    deletes = listed.get(name) or []
    if deletes and not ctx.purge:
        return f"its purge deletes {', '.join(deletes)}, which stays (--purge-data purges it)"
    for path in deletes:
        # The packages phase runs before the accounts phase: no account is removed yet.
        why = deletion_refusal(ctx, path, exempt=False)
        if why:
            return f"its purge deletes {path}, which {RULE_KEEPS}{why}"
    return conffiles_kept(ctx, name)


# The flags dpkg-query may print after a configuration file's hash.
CONFFILE_FLAGS = frozenset({"obsolete", "remove-on-upgrade"})


def conffiles_kept(ctx: Context, name: str) -> str:
    """Why a listed package is not purged: a configuration file its purge deletes stays; or ""."""
    query = list(ctx.family.get("conffiles") or [])
    if not query:
        return ""
    rc, out, err = ctx.host.run([*query, name])
    if rc != 0:
        detail = (err.strip() or out.strip() or f"exit status {rc}").splitlines()[-1]
        return f"its configuration files cannot be read ({detail}), so its purge is not checked"
    for line in out.splitlines():
        words = line.strip().split(" ")
        while words and words[-1] in CONFFILE_FLAGS:
            words.pop()
        path = " ".join(words[:-1])
        if not path.startswith("/"):
            continue
        why = deletion_refusal(ctx, path, exempt=False)
        if why:
            return f"its purge deletes its configuration file {path}, which {RULE_KEEPS}{why}"
    return ""


def backup_access(ctx: Context, items: Sequence[Item]) -> str:
    """Where the kept key and settings of the backups are, or empty when there are none."""
    copies = {i["name"]: i["dest"] for i in items if i["kind"] == "keep_copy"}
    secrets = ctx.names["kept_copies"][0]["source"]
    return str(copies.get(secrets, ""))


def deployed_repo(ctx: Context) -> str:
    """The repository the active platform was deployed from (its DEPLOYED_FROM.json), or empty."""
    target = ((ctx.active or {}).get("release") or {}).get("target")
    record = read_json(ctx.host, f"{target}/DEPLOYED_FROM.json") if target else None
    return str(((record or {}).get("source") or {}).get("repo") or "")


def kept_secrets(ctx: Context, items: Sequence[Item]) -> list[str]:
    """What in the keep directory grants access to the backups: planned copies or kept files."""
    planned = {i["name"] for i in items if i["kind"] == "keep_copy"}
    keep = ctx.names["keep_dir"]
    return [
        str(c["secret"])
        for c in ctx.names["kept_copies"]
        if c.get("secret") and (c["source"] in planned or ctx.host.exists(f"{keep}/{c['dest']}"))
    ]


def secrets_follow_up(keep: str, secrets: Sequence[str]) -> str:
    """The first follow-up: take the kept secrets off the host, then delete them securely.

    The record of removed accounts stays (keep_deletion).
    """
    parent, name = str(Path(keep).parent), Path(keep).name
    return (
        f"{keep} holds {' and '.join(secrets)}: they grant access to the backups. Copy it off "
        f"this host, then delete it securely, as root: tar -C {parent} -cf - {name} | ssh "
        "<you>@<safe-host> 'umask 077; cat > pinka-kept.tar' (or copy it to removable media), "
        f"then {keep_deletion(keep)}. {KEEP_RECORD.format(record=NAMES['removed_accounts'])} "
        "On an SSD or a "
        "copy-on-write file system (btrfs) shred cannot reach every old copy: then also change "
        "the repository's password (restic key passwd, from the copy) and replace the SFTP key "
        "on the backup server."
    )


def keep_deletion(keep: str) -> str:
    """The commands that delete the keep directory securely, all but the record of removed accounts."""
    record = NAMES["removed_accounts"]
    return (
        f"find {keep} -type f ! -path {record} -exec shred -u {{}} + && "
        f"find {keep} -mindepth 1 ! -type d ! -type f -delete && "
        f"find {keep} -mindepth 1 -depth -type d -empty -delete"
    )


# Why the record of removed accounts stays when the keep directory is deleted.
KEEP_RECORD = (
    "Leave {record} on the host: it holds no secret, and a later install reads it to give new "
    "researchers UIDs, and their primary groups and pinka's groups GIDs, above every removed "
    "account's, and a later uninstall keeps those accounts' homes that are still there."
)


def follow_ups(ctx: Context, items: Sequence[Item]) -> list[str]:
    """What the owner does afterwards, the kept secrets first."""
    found = []
    secrets = kept_secrets(ctx, items)
    if secrets:
        found.append(secrets_follow_up(ctx.names["keep_dir"], secrets))
    if any(i["kind"] == "logout" for i in items):
        me = (query_json(ctx.host, ["tailscale", "status", "--json"]) or {}).get("Self") or {}
        node = str(me.get("HostName") or ctx.machine or "this host")
        addresses = ", ".join(str(a) for a in me.get("TailscaleIPs") or [])
        found.append(
            f"Delete the node {node}{f' ({addresses})' if addresses else ''} in the Tailscale "
            "admin console (Machines): uninstall logs it out, which does not take it off the "
            "tailnet."
        )
    deploy_key = ctx.names["deploy_key"]
    if ctx.host.exists(deploy_key):
        rc, out, _ = ctx.host.run(["ssh-keygen", "-l", "-f", str(ctx.host.path(deploy_key))])
        words = out.split() if rc == 0 else []
        key = words[1] if len(words) > 1 else deploy_key
        repo = deployed_repo(ctx)
        where = f"the Git host of {repo}" if repo else "the Git host of the platform's repository"
        found.append(
            f"Revoke the platform's read-only deploy key {key} on {where}: uninstall removes "
            "its private half from this host."
        )
    found += [
        home_follow_up(ctx.host, i)
        for i in items
        # removed or locked by this run, or locked by an earlier one (it carries its UID)
        if i["kind"] == "account"
        and (i["action"] in ("remove", "lock") or "uid" in i)
        and kept_home(ctx, str(i["name"]), str(i.get("home") or ""))
    ]
    if any(i["kind"] == "kept_accounts" for i in items):
        found.append(KEPT_FOLLOW_UP)
    return found


# What stays with the lab's data without --purge-data, and the ways on.
KEPT_FOLLOW_UP = (
    "The lab's data stays on this host with its accounts and groups, the accounts locked: no "
    "login, and no UID or GID that owns the data is free for another account. To bring the data "
    "into a new lab, restore it from the backups. Before you install pinka on this host again, "
    "move the kept lab root away or delete it on purpose; the install then takes the kept "
    "accounts and groups over and undoes the lock of the accounts it manages (infra's, the "
    "researchers it lists, the platform it deploys); the others stay locked. To remove the "
    "accounts, the groups and the data together, run uninstall again with --purge-data; the data "
    "of an Incus that is gone stays then, too, and you delete it yourself."
)


def plan_text(plan: Mapping[str, Any]) -> str:
    """The plan for people, in removal order, what stays at the end."""
    items = plan["items"]
    data = "removed (--purge-data)" if plan["purge_data"] else "kept"
    lines = [
        f"Uninstall plan for {plan['machine'] or 'this host'} "
        f"(install record: {plan['record']}; the lab's data: {data})",
        "",
    ]
    width = max([len(i["name"]) for i in items] + [10])
    width = min(width, 32)
    # A lab root whose lock would change it is a lock, not a kept item.
    locks_root = [i for i in items if i["kind"] == "lab_root" and changes_something(i)]
    for phase in PHASES:
        acting = [
            i for i in items if i["phase"] == phase and (i["action"] != "keep" or i in locks_root)
        ]
        if acting:
            lines.append(f"{phase}: {PHASE_TITLES[phase]}")
            lines += [
                f"  {'lock' if i in locks_root else i['action']:<8} {i['name']:<{width}}  "
                f"{i['reason']}"
                for i in acting
            ]
    kept = [i for i in items if i["action"] == "keep" and i not in locks_root]
    if kept:
        lines += ["", "Kept:"]
        lines += [f"  keep     {i['name']:<{width}}  {i['reason']}" for i in kept]
    if plan.get("backup_access"):
        lines += [
            "",
            f"The kept backups open with the key and settings in {plan['backup_access']} "
            f"(root only; {plan['kept_dir']}/README.txt says how).",
        ]
    if plan.get("follow_ups"):
        lines += ["", "Afterwards:"]
        lines += [f"  - {f}" for f in plan["follow_ups"]]
    if plan["warnings"]:
        lines += ["", "Warnings:"]
        lines += [f"  - {w}" for w in plan["warnings"]]
    if plan["refusal"]:
        lines += ["", f"Refused: {plan['refusal']}"]
    restore = sum(1 for i in items if i["action"] == "restore")
    remove = sum(1 for i in items if i["action"] == "remove" and i.get("counted", True))
    lock = sum(1 for i in items if i["action"] == "lock") + len(locks_root)
    lines += ["", f"{remove} to remove, {restore} to restore, {lock} to lock, {len(kept)} kept."]
    return "\n".join(lines) + "\n"


# --- the removal, kind by kind ------------------------------------------------------------------

# What each command says when the object it was to remove is not there. Nothing else counts:
# "no such file or directory" of a daemon's socket, say, means that nobody was asked.
GONE = {
    "docker": r"no such (container|image|network)|network \S+ not found",
    "nft": r"error: (could not process rule: )?no such file or directory",
    "ip": r"cannot find device",
    "systemctl": r"unit \S+ (not loaded|not found|does not exist)",
    "tailscale": r"does not exist",
    "gpasswd": r"does not exist|is not a member",
    "rpm": r"is not installed",
    "semanage": r"is not defined",
}
# Incus's error ends with what it did not find, which may be another object than the one to
# remove: what each removal (the first words after ``incus``) must name. What was in a
# project went with it.
INCUS_GONE = {
    "delete": "instance",
    "image": "image",
    "storage volume": "storage (pool|pool volume|volume)",
    "storage": "storage pool",
    "profile": "profile",
    "project": "project",
    "network acl": "network acl",
    "network": "network",
    "config trust": "certificate",
}
COMMAND_MISSING = 127


def gone_pattern(argv: Sequence[str]) -> str:
    """What a removal says when its object is not there; "" when nobody knows."""
    if argv[0] != "incus":
        return GONE.get(argv[0], "")
    noun = INCUS_GONE.get(" ".join(argv[1:3])) or INCUS_GONE.get(argv[1])
    return rf"\b({noun}|project) not found$" if noun else ""


def said_by(command: str, line: str) -> str:
    """A command's error line with the command's name before it, once."""
    return line if line.startswith(f"{command}:") else f"{command}: {line}"


def error_lines(rc: int, out: str, err: str) -> list[str]:
    """What a failed command said went wrong: its error lines, else its last line.

    The last line is not always the one: nft repeats the command and marks the
    place below its error, docker ends with the exit status, and dpkg and rpm
    give the cause in the line after the one that ends with a colon.
    """
    said = [
        line.strip()
        for line in (err.strip() or out.strip()).splitlines()
        if line.strip(" \t^~") and not re.fullmatch(r"exit status \d+", line.strip())
    ]
    errors = [
        f"{line} {said[i + 1]}" if line.endswith(":") and said[i + 1 :] else line
        for i, line in enumerate(said)
        if re.search(r"\b(error|failed)\b", line, re.IGNORECASE)
    ]
    return errors or said[-1:] or [f"exit status {rc}"]


def error_line(rc: int, out: str, err: str, about: str = "") -> str:
    """The first of a failed command's error lines (``about`` a name, when one names it)."""
    lines = error_lines(rc, out, err)
    return next((line for line in lines if about and about in re.split(r"[\s:]", line)), lines[0])


def outcome(host: Host, argv: Sequence[str], done: str = "removed") -> tuple[str, str]:
    """Run a command: ``done``, ``already_gone``, or ``failed`` with what it said.

    Only a removal can find its object gone (``GONE``), and only when every
    error says so; a command that sets something back has failed then.
    """
    rc, out, err = host.run(argv)
    if rc == 0:
        return done, ""
    gone = gone_pattern(argv) if done == "removed" and rc != COMMAND_MISSING else ""
    if gone and all(re.search(gone, x, re.IGNORECASE) for x in error_lines(rc, out, err)):
        return "already_gone", ""
    return "failed", f"{' '.join(argv[:3])}: {error_line(rc, out, err)}"


def apply_stop(ctx: Context, it: Item) -> tuple[str, str]:
    """``pinka stop``: the platform's drain hook, the arbiter idle, the targets stopped."""
    host = ctx.host
    targets = ["systemctl", "stop", "pinka-platform.target", "pinka-lab.target"]
    if host.exists(ctx.names["pinka_cli"]):
        rc, out, err = host.run([ctx.names["pinka_cli"], "stop"])
        if rc == 0:
            return "removed", "drained and stopped"
        result, why = outcome(host, targets)
        return (
            result,
            f"pinka stop failed ({error_line(rc, out, err)}); stopped with systemctl"
            if result == "removed"
            else why,
        )
    return outcome(host, targets)


def apply_unit(ctx: Context, it: Item) -> tuple[str, str]:
    """Stop and disable a unit, remove its file, drop-ins and links."""
    host, unit = ctx.host, it["name"]
    path = ctx.unit_file(unit)
    stem, _, suffix = unit.rpartition(".")
    if it.get("template"):
        host.run(["systemctl", "stop", f"{stem}*.{suffix}"])
    host.run(["systemctl", "disable", "--now", unit])
    links = [
        p
        for pattern in (f"*.wants/{unit}", f"*.requires/{unit}", f"*.wants/{stem}*.{suffix}")
        for p in host.glob(f"{ctx.names['unit_dir']}/{pattern}")
    ]
    found = host.exists(path) or bool(links) or host.exists(f"{path}.d")
    kept = []
    for leftover in [*sorted(set(links)), f"{path}.d", path]:
        if host.exists(leftover) or host.path(leftover).is_symlink():
            why = ctx.delete(leftover)
            if why:
                kept.append(f"{leftover} {RULE_KEEPS}{why}")
    if kept:
        return "kept", "; ".join(kept)
    return ("removed", "") if found else ("already_gone", "")


def apply_incus(ctx: Context, it: Item) -> tuple[str, str]:
    """Remove one Incus object pinka created, or set a server or project setting back."""
    project = ["--project", str(it.get("project", ""))] if it.get("project") else []
    obj = str(it.get("object", it["name"]))
    commands = {
        "instance": ["incus", "delete", "--force", *project, obj],
        "image": ["incus", "image", "delete", *project, obj],
        "volume": ["incus", "storage", "volume", "delete", str(it.get("pool", "")), obj, *project],
        "profile": ["incus", "profile", "delete", obj, *project],
        "project": ["incus", "project", "delete", obj],
        "network": ["incus", "network", "delete", obj],
        "acl": ["incus", "network", "acl", "delete", obj],
        "certificate": ["incus", "config", "trust", "remove", obj],
        "pool": ["incus", "storage", "delete", obj],
    }
    # A value is set as one key=value argument: as an argument of its own, a
    # value such as -1 would be read as an option (cmd/incus/utils.go, getConfig).
    if it["kind"] == "incus_config":
        value = str(it.get("value") or "")
        argv = (
            ["incus", "config", "set", f"{it['name']}={value}"]
            if value
            else ["incus", "config", "unset", it["name"]]
        )
        return outcome(ctx.host, argv, done="restored")
    if it["kind"] == "incus_project_config":
        value = str(it.get("value") or "")
        target, setting = str(it["project"]), str(it["setting"])
        argv = (
            ["incus", "project", "set", target, f"{setting}={value}"]
            if value
            else ["incus", "project", "unset", target, setting]
        )
        return outcome(ctx.host, argv, done="restored")
    return outcome(ctx.host, commands[it["kind"]])


def firewalld_restore(ctx: Context, it: Item) -> tuple[str, str]:
    """Put an interface back in its zone, or out of pinka's."""
    command = firewall_cmd(ctx)
    if command is None:
        return "failed", "firewalld cannot be reached"
    interface, zone = it["name"], str(it.get("zone") or "")
    rc, out, _ = ctx.host.run([*command, f"--get-zone-of-interface={interface}"])
    current = out.strip() if rc == 0 else ""
    if zone:
        if current == zone:
            return "already_gone", ""
        return outcome(
            ctx.host,
            [*command, f"--zone={zone}", f"--change-interface={interface}"],
            done="restored",
        )
    if current in ctx.names["firewalld_zones"]:
        return outcome(
            ctx.host,
            [*command, f"--zone={current}", f"--remove-interface={interface}"],
            done="restored",
        )
    return "already_gone", ""


def apply_firewall(ctx: Context, it: Item) -> tuple[str, str]:  # noqa: PLR0911 - one command per kind
    """Remove one firewall object pinka added."""
    host, kind = ctx.host, it["kind"]
    if kind == "nft_table":
        return outcome(host, ["nft", "delete", "table", *it["name"].split()])
    if kind == "docker_user_rule":
        rule = [str(w) for w in it["rule"]]
        if not host.ok([it["tool"], "-C", "DOCKER-USER", *rule]):
            return "already_gone", ""
        return outcome(host, [it["tool"], "-D", "DOCKER-USER", *rule])
    if kind == "interface":
        return outcome(host, ["ip", "link", "delete", it["name"]])
    if kind == "firewalld_interface":
        return firewalld_restore(ctx, it)
    command = firewall_cmd(ctx)
    if kind.startswith("firewalld_") and command is None:
        return "failed", "firewalld cannot be reached"
    if kind == "firewalld_service":
        return outcome(
            host, [*(command or []), f"--zone={it['zone']}", f"--remove-service={it['service']}"]
        )
    if kind == "firewalld_trusted":
        return outcome(
            host, [*(command or []), "--zone=trusted", f"--remove-interface={it['name']}"]
        )
    if kind == "firewalld_zone":
        return outcome(host, [*(command or []), f"--delete-zone={it['name']}"])
    words = it["name"].split()[1:]
    if words[-2:] == ["comment", f"'{ctx.names['ufw_comment']}'"]:
        words = words[:-2]
    argv = (
        ["ufw", "route", "delete", *words[1:]]
        if words[:1] == ["route"]
        else ["ufw", "delete", *words]
    )
    return outcome(host, argv)


def apply_tailscale(ctx: Context, it: Item) -> tuple[str, str]:
    """Turn off a serve entry pinka added, or log out the node pinka joined."""
    if it["kind"] == "serve":
        scheme, _, port = str(it["entry"]).partition(":")
        return outcome(ctx.host, ["tailscale", "serve", f"--{scheme}={port}", "off"])
    return outcome(ctx.host, ["tailscale", "logout"])


def strip_blocks(text: str, names: Sequence[str] | None = None) -> str:
    """A file without pinka's blocks (``# BEGIN pinka <name>`` to ``# END pinka <name>``).

    Args:
        text: The file's content.
        names: Only these blocks (all of pinka's when None).
    """
    kept, inside = [], False
    for line in text.splitlines(keepends=True):
        begin = re.match(r"^# BEGIN pinka (.+?)\s*\Z", line)
        if begin and (names is None or begin.group(1) in names):
            inside = True
        elif inside and re.match(r"^# END pinka ", line):
            inside = False
        elif not inside:
            kept.append(line)
    return "".join(kept)


def apply_hold(ctx: Context, it: Item) -> tuple[str, str]:
    """Take off a hold pinka added: its block in a file, or the package manager's lock."""
    host = ctx.host
    if it["kind"] == "hold_file":
        path = it["path"]
        text = host.read(path)
        names = it.get("blocks")
        if text is None or not set(hold_blocks(text)) & set(names or hold_blocks(text)):
            return "already_gone", ""
        rest = strip_blocks(text, names)
        if it.get("delete_if_empty") and not rest.strip():
            why = ctx.delete(path)
            if why:
                return "kept", f"{RULE_KEEPS}{why}"
        else:
            host.write(path, rest, host.mode(path))
        return "removed", ""
    rc, out, _ = host.run(ctx.family["holds_list"])
    if rc == 0 and not re.search(
        rf"(^|[\s:/]){re.escape(it['name'])}([-:\s.]|$)", out, re.MULTILINE
    ):
        return "already_gone", ""
    return outcome(host, [*ctx.family["unhold"], it["name"]])


def apply_repo_key(ctx: Context, it: Item) -> tuple[str, str]:
    """Remove from rpm's keyring a key pinka imported."""
    results = [outcome(ctx.host, ["rpm", "-e", "--allmatches", key]) for key in it["packages"]]
    failed = [why for result, why in results if result == "failed"]
    if failed:
        return "failed", "; ".join(failed)
    return ("removed", "") if any(r == "removed" for r, _ in results) else ("already_gone", "")


def blocked_packages(ctx: Context, output: str, candidates: Sequence[str]) -> set[str]:
    """The candidates a test removal says other packages still need."""
    found = set()
    for match in re.finditer(ctx.family["blocked"], output, re.MULTILINE):
        groups = match.groupdict()
        if groups.get("package"):
            found.add(groups["package"].split(":")[0])
        elif groups.get("capability"):
            rc, out, _ = ctx.host.run([*ctx.family["provides"], groups["capability"]])
            found.update(n for n in out.split() if rc == 0 and n in candidates)
    return found & set(candidates)


def take_off(ctx: Context, names: Sequence[str], purging: Sequence[str]) -> dict[str, str]:
    """Remove packages, then purge some of them.

    All of them go in one command, because they may require each other whichever
    of them is purged. The purges follow (rpm and pacman have none).

    Returns:
        What each package's last command said, for a package that stays.
    """
    commands = [(ctx.family["remove_keeping_config"], names)]
    if list(ctx.family["remove"]) != list(ctx.family["remove_keeping_config"]):
        commands.append((ctx.family["remove"], purging))
    details: dict[str, str] = {}
    for command, group in commands:
        if group:
            rc, out, err = ctx.host.run([*command, *group])
            details.update({name: error_line(rc, out, err, name) for name in group})
    return details


def remove_packages(ctx: Context, names: Sequence[str]) -> dict[str, tuple[str, str]]:
    """Remove packages exactly, never one another package still needs.

    A test removal names the candidates others depend on; they are kept and
    the rest is tested again, until the test passes or nothing is left.

    Returns:
        Each package's result.
    """
    try:
        listed = listed_packages(ctx)
    except PackagesUnreadError as unread:
        return dict.fromkeys(names, ("failed", f"not removed: {unread}"))
    results: dict[str, tuple[str, str]] = {
        n: ("already_gone", "") for n in names if n not in listed
    }
    candidates = [n for n in names if n in listed]
    while candidates:
        rc, out, err = ctx.host.run([*ctx.family["test_remove"], *candidates])
        if rc == 0:
            break
        blocked = blocked_packages(ctx, f"{out}\n{err}", candidates)
        if not blocked:
            detail = error_line(rc, out, err)
            results.update(
                {n: ("failed", f"the test removal failed: {detail}") for n in candidates}
            )
            return results
        for name in blocked:
            results[name] = ("kept", "another package still needs it")
        candidates = [n for n in candidates if n not in blocked]
    if not candidates:
        return results
    # A package whose purge deletes kept data, or a path the deletion rule
    # keeps (checked now), is removed without purging: its data and
    # configuration stay.
    deletes = {n: why for n in candidates if (why := purge_kept(ctx, n))}
    purging = [n for n in candidates if n not in deletes]
    details = take_off(ctx, candidates, purging)
    try:
        left = listed_packages(ctx)
    except PackagesUnreadError as unread:
        why = f"nobody can tell whether it is gone: {unread}"
        return {**results, **dict.fromkeys(candidates, ("failed", why))}
    for name in candidates:
        if left.get(name):
            results[name] = ("failed", f"still installed: {details[name]}")
        elif name in left and name not in deletes:
            results[name] = ("failed", f"removed, but its purge failed: {details[name]}")
        elif name in deletes:
            results[name] = ("removed", f"{NOT_PURGED}{deletes[name]}")
        else:
            results[name] = ("removed", "")
    return results


def unneeded(ctx: Context) -> list[str]:
    """What the package manager says no package needs any more (installed as a dependency).

    Raises:
        PackagesUnreadError: The query failed.
    """
    rc, out, err = ctx.host.run(ctx.family["unneeded"])
    # pacman's exit status when there is none, which it has for its errors too.
    none = rc == ctx.family["unneeded_none"] and not re.search(r"(?m)^error:", err)
    if rc != 0 and not none:
        raise PackagesUnreadError(said_by(ctx.family["unneeded"][0], error_line(rc, out, err)))
    return sorted(
        {m.group("package") for m in re.finditer(ctx.family["unneeded_line"], out, re.MULTILINE)}
    )


def remove_dependencies(ctx: Context, keep: Sequence[str] = ()) -> tuple[str, str]:
    """Remove the dependencies pinka's packages pulled in, as long as nothing needs them.

    Only packages absent at the first install (the record's package list) and
    no longer needed count; one the owner installed later is not a
    dependency and stays.

    Args:
        ctx: The host.
        keep: The packages of the components that stay: none of them goes.

    Returns:
        The result and its reason.
    """
    before = {*(ctx.pre.get("packages") or {}), *keep}
    removed: list[str] = []
    configured: list[str] = []
    failed: dict[str, str] = {}
    for _ in range(10):
        try:
            listed = unneeded(ctx)
        except PackagesUnreadError as unread:
            failed["what no package needs any more is not known"] = str(unread)
            break
        candidates = [n for n in listed if n not in before and n not in removed and n not in failed]
        if not candidates:
            break
        done = remove_packages(ctx, candidates)
        now = [n for n, (result, _) in done.items() if result == "removed"]
        configured += [n for n in now if done[n][1].startswith(NOT_PURGED)]
        failed.update({n: why for n, (result, why) in done.items() if result == "failed"})
        if not now:
            break
        removed += now
    if not removed and not failed:
        return "already_gone", ""
    parts = [f"{n}: {why}" for n, why in sorted(failed.items())]
    if removed:
        parts.append(f"{len(removed)} removed: {', '.join(sorted(removed))}")
    if configured:  # last: the report reads the names from here to the end (not_purged)
        parts.append(f"{DEPENDENCIES_NOT_PURGED}{', '.join(sorted(configured))}")
    return "failed" if failed else "removed", "; ".join(parts)


# The start of the reason of a package removed without purging, and of the
# dependencies' list of such packages; the report lists them (report_follow_ups).
NOT_PURGED = "removed, not purged: "
DEPENDENCIES_NOT_PURGED = "removed, not purged (their configuration stays): "


def not_purged(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """The packages this run left with only their configuration."""
    found = []
    for r in items:
        reason = str(r.get("reason") or "")
        if r.get("kind") == "package" and reason.startswith(NOT_PURGED):
            found.append(str(r["name"]))
        elif r.get("kind") == "dependencies" and DEPENDENCIES_NOT_PURGED in reason:
            found += reason.split(DEPENDENCIES_NOT_PURGED, 1)[1].split(", ")
    return sorted(set(found))


# What the report says of a locked account that still runs processes.
STILL_RUNNING = "it still runs processes of a session opened before the lock"


def lock_account(ctx: Context, it: Item) -> tuple[str, str]:
    """Lock a kept account: its password locked, no login shell, expired.

    Only an account the kept-accounts file notes, with the UID the plan
    found: the next install undoes what the lock changed from that note.
    """
    host, name = ctx.host, it["name"]
    entry = parse_db(host.read_db("/etc/passwd"), 6).get(name)
    if entry is None:
        return "already_gone", ""
    if entry[1] != it["uid"]:
        return "failed", f"not locked: {name} has UID {entry[1]} now, {it['uid']} in the plan"
    noted = read_json(host, ctx.names["kept_accounts"])
    if not any(
        isinstance(e, Mapping) and e.get("name") == name and str(e.get("uid")) == it["uid"]
        for e in (noted.get("accounts") or [] if isinstance(noted, dict) else [])
    ):
        return "failed", (
            f"not locked: {ctx.names['kept_accounts']} does not note it, so the next install "
            "could not undo the lock"
        )
    rc, out, err = host.run(
        ["usermod", "-L", "-e", ctx.names["lock_expire"], "-s", ctx.names["nologin"], name]
    )
    if rc != 0:
        return (
            "failed",
            f"usermod: {(err.strip() or out.strip() or f'exit status {rc}').splitlines()[-1]}",
        )
    why = "password locked, no login shell, expired"
    if host.run(["pgrep", "-u", name])[0] == 0:
        return "locked", f"{why}; {STILL_RUNNING}: end them (pkill -KILL -u {name})"
    return "locked", why


def apply_account(ctx: Context, it: Item) -> tuple[str, str]:  # noqa: PLR0911, PLR0912 - one command per kind
    """Remove a membership, a key, an account or a group; put a membership back; lock an account."""
    host, kind = ctx.host, it["kind"]
    if kind == "membership":
        groups = parse_db(host.read_db("/etc/group"), 3)
        present = it["user"] in members(groups, it["group"])
        if it["action"] == "restore":
            return (
                ("already_gone", "")
                if present
                else outcome(host, ["gpasswd", "-a", it["user"], it["group"]], "restored")
            )
        return (
            outcome(host, ["gpasswd", "-d", it["user"], it["group"]])
            if present
            else ("already_gone", "")
        )
    if kind == "key":
        path = f"{it['home']}/.ssh/authorized_keys"
        text = host.read(path)
        lines = (text or "").splitlines(keepends=True)
        kept = [line for line in lines if line.strip() != it["key"].strip()]
        if text is None or len(kept) == len(lines):
            return "already_gone", ""
        info = host.path(path).stat()
        host.write(path, "".join(kept), info.st_mode & 0o7777)
        if host.root == "/":
            os.chown(path, info.st_uid, info.st_gid)
        return "removed", ""
    if kind == "account" and it["action"] == "lock":
        return lock_account(ctx, it)
    if kind == "account":
        why = record_removed(ctx, it)
        if why:
            return "failed", f"not removed: the record of removed accounts: {why}"
        rc, out, err = host.run(["userdel", it["name"]])
        if rc == 6:  # noqa: PLR2004 - userdel: the account does not exist
            result, why = "already_gone", ""
        elif rc == 8:  # noqa: PLR2004 - userdel: the account is logged in
            unrecord_removed(ctx, it)
            return (
                "failed",
                f"{it['name']} is logged in or runs processes; end them and run uninstall again",
            )
        elif rc != 0:
            unrecord_removed(ctx, it)
            return (
                "failed",
                f"userdel: {(err.strip() or out.strip() or f'exit status {rc}').splitlines()[-1]}",
            )
        else:
            result, why = "removed", ""
        return result, why
    rc, out, err = host.run(["groupdel", it["name"]])
    if rc == 6:  # noqa: PLR2004 - groupdel: the group does not exist
        return "already_gone", ""
    if rc != 0:
        return (
            "failed",
            f"groupdel: {(err.strip() or out.strip() or f'exit status {rc}').splitlines()[-1]}",
        )
    return "removed", ""


# What the record of removed accounts notes of each.
RECORDED = ("name", "uid", "gid", "group", "home")


def record_removed(ctx: Context, it: Item) -> str:
    """Note an account in the record of removed accounts before it goes; why it cannot be, or ""."""
    if ctx.removed_refused:
        return ctx.removed_refused
    path = ctx.names["removed_accounts"]
    entry = {k: str(it.get(k) or "") for k in RECORDED}
    entries = list(ctx.removed)
    # One entry per account and run: a re-run of the same plan adds none; an
    # earlier run's entry stays apart, so its home stays kept (recorded_homes).
    if not any(
        e.get("run") == ctx.run and all(e.get(k) == v for k, v in entry.items()) for e in entries
    ):
        entries.append({**entry, "removed_at": utc_now(), "run": ctx.run})
    try:
        write_json(ctx.host, path, {"schema_version": 1, "accounts": entries}, 0o600)
    except OSError as exc:
        return f"{path} cannot be written ({exc})"
    ctx.removed = entries
    return ""


def unrecord_removed(ctx: Context, it: Item) -> None:
    """Take this run's entry of an account whose removal failed out of the record again.

    The account is still there; a later run records it anew. When the record
    cannot be written the entry stays (its home stays kept: the safe side).
    """
    entries = [
        e for e in ctx.removed if not (e.get("run") == ctx.run and e.get("name") == it["name"])
    ]
    if len(entries) == len(ctx.removed):
        return
    try:
        write_json(
            ctx.host,
            ctx.names["removed_accounts"],
            {"schema_version": 1, "accounts": entries},
            0o600,
        )
    except OSError:
        return
    ctx.removed = entries


def reload_after(ctx: Context, reload: str) -> tuple[bool, str]:
    """What a changed file needs: a check first where a mistake locks people out, then a reload."""
    host = ctx.host
    if reload == "sshd":
        rc, out, err = host.run([ctx.family["sshd"], "-t"])
        if rc != 0:
            return False, f"sshd -t: {(err.strip() or out.strip()).splitlines()[-1:]}"
        if host.ok(["systemctl", "is-active", "--quiet", ctx.family["ssh_service"]]):
            host.run(["systemctl", "reload", ctx.family["ssh_service"]])
    elif reload == "sudoers":
        rc, out, err = host.run(["visudo", "-c"])
        if rc != 0:
            return False, f"visudo -c: {(err.strip() or out.strip()).splitlines()[-1:]}"
    elif reload == "journald":
        host.run(["systemctl", "restart", "systemd-journald"])
    elif reload == "sysctl":
        # It sets what the host's other files say: not to off below what stays and needs it.
        on = needs_forwarding(ctx) and host.run(["sysctl", "-n", FORWARDING])[1].strip() == "1"
        host.run(["sysctl", "--system"])
        if on:
            host.run(["sysctl", "-w", f"{FORWARDING}=1"])
    elif reload == "ldconfig":
        host.run(["ldconfig"])
    elif reload == "daemon-reload":
        host.run(["systemctl", "daemon-reload"])
    return True, ""


def apply_file(ctx: Context, it: Item) -> tuple[str, str]:
    """Restore a shared file as it was, or remove pinka's; put it back if the check fails."""
    host, path = ctx.host, it["name"]
    old = host.read(path) if host.exists(path) else None
    old_mode = host.mode(path) if host.exists(path) else 0o644
    note = ""
    if it["kind"] == "edited_line":
        if old is None or it["line"] not in old.splitlines():
            return "already_gone", ""
        new = "".join(
            line for line in old.splitlines(keepends=True) if line.rstrip("\n") != it["line"]
        )
        host.write(path, new, int(it["mode"], 8), it["owner"], it["group"])
        result = "restored"
    elif it["action"] == "restore":
        if old == it["content"]:
            return "already_gone", ""
        host.write(path, it["content"], int(it["mode"], 8), it["owner"], it["group"])
        result = "restored"
    else:
        if old is None and not host.exists(path):
            return "already_gone", ""
        why = ctx.delete(path)
        if why:
            return "kept", f"{RULE_KEEPS}{why}"
        parent = str(Path(path).parent)
        stays = (
            ctx.delete_empty_dir(parent)
            if parent.endswith(".d") and host.is_empty_dir(parent)
            else ""
        )
        note = f"{parent} {RULE_KEEPS}{stays}" if stays else ""
        result = "removed"
    ok, why = reload_after(ctx, str(it.get("reload") or ""))
    if not ok:
        return "failed", put_back(ctx, it, old, old_mode, why)
    return result, note


def put_back(ctx: Context, it: Item, old: str | None, old_mode: int, why: str) -> str:
    """Put a file back as it was after its check failed; the failure's reason."""
    path = str(it["name"])
    kept = ctx.delete(path) if old is None else ""
    if old is not None:
        ctx.host.write(path, old, old_mode)
    reload_after(ctx, str(it.get("reload") or ""))
    if kept:
        return f"{why}; not put back: the file pinka wrote {RULE_KEEPS}{kept}"
    return f"put back as it was: {why}"


def apply_setting(ctx: Context, it: Item) -> tuple[str, str]:  # noqa: PLR0911 - one command per kind
    """Set a setting back, or take off what pinka set in the system."""
    host, kind = ctx.host, it["kind"]
    if kind == "timezone":
        result = outcome(host, ["timedatectl", "set-timezone", it["value"]], done="restored")
        if result[0] == "failed" and host.exists(f"/usr/share/zoneinfo/{it['value']}"):
            if host.exists("/etc/localtime") or host.path("/etc/localtime").is_symlink():
                why = ctx.delete("/etc/localtime")
                if why:
                    return "kept", f"/etc/localtime {RULE_KEEPS}{why}"
            host.path("/etc/localtime").symlink_to(f"/usr/share/zoneinfo/{it['value']}")
            return "restored", ""
        return result
    if kind == "sysctl":
        return outcome(host, ["sysctl", "-w", f"{it['key']}={it['value']}"], done="restored")
    if kind == "nocow":
        if not host.exists(it["name"]):
            return "already_gone", ""
        return outcome(host, ["chattr", "-C", it["name"]], done="restored")
    if kind == "selinux_fcontext":
        return outcome(host, ["semanage", "fcontext", "--delete", it["spec"]])
    if kind == "unit_state":
        if unit_state(ctx, it["name"]) != "enabled":
            return "already_gone", ""
        return outcome(host, ["systemctl", "disable", "--now", it["name"]], done="restored")
    if kind == "unmask":
        if unit_state(ctx, it["name"]) != "masked":
            return "already_gone", ""
        return outcome(host, ["systemctl", "unmask", it["name"]], done="restored")
    return outcome(host, ctx.family["initramfs"], done="restored")


def missing_copies(ctx: Context, path: str) -> list[str]:
    """What below a path should have been copied to the keep directory and was not."""
    return [
        c["source"]
        for c in kept_copies(ctx)
        if (c["source"] == path or c["source"].startswith(path.rstrip("/") + "/"))
        and not ctx.host.exists(f"{ctx.names['keep_dir']}/{c['dest']}")
    ]


def apply_path(ctx: Context, it: Item) -> tuple[str, str]:
    """Remove a path of pinka's: the state directory keeps the record until its own item."""
    host, kind, path = ctx.host, it["kind"], it["name"]
    if kind == "tooling":
        # Bootstrap removes it after the play, only while this result stays pending;
        # one this run created is bootstrap's own working directory, outside the rule.
        why = deletion_refusal(ctx, path) if ctx.opt_existed else ""
        return ("kept", f"{RULE_KEEPS}{why}") if why else ("pending", PENDING_REASON)
    if not host.exists(path):
        return "already_gone", ""
    missing = missing_copies(ctx, path)
    if missing:
        return "failed", f"not removed: the kept copy of {', '.join(missing)} is missing"
    if kind == "state_dir":
        return clear_state_dir(ctx, it)
    if kind == "data":
        mark_purging(ctx, path)
    why = ctx.delete(path)
    if why:
        return "kept", f"{RULE_KEEPS}{why}"
    return "removed", empty_parent_gone(ctx, path) if kind == "record" else ""


def mark_purging(ctx: Context, path: str) -> None:
    """Mark a lab root's identity as being purged, right before --purge-data deletes it.

    The deletion takes the marker with it. Marked (``purging``) in the install record and in the
    kept-accounts note, wherever the identity of the lab root at ``path`` (this install's, or one
    kept elsewhere) is noted: an uninstall run again from the records finishes, and anything else
    (preflight, a bootstrap run, doctor) refuses the lab root until it has. A lab root the
    deletion rule keeps stays unmarked.
    """
    if deletion_refusal(ctx, path):
        return
    target = lab_root_path(path)
    names = [ctx.names["record"]]
    if not ctx.kept_refused:  # a note uninstall does not trust is never rewritten as root's
        names.append(ctx.names["kept_accounts"])
    for name in names:
        data = read_json(ctx.host, name)
        if isinstance(data, dict) and mark_identities(data, target, ctx.pinka_root):
            write_json(ctx.host, name, data, 0o600)


def mark_identities(data: dict[str, Any], target: str, pinka_root: str) -> bool:
    """Set ``purging`` on each identity in a record or note of the lab root at ``target``."""
    found = []
    if target == lab_root_path(pinka_root):
        found += [data.get("lab_root"), data.get("lab_root_identity")]
    for root in data.get("kept_lab_roots") or []:
        if isinstance(root, dict) and lab_root_path(str(root.get("path"))) == target:
            found.append(root.get("identity"))
    marked = False
    for identity in found:
        if isinstance(identity, dict) and identity.get("purging") is not True:
            identity["purging"] = True
            marked = True
    return marked


def empty_parent_gone(ctx: Context, path: str) -> str:
    """Remove the record's parent once empty, through the rule; why it stays, or ""."""
    parent = str(Path(path).parent)
    why = ctx.delete_empty_dir(parent) if ctx.host.is_empty_dir(parent) else ""
    return f"{parent} {RULE_KEEPS}{why}" if why else ""


def clear_state_dir(ctx: Context, it: Item) -> tuple[str, str]:
    """Remove the state directory's entries but its keep list; each through the rule."""
    path = it["name"]
    keep = {str(k) for k in it.get("keep") or []}
    kept = []
    for entry in sorted(ctx.host.path(path).iterdir()):
        name = f"{path}/{entry.name}"
        if name not in keep:
            why = ctx.delete(name)
            if why:
                kept.append(f"{name} {RULE_KEEPS}{why}")
    return "removed", "; ".join(["the install record goes last", *kept])


def apply_created_dir(ctx: Context, it: Item) -> tuple[str, str]:
    """Remove a directory pinka created outside its paths, only when it is empty."""
    host, path = ctx.host, it["name"]
    if not host.exists(path):
        return "already_gone", ""
    if not host.is_empty_dir(path):
        return "kept", "not empty: what is in it is not pinka's to remove"
    why = ctx.delete_empty_dir(path)
    if why:
        return "kept", f"{RULE_KEEPS}{why}"
    return "removed", ""


KEEP_README = """\
What pinka's uninstall kept outside pinka's paths ({when}). Root only.

{copies}
The kept backups (restic; uninstall never deletes them) open with the kept
key, as root:

  export RESTIC_REPOSITORY_FILE={keep}/backup/secrets/repository
  export RESTIC_PASSWORD_FILE={keep}/backup/secrets/password
  {keep}/backup/restic snapshots

For an SFTP repository, add the kept key and the backup server's host keys:

  {keep}/backup/restic -o sftp.args='-i {keep}/backup/secrets/ssh_key \\
    -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \\
    -o UserKnownHostsFile={keep}/backup/config/known_hosts' snapshots

The signing keys' public halves stay in the research space
(shared/signing-keys); they verify what the platform signed.

This directory grants access to the backups (the repository's password,
the SFTP key, the vault password). Copy it off this host, then delete it
securely, as root, all but the record of removed accounts:

  tar -C {parent} -cf - {name} | ssh <you>@<safe-host> 'umask 077; cat > pinka-kept.tar'
  {deletion}

{record_note}

On an SSD or a copy-on-write file system (btrfs) shred cannot reach every
old copy: then also change the repository's password (restic key passwd,
from the copy) and replace the SFTP key on the backup server.
"""


def copy_tree(src: Path, dest: Path, owners: bool) -> None:
    """Copy a file or a directory tree with its modes (and owners, as root on a host).

    A link is followed only at the top (the restic link names the binary).
    """
    if src.is_dir():
        shutil.copytree(src, dest, symlinks=True, dirs_exist_ok=True)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    if not owners:
        return
    pairs = [(src, dest)]
    if src.is_dir():
        pairs += [(src / rel, dest / rel) for rel in (p.relative_to(src) for p in src.rglob("*"))]
    for source, target in pairs:
        info = source.lstat() if source != src else source.stat()
        os.lchown(target, info.st_uid, info.st_gid)


def apply_keep_copy(ctx: Context, it: Item) -> tuple[str, str]:
    """Copy what stays into the keep directory (root only) and describe it there."""
    host = ctx.host
    src = host.path(it["name"])
    if not src.exists():
        return "already_gone", ""
    keep = host.path(ctx.names["keep_dir"])
    keep.mkdir(mode=0o700, parents=True, exist_ok=True)
    keep.chmod(0o700)
    copy_tree(src, host.path(it["dest"]), owners=host.root == "/" and os.geteuid() == 0)
    copies = "".join(
        f"  {c['dest']}: {c['what']} (from {c['source']})\n"
        for c in ctx.names["kept_copies"]
        if host.exists(f"{ctx.names['keep_dir']}/{c['dest']}")
    )
    host.write(
        f"{ctx.names['keep_dir']}/README.txt",
        KEEP_README.format(
            when=utc_now(),
            copies=copies,
            keep=ctx.names["keep_dir"],
            parent=str(Path(ctx.names["keep_dir"]).parent),
            name=Path(ctx.names["keep_dir"]).name,
            deletion=keep_deletion(ctx.names["keep_dir"]),
            record_note=textwrap.fill(KEEP_RECORD.format(record=ctx.names["removed_accounts"]), 72),
        ),
        0o600,
    )
    return "kept", f"copied to {it['dest']}"


def apply_kept_accounts(ctx: Context, it: Item) -> tuple[str, str]:
    """Note the kept accounts and groups, root only, before any lock."""
    entries = dict(it["entries"])
    data = {"schema_version": SCHEMA_VERSION, "written_at": utc_now(), **entries}
    write_json(ctx.host, it["name"], data, 0o600)
    return "kept", (
        f"noted {len(entries['accounts'])} accounts and {len(entries['groups'])} groups before "
        "the lock"
    )


ACL_XATTRS = ("system.posix_acl_access", "system.posix_acl_default")
# What lock_directory says when the directory it opened is not the one it checked.
SWAPPED = "it changed while it was being locked"
# A locked top: root only.
LOCKED_MODE = 0o700


def acl_names(fd: int) -> list[str]:
    """The POSIX ACL attributes an open file carries (none where the file system has no xattrs)."""
    try:
        return [a for a in os.listxattr(fd) if a in ACL_XATTRS]
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
        return []


def lock_directory(path: Path, *, chown: bool) -> tuple[bool, str]:
    """Make a directory root:root 0700 without ACL entries; nothing inside changes.

    Every change goes through one descriptor of the directory itself, opened
    without following a link and checked against the path's ``lstat``, so a
    link swapped in meanwhile changes nothing elsewhere.

    Args:
        path: The directory (no link).
        chown: Give it to root:root (uninstall runs as root; tests on a fake
            root may not).

    Returns:
        Whether anything changed, and what is still wrong ("" when locked).

    Raises:
        OSError: The directory cannot be opened or changed.
    """
    before = path.lstat()
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            return False, SWAPPED
        present = acl_names(fd)
        for name in present:
            os.removexattr(fd, name)
        if chown and (opened.st_uid, opened.st_gid) != (0, 0):
            os.fchown(fd, 0, 0)
        os.fchmod(fd, LOCKED_MODE)  # exactly 0700: no setgid, sticky or group bits
        after = os.fstat(fd)
        left = acl_names(fd)
    finally:
        os.close(fd)
    wrong = []
    if after.st_mode & 0o7777 != LOCKED_MODE:
        wrong.append(f"mode {after.st_mode & 0o7777:04o}")
    if chown and (after.st_uid, after.st_gid) != (0, 0):
        wrong.append(f"owner {after.st_uid}:{after.st_gid}")
    if left:
        wrong.append(f"ACL {', '.join(left)}")
    changed = bool(present) or (opened.st_mode & 0o7777) != LOCKED_MODE
    changed = changed or (chown and (opened.st_uid, opened.st_gid) != (0, 0))
    return changed, "; ".join(wrong)


def apply_lab_root(ctx: Context, it: Item) -> tuple[str, str]:  # noqa: PLR0911 - one return per refusal
    """Lock the lab root to root: root:root 0700, no ACL entries. It blocks nothing: kept either way."""
    host = ctx.host
    real = str(it.get("real") or "")
    if not real:
        return "kept", it["reason"]
    as_root = os.geteuid() == 0
    if host.root == "/" and not as_root:
        return "kept", f"{NOT_LOCKED}uninstall does not run as root"
    try:
        if not host.exists(it["name"]):
            return "already_gone", ""
        now = host.real(it["name"])
        if now != real:
            return "kept", f"{NOT_LOCKED}it resolves to {now} now, to {real} in the plan"
        why = lab_root_refusal(host, real)
        if why:
            return "kept", f"{NOT_LOCKED}{why}"
        identity = ctx.lab_root_identity
        if isinstance(identity, dict):
            ident, missing = lab_root_marker(host, real)
            if ident != identity.get("id"):
                whose = missing or "another lab's"
                return "kept", f"{NOT_LOCKED}its marker {LAB_ROOT_MARKER} is {whose} now"
        info = host.path(real).lstat()
        was = f"{info.st_uid}:{info.st_gid} {info.st_mode & 0o7777:04o}"
        changed, wrong = lock_directory(host.path(real), chown=as_root)
    except OSError as exc:
        return "kept", f"{NOT_LOCKED}{type(exc).__name__}: {exc}"
    if wrong:
        return "kept", f"{NOT_LOCKED}{real} {wrong if wrong == SWAPPED else f'has {wrong}'}"
    done = "already locked" if not changed else f"{LAB_ROOT_LOCKED}{was})"
    return "kept", f"the lab's data: {done} to root: {real} is root:root 0700 without ACL entries"


APPLIERS: dict[str, Callable[[Context, Item], tuple[str, str]]] = {
    "stop": apply_stop,
    "unit": apply_unit,
    "container": lambda ctx, it: outcome(
        ctx.host, ["docker", "rm", "--force", "--volumes", str(it["object"])]
    ),
    "network": lambda ctx, it: (
        apply_incus(ctx, it)
        if it["phase"] == "incus"
        else outcome(ctx.host, ["docker", "network", "rm", it["name"]])
    ),
    "image": lambda ctx, it: (
        apply_incus(ctx, it)
        if it["phase"] == "incus"
        else outcome(ctx.host, ["docker", "image", "rm", it["name"]])
    ),
    **{
        k: apply_incus
        for k in (
            "instance",
            "volume",
            "profile",
            "project",
            "acl",
            "certificate",
            "pool",
            "incus_config",
            "incus_project_config",
        )
    },
    **{
        k: apply_firewall
        for k in (
            "nft_table",
            "docker_user_rule",
            "interface",
            "firewalld_interface",
            "firewalld_service",
            "firewalld_trusted",
            "firewalld_zone",
            "ufw_rule",
        )
    },
    "serve": apply_tailscale,
    "logout": apply_tailscale,
    "hold_file": apply_hold,
    "hold": apply_hold,
    "repo_file": apply_path,
    "repo_key": apply_repo_key,
    "dependencies": lambda ctx, it: remove_dependencies(ctx, it.get("keep") or ()),
    **{k: apply_account for k in ("membership", "key", "account", "group")},
    "file": apply_file,
    "edited_line": apply_file,
    **{
        k: apply_setting
        for k in (
            "timezone",
            "sysctl",
            "nocow",
            "selinux_fcontext",
            "unit_state",
            "unmask",
            "initramfs",
        )
    },
    **{k: apply_path for k in ("path", "state_dir", "config", "data", "record", "tooling")},
    "created_dir": apply_created_dir,
    "lab_root": apply_lab_root,
    "kept_accounts": apply_kept_accounts,
}
# The items kept that do something: copy, note or lock.
ACTING_KEEPS = ("keep_copy", "lab_root", "kept_accounts")
# Uninstall's own records: they go only when no item before them failed.
RECORDS = ("state_dir", "config", "record")
EPILOGUES = {
    "units": [["systemctl", "daemon-reload"], ["systemctl", "reset-failed"]],
    "dropins": [["systemctl", "daemon-reload"]],
}


def result_of(it: Item, result: str, why: str) -> dict[str, Any]:
    """An item's line in the report."""
    reason = why or it["reason"]
    return {
        "phase": it["phase"],
        "kind": it["kind"],
        "name": it["name"],
        "action": it["action"],
        "result": result,
        "reason": reason,
    }


def apply_phase(
    ctx: Context,
    plan: Mapping[str, Any],
    phase: str,
    earlier: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Carry out one phase of a confirmed plan; every item gets its result.

    Args:
        ctx: The host and pinka's names.
        plan: The confirmed plan.
        phase: The phase.
        earlier: The results of the phases before it: uninstall's own
            records stay when one of them failed.

    Returns:
        The results, in the plan's order.
    """
    items = [i for i in plan["items"] if i["phase"] == phase]
    guard = next((i for i in items if i["kind"] == "guard"), None)
    guarding = guard is not None
    guarded: list[str] = []
    problems: list[str] = []
    if guard is not None:
        release_guards(ctx)
        stop_components(ctx)
        guarded, problems = guard_data(ctx, [str(p) for p in guard.get("paths") or []])
    try:
        return apply_items(ctx, items, phase, guarded, problems, earlier=earlier)
    finally:
        if guarding:
            release_guards(ctx)


def guarded_result(it: Item, guarded: Sequence[str], problems: Sequence[str]) -> tuple[str, str]:
    """The guard's own result, and the dependencies' when the guard failed."""
    if it["kind"] == "dependencies":
        return "failed", "not removed: the kept data is not guarded"
    if problems:
        return "failed", "; ".join(problems)
    return "kept", f"read-only while packages went: {', '.join(guarded)}"


def apply_item(
    ctx: Context, it: Item, removed_packages: Mapping[str, tuple[str, str]]
) -> tuple[str, str]:
    """Carry out one item; a failure is the item's result, the rest goes on."""
    if it["kind"] == "keep_copy":
        try:
            return apply_keep_copy(ctx, it)
        except OSError as exc:  # the copy failed: the item says why, nothing else stops
            return "failed", f"{type(exc).__name__}: {exc}"
    if it["action"] == "keep" and it["kind"] not in ACTING_KEEPS:
        return "kept", ""
    if it["kind"] == "package":
        return removed_packages[it["name"]]
    try:
        return APPLIERS[it["kind"]](ctx, it)
    except Exception as exc:  # one item's failure is reported, the rest goes on
        return "failed", f"{type(exc).__name__}: {exc}"


def unfinished(failed: int) -> str:
    """Why uninstall's own records stay: an item before them failed."""
    return (
        f"kept: uninstall did not finish ({failed} item{'' if failed == 1 else 's'} could not be "
        "removed or locked); fix what failed and run uninstall again, which finishes from these "
        "records"
    )


def apply_items(
    ctx: Context,
    items: Sequence[Item],
    phase: str,
    guarded: Sequence[str],
    problems: Sequence[str],
    *,
    earlier: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Carry out a phase's items (the packages phase inside its guard), the records last."""
    packages = [i["name"] for i in items if i["kind"] == "package" and i["action"] == "remove"]
    if problems:
        # Unguarded, a package script could delete kept data: no package goes.
        why = f"not removed: the kept data could not be guarded ({'; '.join(problems)})"
        removed_packages = dict.fromkeys(packages, ("failed", why))
    else:
        removed_packages = remove_packages(ctx, packages) if packages else {}
    unmask_after_removal(ctx, removed_packages)
    failed = sum(1 for r in earlier if r.get("result") == "failed")
    results = []
    for it in items:
        if it["kind"] == "guard" or (it["kind"] == "dependencies" and problems):
            result = result_of(it, *guarded_result(it, guarded, problems))
        elif it["kind"] in RECORDS and failed:
            result = result_of(it, "kept", unfinished(failed))
        else:
            result = result_of(it, *apply_item(ctx, it, removed_packages))
        failed += result["result"] == "failed"
        results.append(result)
    if any(r["result"] in ("removed", "restored") for r in results):
        for argv in EPILOGUES.get(phase, []):
            ctx.host.run(argv)
        if (
            phase == "firewall"
            and ctx.host.has("firewall-cmd")
            and ctx.host.ok(["firewall-cmd", "--state"])
        ):
            ctx.host.run(["firewall-cmd", "--reload"])
    return results


def stop_components(ctx: Context) -> None:
    """Stop the units of the components whose packages go, before their data is guarded."""
    if not ctx.host.has("systemctl"):
        return
    for component, units in sorted(ctx.names["component_units"].items()):
        if ctx.removes(component):
            ctx.host.run(["systemctl", "stop", *units])


def guard_data(ctx: Context, paths: Sequence[str]) -> tuple[list[str], list[str]]:
    """Mount every kept data directory read-only on itself, so no package script can delete it.

    Args:
        ctx: The host.
        paths: The plan's guard paths (computed while Docker still ran).

    Returns:
        The guarded paths, and why a path could not be guarded.
    """
    guarded: list[str] = []
    problems: list[str] = []
    for name in paths:
        if not ctx.host.is_dir(name):
            continue
        real = str(ctx.host.path(name))
        for argv in (["mount", "--bind", real, real], ["mount", "-o", "remount,bind,ro", real]):
            rc, out, err = ctx.host.run(argv)
            if rc != 0:
                problems.append(
                    f"{name} not guarded: {(err.strip() or out.strip() or f'exit {rc}')}"
                )
                if argv[1] != "--bind":
                    ctx.host.run(["umount", real])
                break
        else:
            guarded.append(name)
            write_json(ctx.host, ctx.names["guard_state"], {"guarded": guarded}, 0o600)
    return guarded, problems


def release_guards(ctx: Context) -> None:
    """Take off the read-only guards, also those an interrupted run left."""
    state = read_json(ctx.host, ctx.names["guard_state"])
    for name in reversed((state or {}).get("guarded") or []):
        ctx.host.run(["umount", str(ctx.host.path(name))])
    if ctx.host.exists(ctx.names["guard_state"]):
        ctx.delete(ctx.names["guard_state"])


def unmask_after_removal(ctx: Context, results: Mapping[str, tuple[str, str]]) -> None:
    """Unmask the units a removal without purging masked (Tailscale's package does)."""
    for name, (result, _) in results.items():
        if result != "removed":
            continue
        for unit in (ctx.family.get("masked_on_remove") or {}).get(name, []):
            if unit_state(ctx, unit) == "masked":
                ctx.host.run(["systemctl", "unmask", unit])


def write_json(host: Host, path: str, data: Mapping[str, Any], mode: int) -> None:
    """Write JSON atomically, one key per line (bootstrap finishes the pending item with sed)."""
    real = host.path(path)
    real.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    host.write(path, json.dumps(data, indent=2) + "\n", mode)


def reboot_reasons(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """Why the host needs a reboot after the uninstall (it never reboots itself)."""
    found = []
    for r in items:
        if r["kind"] == "initramfs" and r["result"] == "restored":
            found.append(
                "the initramfs was rebuilt without pinka's nouveau blacklist or NVIDIA driver"
            )
        elif r["kind"] == "mok" and r["result"] == "kept":
            found.append(f"to delete the Machine Owner Key {r['name']} (mokutil --delete)")
        elif (
            r["kind"] == "file"
            and r["name"] == "/etc/wsl.conf"
            and r["result"] in ("removed", "restored")
        ):
            found.append("WSL: /etc/wsl.conf is back; restart the distribution (wsl --terminate)")
    return found


def homes_still_there(
    host: Host, plan: Mapping[str, Any], items: Sequence[Mapping[str, Any]]
) -> list[str]:
    """The kept-home lines of the homes the plan let go that are still there after the run.

    Worded from the account's result: removed, or still there because its
    removal did not happen.
    """
    gone = {
        str(r["name"])
        for r in items
        if r.get("kind") == "account" and r.get("result") in ("removed", "already_gone")
    }
    found = []
    for i in plan["items"]:
        home = str(i.get("home") or "")
        if not (
            i.get("kind") == "account"
            and i.get("exempt_home")
            and home.startswith("/")
            and home != "/"
            and (host.path(home).exists() or host.path(home).is_symlink())
        ):
            continue
        if i["name"] in gone:
            found.append(home_follow_up(host, i))
        else:
            found.append(
                f"The home {home} of {i['name']} stays with the account, whose removal did not "
                "happen (the report says why): uninstall never deletes a home. Look inside it "
                "before you remove it by hand."
            )
    return found


def report_follow_ups(plan: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> list[str]:
    """What the owner does afterwards: what did not finish first, then the plan's follow-ups."""
    found = []
    failed = sum(1 for r in items if r["result"] == "failed")
    if failed:
        found.append(
            f"Uninstall did not finish: {failed} item{'' if failed == 1 else 's'} could not be "
            "removed or locked (the report names each and why). Its records stay in "
            f"{NAMES['config_dir']} and {NAMES['state_dir']}: fix what failed, then run uninstall "
            "again, which finishes from there."
        )
    for r in items:
        if r["kind"] == "lab_root" and str(r["reason"]).startswith(NOT_LOCKED):
            found.append(
                f"The lab's data at {r['name']} is not locked to root "
                f"({str(r['reason'])[len(NOT_LOCKED) :]}): see that no account but root can "
                "reach it. Where its top can be locked, every later uninstall offers to lock it "
                "again until it is root:root 0700 without ACL entries."
            )
    running = [
        str(r["name"])
        for r in items
        if r["kind"] == "account" and r["result"] == "locked" and STILL_RUNNING in str(r["reason"])
    ]
    if running:
        found.append(
            f"Locked, but still running processes of a session opened before the lock: "
            f"{', '.join(running)}. End them (pkill -KILL -u <account>)."
        )
    configured = not_purged(items)
    if configured:
        found.append(
            f"Removed, not purged, so their configuration files stay: {', '.join(configured)}. "
            "The report says why for each; remove what is left by hand once you have checked it."
        )
    return found + list(plan.get("follow_ups") or [])


def build_report(
    params: Mapping[str, Any], plan: Mapping[str, Any], host: Host | None = None
) -> dict[str, Any]:
    """The report: every item of the plan with its result.

    A home the plan expected to go with its account (an exempt service
    account's) that is still there is listed with the kept homes.
    """
    results = [r for r in params.get("results") or [] if isinstance(r, Mapping)]
    done = {(r["phase"], r["kind"], r["name"]) for r in results}
    missing = [
        result_of(i, "failed", "not carried out: the play stopped before it")
        for i in plan["items"]
        if (i["phase"], i["kind"], i["name"]) not in done
    ]
    items = [dict(r) for r in results] + missing
    order = {p: n for n, p in enumerate(PHASES)}
    items.sort(key=lambda r: order.get(r["phase"], len(PHASES)))
    return {
        "schema_version": SCHEMA_VERSION,
        "machine": plan.get("machine", ""),
        "started_at": str(params.get("started_at") or ""),
        "finished_at": utc_now(),
        "record": plan.get("record", ""),
        "purge_data": bool(plan.get("purge_data")),
        "remove_components": list(plan.get("remove_components") or []),
        "repo_commit": str(params.get("repo_commit") or ""),
        "log_file": str(params.get("log_file") or ""),
        "reboot_needed": bool(reboot_reasons(items)),
        "reboot_reasons": reboot_reasons(items),
        "kept_dir": str(plan.get("kept_dir") or ""),
        "backup_access": str(plan.get("backup_access") or ""),
        "follow_ups": report_follow_ups(plan, items)
        + ([] if host is None else homes_still_there(host, plan, items)),
        "items": items,
    }


def run_module(
    params: Mapping[str, Any], *, run: RunCommand, check_mode: bool = False
) -> dict[str, Any]:
    """Do what the module's parameters ask.

    Args:
        params: The module's parameters.
        run: Runs a command, returning ``(rc, stdout, stderr)``.
        check_mode: Ansible's check mode: the plan is computed, nothing is removed or written.

    Returns:
        The module's result.

    Raises:
        ValueError: For a phase that does not exist or a plan file that cannot be read.
    """
    host = Host(run, str(params.get("root") or "/"))
    state = str(params["state"])
    if state == "plan":
        ctx = Context(host, params)
        plan = build_plan(ctx)
        text = plan_text(plan)
        # The text too, for the installer and --json (bootstrap shows plan.txt).
        plan["text"] = text
        if not check_mode:
            write_json(host, str(params["plan_file"]), plan, 0o600)
            host.write(str(params["plan_text"]), text, 0o600)
        return {
            "changed": False,
            "plan": {k: v for k, v in plan.items() if k != "items"},
            "text": text,
        }
    plan = read_json(host, str(params["plan_file"]))
    if not isinstance(plan, dict) or not isinstance(plan.get("items"), list):
        raise ValueError(f"{params['plan_file']} holds no plan")
    if state == "apply":
        phase = str(params.get("phase") or "")
        if phase not in PHASES:
            raise ValueError(f"unknown phase {phase!r}")
        if check_mode:
            return {"changed": False, "results": []}
        ctx = Context(
            host,
            {
                **params,
                "purge_data": plan.get("purge_data", False),
                # Whether /opt/pinka was there before this run: the plan's (the play
                # passes it to the plan only).
                "opt_existed": plan.get("opt_existed", True),
                "remove_components": plan.get("remove_components") or [],
            },
        )
        ctx.keep_for_data = dict(plan.get("keep_for_data") or {})
        ctx.kept_data = list(plan.get("kept_data") or [])
        accounts = [i for i in plan["items"] if i.get("kind") == "account"]
        earlier = [r for r in params.get("results") or [] if isinstance(r, Mapping)]
        # A service account's home may go only once its account went (none before
        # the accounts phase, none whose removal failed).
        gone = {
            str(r.get("name"))
            for r in earlier
            if r.get("kind") == "account" and r.get("result") in ("removed", "already_gone")
        }
        ctx.exempt = {str(i["name"]) for i in accounts if i.get("exempt_home")} & gone
        ctx.plan_homes = [(str(i["name"]), str(i["home"])) for i in accounts if "home" in i]
        ctx.run = str(plan.get("run") or "")
        results = apply_phase(ctx, plan, phase, earlier)
        return {
            "changed": any(
                r["result"] in ("removed", "restored", "locked")
                or (r["kind"] == "lab_root" and LAB_ROOT_LOCKED in r["reason"])
                for r in results
            ),
            "results": results,
        }
    report = build_report(params, plan, host)
    if not check_mode:
        release_guards(Context(host, params))
        write_json(host, str(params["report_file"]), report, 0o600)
    counts: dict[str, int] = {}
    for r in report["items"]:
        counts[r["result"]] = counts.get(r["result"], 0) + 1
    # Never a key "failed": Ansible would take the count for a failed task, and the play
    # would end before bootstrap reads the report and answers with exit code 81.
    return {"changed": not check_mode, "counts": counts}


def main() -> None:  # pragma: no cover - exercised on hosts
    """Run the module."""
    from ansible.module_utils.basic import AnsibleModule  # noqa: PLC0415 - only on the host

    module = AnsibleModule(
        argument_spec={
            "state": {"type": "str", "choices": ["plan", "apply", "report"], "required": True},
            "root": {"type": "path", "default": "/"},
            "machine": {"type": "str", "default": ""},
            "purge_data": {"type": "bool", "default": False},
            "remove_components": {"type": "list", "elements": "str", "default": []},
            "family": {"type": "dict", "default": {}},
            "component_packages": {"type": "dict", "default": {}},
            "component_repos": {"type": "dict", "default": {}},
            "session": {"type": "dict", "default": {}},
            "opt_existed": {"type": "bool", "default": True},
            "plan_file": {"type": "path"},
            "plan_text": {"type": "path"},
            "phase": {"type": "str"},
            "results": {"type": "list", "elements": "dict", "default": []},
            "report_file": {"type": "path"},
            "started_at": {"type": "str", "default": ""},
            "repo_commit": {"type": "str", "default": ""},
            "log_file": {"type": "str", "default": ""},
        },
        supports_check_mode=True,
    )
    # Every command's output is parsed in English; packages are removed without questions.
    module.run_command_environ_update = {
        "LC_ALL": "C",
        "LANG": "C",
        "DEBIAN_FRONTEND": "noninteractive",
    }

    def run(argv: Sequence[str]) -> tuple[int, str, str]:
        # A command the host lacks is an answer (127), not a module failure.
        try:
            rc, out, err = module.run_command(list(argv), handle_exceptions=False)
        except OSError as exc:
            return 127, "", f"{argv[0]}: {exc.strerror or exc}"
        return int(rc), str(out), str(err)

    try:
        result = run_module(module.params, run=run, check_mode=module.check_mode)
    except (OSError, ValueError, KeyError) as exc:
        module.fail_json(msg=f"{type(exc).__name__}: {exc}")
        return
    module.exit_json(**result)


if __name__ == "__main__":
    main()
