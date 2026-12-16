"""One distribution test: a disposable VM from launch to deletion.

The lab is bootstrapped twice (the second run must change nothing) and
checked with ``pinka doctor --smoke``, from a release package of the tested
commit (its pinned collections bundled);
on the ufw and firewalld lanes, what was closed with consent stays closed
after the owner's firewall reloads, while SSH over the tailnet still works;
then the reference platform is deployed in it: its isolation probes, two
benchmark targets on two run networks of the run-network helper, the
training flow with the CPU-only job, a run interrupted by a reboot and
resumed, a second deployment that changes nothing, the replacement by a
renamed copy, and a backup and restore. Last, the uninstall lane: the host's
snapshot before the install must equal the one after the uninstall, apart
from what uninstall keeps on purpose; on the pre-existing variant, Docker
with a workload and a logged-in Tailscale node exist before pinka and stay
as they were through install and uninstall.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import shlex
import socket
import tempfile
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from pinka_platform import contract as contract_mod
from pinka_test_distros import imagestore, isolation, offline, preexisting, refplat, snapshot
from pinka_test_distros import sandbox as sandbox_mod
from pinka_test_distros.incus import Incus, IncusError, Result
from pinka_test_distros.targets import Target

STAGES = (
    "launch",
    "prepare",
    "snapshot",
    "bootstrap",
    "idempotent",
    "smoke",
    "access",
    "platform",
    "isolation",
    "sandbox",
    "images",
    "training",
    "resume",
    "redeploy",
    "replace",
    "restore",
    "uninstall",
)
KEEP = ("never", "failed", "always")
GUEST_REPO = "/root/pinka"
# Bootstrap runs from the unpacked release package; the clone serves the
# reference platform's sources and the guest helper.
GUEST_INFRA = "/root/pokus-infrastructure"
GUEST_PACKAGE = f"{GUEST_INFRA}.tar.gz"
GUEST_VAULT_PASS = "/root/ci-vault-pass"  # noqa: S105 - a path, not a password
GUEST_SECRETS = "/root/ci-secrets.env"
# Arguments longer than this are shortened in the stage logs (the probe's source).
SHOWN_ARGUMENT = 200
# Problems named in a stage's error; the stage's files hold all of them.
SHOWN_PROBLEMS = 5
STATE_FILE = "/etc/pinka/bootstrap-state.json"
PROFILE_FILE = "/etc/pinka/host-profile.json"
BOOTSTRAP_TIMEOUT = 4 * 3600.0
UNINSTALL_TIMEOUT = 3600.0
UNINSTALL_REPORTS = "/var/log/pinka-uninstall"
# What bootstrap --uninstall logs when nothing of pinka's is left
# (bootstrap/lib/stages.sh, uninstall_flow).
NOTHING_LEFT = "nothing of pinka's is left to remove or lock on this host; nothing was removed"
# The kept data the uninstall lane marks before it uninstalls and finds again
# afterwards: a package script or a removal that took one
# fails the lane. Docker's data root is the one docker info names.
KEPT_DATA = ("/srv/pinka", "/var/lib/containerd", "/var/lib/incus", "/var/lib/tailscale")
KEPT_MARK = ".pinka-uninstall-lane"
# The backups open with the key uninstall kept (restic, as root).
KEPT_BACKUP = (
    "k=/var/lib/pinka-kept/backup; RESTIC_REPOSITORY_FILE=$k/secrets/repository"
    " RESTIC_PASSWORD_FILE=$k/secrets/password $k/restic --no-cache snapshots --json"
    " | grep -q '\"id\"'"
)


def mark_kept_data(stamp: str) -> str:
    """The script that marks every kept data directory there is and prints each one."""
    return (
        "root=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true);"
        f' for d in {" ".join(KEPT_DATA)} $root; do test -d "$d" || continue;'
        f' echo {stamp} >"$d/{KEPT_MARK}" && echo "$d"; done'
    )


def check_kept_data(marked: Sequence[str], stamp: str) -> str:
    """The script that fails, naming them, when marked directories lost their mark."""
    return (
        f"lost=; for d in {' '.join(marked)}; do"
        f' test "$(cat "$d/{KEPT_MARK}" 2>/dev/null)" = {stamp} || lost="$lost $d"; done;'
        ' test -z "$lost" || { echo "lost:$lost" >&2; exit 1; }'
    )


# Without --purge-data uninstall keeps the accounts and groups that own the
# lab's data, the accounts locked, and notes them; it locks the lab root to
# root as an extra defense. The lane reads the note after the uninstall,
# checks every noted account's lock and the lab root's, and that
# PostgreSQL's kept account reads nothing below the lab root, not even the
# database's own files.
KEPT_NOTE = "/var/lib/pinka/kept-accounts.json"
LOCKED_TOP = "/srv/pinka"
PROBE_ACCOUNT = "pinka-postgres"


def kept_note(text: str) -> dict[str, Any]:
    """The note of the kept accounts, checked for what the lane reads from it.

    Raises:
        StageError: The note is not JSON, lacks the lock, or names no
            account of PostgreSQL's with its IDs.
    """
    try:
        note = json.loads(text)
    except ValueError as exc:
        raise StageError(f"the note of the kept accounts is not JSON: {exc}") from exc
    lock = note.get("lock") if isinstance(note, dict) else None
    accounts = note.get("accounts") if isinstance(note, dict) else None
    if not isinstance(lock, dict) or not isinstance(accounts, list):
        raise StageError("the note of the kept accounts has no lock or no accounts")
    if not any(
        isinstance(a, dict)
        and a.get("name") == PROBE_ACCOUNT
        and str(a.get("uid")).isdigit()
        and str(a.get("gid")).isdigit()
        for a in accounts
    ):
        raise StageError(f"the note of the kept accounts names no {PROBE_ACCOUNT} with its IDs")
    return dict(note)


def check_kept_locked(note: Mapping[str, Any]) -> str:
    """The script that fails unless the kept accounts and the lab root are locked.

    Args:
        note: The note of the kept accounts (:func:`kept_note`).

    Returns:
        The script: every noted account has its UID and the lock's shell,
        its password locked and the lock's expiry; the lab root is
        root:root 0700 without ACL entries; the lane's mark and a file of
        the database (owned by PostgreSQL's account) are refused to a
        process with that account's UID and GID only, with "Permission
        denied" (any other failure fails the check too).
    """
    shell, expire = str(note["lock"]["shell"]), str(note["lock"]["expire"])
    probe = next(a for a in note["accounts"] if a["name"] == PROBE_ACCOUNT)
    uid, gid = str(probe["uid"]), str(probe["gid"])
    top = LOCKED_TOP
    accounts = "".join(
        f" n={shlex.quote(str(a['name']))};"
        f' got=$(getent passwd "$n" | cut -d: -f3,7);'
        f' test "$got" = {shlex.quote(f"{a['uid']}:{shell}")}'
        ' || { echo "$n is $got" >&2; exit 1; };'
        ' got=$(getent shadow "$n" | cut -d: -f2,8);'
        f' case $got in "!"*{shlex.quote(f":{expire}")}) ;;'
        ' *) echo "$n is not locked" >&2; exit 1;; esac;'
        for a in note["accounts"]
    )
    return (
        f"{accounts.strip()}"
        f" test -d {top} || {{ echo 'no {top}' >&2; exit 1; }};"
        f' got=$(stat -c "%u:%g %a" {top}); test "$got" = "0:0 700"'
        f' || {{ echo "{top} is $got, not 0:0 700" >&2; exit 1; }};'
        f" ! ls -ld {top} | cut -c11 | grep -q +"
        f' || {{ echo "{top} still has ACL entries" >&2; exit 1; }};'
        " command -v setpriv >/dev/null || { echo 'no setpriv' >&2; exit 1; };"
        f" db=$(find {top}/state/postgres -type f -uid {uid} -print -quit);"
        f' test -n "$db" || {{ echo "no file of UID {uid} in {top}/state/postgres" >&2; exit 1; }};'
        f' for f in {top}/{KEPT_MARK} "$db"; do'
        f' out=$(setpriv --reuid={uid} --regid={gid} --clear-groups cat "$f" 2>&1 >/dev/null);'
        ' case $out in *"Permission denied"*) ;;'
        f' *) echo "UID {uid} on $f: ${{out:-read it}}" >&2; exit 1;; esac; done'
    )


RECAP_RE = re.compile(r"^\S+\s*:\s*ok=\d+\s+changed=(\d+)\s+unreachable=\d+\s+failed=\d+", re.M)
# The harness's own package commands, before bootstrap (variants only).
INSTALL = {
    "debian": "DEBIAN_FRONTEND=noninteractive apt-get update -q"
    " && DEBIAN_FRONTEND=noninteractive apt-get install -y -q {pkg}",
    "redhat": "dnf install -y {pkg}",
    "suse": "zypper --non-interactive install {pkg}",
    "archlinux": "pacman -Syu --noconfirm {pkg}",
}
ENABLE = {
    "firewalld": "systemctl enable --now firewalld",
    "ufw": "ufw --force enable && systemctl enable ufw",
}
DISABLE_MANAGERS = (
    "for unit in firewalld ufw; do"
    ' if systemctl is-active --quiet "$unit"; then systemctl disable --now "$unit"; fi; done'
)
# The ufw and firewalld lanes: two services of the
# machine's owner listen before the install, the owner's firewall admits
# both, and the answers close the first with consent.
ACCESS_FIREWALLS = ("ufw", "firewalld")
CLOSED_PORT, KEPT_PORT = 8080, 8081
OWNER_SERVICES = (
    f"mkdir -p /srv/example-web && for port in {CLOSED_PORT} {KEPT_PORT}; do"
    " printf '[Unit]\\nDescription=A service of the owner (test-distros)\\n[Service]\\n"
    "ExecStart=/usr/bin/python3 -m http.server %s --bind 0.0.0.0 --directory /srv/example-web\\n"
    '[Install]\\nWantedBy=multi-user.target\\n\' "$port"'
    " > /etc/systemd/system/example-web-$port.service; done"
    " && systemctl daemon-reload"
    f" && systemctl enable --now example-web-{CLOSED_PORT}.service example-web-{KEPT_PORT}.service"
)
OWNER_RULES = {
    "ufw": f"ufw allow {CLOSED_PORT}/tcp && ufw allow {KEPT_PORT}/tcp",
    "firewalld": f"firewall-cmd --permanent --add-port={CLOSED_PORT}/tcp"
    f" --add-port={KEPT_PORT}/tcp && firewall-cmd --reload",
}
RELOAD = {"ufw": "ufw reload", "firewalld": "firewall-cmd --reload"}
# The VM's address on its network, as the harness host reaches it.
LAN_ADDRESS = "ip -4 -o route get 192.0.2.1 | sed -n 's/.* src \\([0-9.]*\\).*/\\1/p'"
# A second Tailscale node inside the VM, in userspace networking: SSH from it
# reaches the VM's own node over tailscale0, never over loopback.
TAILNET_CLIENT = "/run/pinka-test-tailnet-client"
TAILNET_CLIENT_UNIT = "pinka-test-tailnet-client"
# Its SOCKS5 proxy on the VM's loopback: HTTP over the tailnet to the
# owner's services, which must answer on tcp/8081 and not on tcp/8080.
TAILNET_SOCKS = "localhost:1055"
CONNECT_TIMEOUT = 5.0


def tailnet_http(port: int) -> str:
    """An HTTP request over the tailnet to one of the owner's services on the VM.

    Args:
        port: The service's port.

    Returns:
        A shell command that succeeds only when the service answers.
    """
    return (
        f"curl -sS -o /dev/null --max-time 15 --socks5-hostname {TAILNET_SOCKS}"
        f' "http://$(tailscale ip -4):{port}/"'
    )


def tcp_reachable(address: str, port: int) -> bool:
    """Whether a TCP connection from the harness host to ``address:port`` opens.

    Args:
        address: IPv4 address.
        port: Port.

    Returns:
        True when the connection opens within the timeout.
    """
    try:
        with socket.create_connection((address, port), timeout=CONNECT_TIMEOUT):
            return True
    except OSError:
        return False


class StageError(RuntimeError):
    """A stage failed; the message says why."""


@dataclass
class Settings:
    """What every test of one harness run shares.

    Attributes:
        repo_tar: Tar archive of a clone of the repository at ``commit``.
        package: The release package of ``commit`` (``make release-package``).
        answers: The CI answers template (``tests/answers/ci.yml``).
        commit: Tested commit.
        out_dir: Directory for this run's logs.
        secrets_env: Local 0600 file with ``PINKA_SECRET_*`` lines for the VM.
        profile: Incus profile with network and root disk.
        keep: Keep VMs ``never``, on ``failed`` tests, or ``always``.
        keep_running: Leave kept VMs running; by default they are stopped, so
            that only one test VM runs at a time.
        now: Clock (UTC).
        token: Short random suffix of VM names.
        reachable: Whether the harness host opens a TCP connection to an
            address and port of a VM.
        arch: The VM host's architecture (``platform.machine()``), the VMs' too.
    """

    repo_tar: Path
    package: Path
    answers: Path
    commit: str
    out_dir: Path
    secrets_env: Path
    profile: str = "default"
    keep: str = "failed"
    keep_running: bool = False
    now: Callable[[], dt.datetime] = field(default=lambda: dt.datetime.now(dt.UTC))
    token: Callable[[], str] = field(default=lambda: secrets.token_hex(3))
    reachable: Callable[[str, int], bool] = field(default=tcp_reachable)
    arch: str = "x86_64"


def changed_tasks(log: str) -> int | None:
    """Sum of ``changed=`` over the PLAY RECAP lines of a bootstrap log.

    Args:
        log: The log.

    Returns:
        The count, or None if the log has no recap.
    """
    counts = [int(c) for c in RECAP_RE.findall(log)] if "PLAY RECAP" in log else []
    return sum(counts) if counts else None


def render_answers(template: Path, machine: str, changes: Mapping[str, Any] | None = None) -> str:
    """The CI answers with this VM's machine name and a stage's changes.

    Args:
        template: ``tests/answers/ci.yml``.
        machine: VM name.
        changes: Top-level answers that replace the template's (the platform
            sections, the mode, the snapshot to restore).

    Returns:
        YAML text.
    """
    data: dict[str, Any] = yaml.safe_load(template.read_text(encoding="utf-8"))
    data.setdefault("machine", {})["name"] = machine
    data.update(changes or {})
    header = f"# Generated by make test-distros from {template.name} for {machine}.\n"
    return header + yaml.safe_dump(data, sort_keys=False)


class Test:
    """One target's test."""

    def __init__(
        self, target: Target, incus: Incus, settings: Settings, tier: str = "supported"
    ) -> None:
        """Prepare a test.

        Args:
            target: The target.
            incus: Incus client.
            settings: Shared settings.
            tier: The target's tier on this VM host; on ``experimental`` every
                bootstrap gets ``--accept-experimental`` (the operator consented).
        """
        self.target = target
        self.tier = tier
        self.incus = incus
        self.settings = settings
        self.name = f"{target.vm_name_stem}-{settings.token()}"
        self.dir = settings.out_dir / target.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.fingerprint = ""
        self.changed: int | None = None
        self.created = False
        self.kept = False
        self.contract = contract_mod.load()
        # The answers' platform sections of the platform deployed last.
        self.platform_answers: dict[str, Any] = {}
        # The host's snapshot before the install (the uninstall lane).
        self.before: dict[str, list[str]] = {}
        self.sysctl = snapshot.sysctl_keys()

    def _sh(self, stage: str, script: str, *, timeout: float = 1800) -> Result:
        result = self.incus.exec(self.name, ["bash", "-c", script], timeout=timeout)
        with (self.dir / f"{stage}.out").open("a", encoding="utf-8") as log:
            log.write(f"$ {script}\n[exit {result.returncode}]\n{result.stdout}{result.stderr}\n")
        return result

    def _run(self, stage: str, argv: list[str], *, timeout: float = 1800) -> Result:
        """Run a command without a shell; long arguments are shortened in the log."""
        result = self.incus.exec(self.name, argv, timeout=timeout)
        shown = " ".join(a if len(a) <= SHOWN_ARGUMENT else a[:60] + "..." for a in argv)
        with (self.dir / f"{stage}.out").open("a", encoding="utf-8") as log:
            log.write(f"$ {shown}\n[exit {result.returncode}]\n{result.stdout}{result.stderr}\n")
        return result

    def _answer(
        self, stage: str, argv: list[str], what: str, *, timeout: float = 1800
    ) -> dict[str, Any]:
        """A command's JSON answer, which must say ``ok``."""
        result = self._run(stage, argv, timeout=timeout)
        try:
            answer = refplat.last_json(result.stdout)
        except ValueError:
            answer = {}
        if not result.ok or answer.get("ok") is not True:
            reason = answer.get("error") or (result.stderr or result.stdout).strip()[-300:]
            raise StageError(f"{what} failed (exit {result.returncode}): {reason}")
        return answer

    def _require(self, stage: str, script: str, what: str, *, timeout: float = 1800) -> Result:
        result = self._sh(stage, script, timeout=timeout)
        if not result.ok:
            tail = (result.stderr or result.stdout).strip().splitlines()[-1:] or [""]
            raise StageError(f"{what} failed (exit {result.returncode}): {tail[0]}")
        return result

    # --- stages ---------------------------------------------------------------------------

    def launch(self) -> None:
        """Launch the VM and wait for it."""
        t = self.target
        self.incus.launch(
            self.name,
            t.image_ref,
            profile=self.settings.profile,
            cpus=t.cpus,
            memory=t.memory,
            disk=t.disk,
        )
        self.created = True
        self.fingerprint = self.incus.base_image(self.name)
        self.incus.wait_ready(self.name)

    def prepare(self) -> None:
        """Establish the variant and copy the repository, answers and secrets in."""
        t = self.target
        if t.firewall == "nftables":
            self._require("prepare", DISABLE_MANAGERS, "disabling firewalld and ufw")
        else:
            install = INSTALL[t.family].format(pkg=t.firewall)
            self._require("prepare", install, f"installing {t.firewall}")
            self._require("prepare", ENABLE[t.firewall], f"enabling {t.firewall}")
            self._require("prepare", OWNER_SERVICES, "starting the owner's services")
            self._require(
                "prepare", OWNER_RULES[t.firewall], "admitting them in the owner's firewall"
            )
        self._enforce_selinux("prepare")
        self.incus.push(self.name, self.settings.repo_tar, "/root/pinka.tar")
        self._require(
            "prepare",
            f"tar -xf /root/pinka.tar -C /root && test -d {GUEST_REPO}/.git",
            "unpacking the repository",
        )
        self.incus.push(self.name, self.settings.package, GUEST_PACKAGE)
        self._require(
            "prepare",
            f"mkdir -p {GUEST_INFRA} && tar -xzf {GUEST_PACKAGE} -C {GUEST_INFRA}"
            f" --strip-components=1 && test -f {GUEST_INFRA}/release/RELEASE.json",
            "unpacking the release package",
        )
        with tempfile.TemporaryDirectory() as tmp:
            answers = Path(tmp, "answers.yml")
            answers.write_text(self._render(), encoding="utf-8")
            self.incus.push(self.name, answers, self._answers_path(), mode="0644")
            vault = Path(tmp, "vault-pass")
            vault.write_text(secrets.token_urlsafe(32) + "\n", encoding="utf-8")
            self.incus.push(self.name, vault, GUEST_VAULT_PASS)
        self.incus.push(self.name, self.settings.secrets_env, GUEST_SECRETS)
        self._require(
            "prepare",
            "ssh-keygen -q -t ed25519 -N '' -C researcher1 -f /root/ci-researcher"
            f" && install -D -m 0644 /root/ci-researcher.pub {GUEST_INFRA}/users/researcher1.pub",
            "creating the test researcher's key",
        )
        self._preexisting_setup()

    def _enforce_selinux(self, stage: str) -> None:
        """SELinux in enforcing mode on the SELinux lanes (again after a reboot)."""
        if self.target.selinux != "enforcing":
            return
        mode = self._sh(stage, "getenforce").stdout.strip()
        if mode != "Enforcing":
            self._require(
                stage,
                'setenforce 1 && test "$(getenforce)" = Enforcing',
                f"switching SELinux from {mode or 'unknown'} to enforcing",
            )

    def _preexisting_setup(self) -> None:
        """The variant's components, set up as their owner would have."""
        t = self.target
        install = INSTALL[t.family]
        if "docker" in t.preexisting:
            self._require("prepare", preexisting.docker_script(install), "Docker and the workload")
        if "tailscale" in t.preexisting:
            codename = self._require(
                "prepare", preexisting.CODENAME, "reading the release's codename"
            ).stdout.strip()
            pins = preexisting.tailscale_pins(t.os_id, t.version_id or "", codename)
            tags = sorted({preexisting.lab_tag(), preexisting.OWNER_TAG})
            script = preexisting.tailscale_script(
                install, pins, f"{self.name}-owner", tags, GUEST_SECRETS
            )
            self._require("prepare", script, "Tailscale, logged in as the owner's node")

    def _fixed(self) -> list[str]:
        """The pre-existing components' packages, whose versions must not change."""
        return [p for c in self.target.preexisting for p in preexisting.PACKAGES[c]]

    def _answers_path(self) -> str:
        return f"{GUEST_INFRA}/installer-answers/{self.name}.yml"

    @property
    def closes_listeners(self) -> bool:
        """Whether this lane closes a pre-existing listener with consent (ufw, firewalld)."""
        return self.target.firewall in ACCESS_FIREWALLS

    def _render(self, changes: Mapping[str, Any] | None = None) -> str:
        """The CI answers for this VM, with a stage's changes and the lane's consent."""
        changes = dict(changes or {})
        if self.closes_listeners:
            template = yaml.safe_load(self.settings.answers.read_text(encoding="utf-8"))
            changes["remote_access"] = {
                **(template.get("remote_access") or {}),
                "close_listeners": [f"tcp/{CLOSED_PORT}"],
            }
        return render_answers(self.settings.answers, self.name, changes)

    def _reboot(self, stage: str) -> None:
        """Reboot the VM and wait until boot has finished."""
        self.incus.restart(self.name)
        self.incus.wait_ready(self.name)
        self._enforce_selinux(stage)
        self._sh(stage, snapshot.SETTLE, timeout=600)

    def _snapshot(self, stage: str, name: str) -> dict[str, list[str]]:
        """The host's snapshot, kept as ``snapshot-<name>.txt`` in the results."""
        result = self._require(stage, snapshot.script(self.sysctl), f"the {name} snapshot")
        (self.dir / f"snapshot-{name}.txt").write_text(result.stdout, encoding="utf-8")
        return snapshot.parse(result.stdout)

    def _address(self, stage: str) -> str:
        """The VM's address on its network."""
        address = self._require(stage, LAN_ADDRESS, "finding the VM's address").stdout.strip()
        if not address:
            raise StageError("the VM has no address on its network")
        return address

    def _workload_problems(self, stage: str) -> list[str]:
        """What the workload cannot reach, or what cannot reach it."""
        port = preexisting.WORKLOAD_PORT
        problems = []
        if not self._sh(stage, preexisting.workload_answers()).ok:
            problems.append(f"the workload does not answer on tcp/{port} in the VM")
        if not self.settings.reachable(self._address(stage), port):
            problems.append(f"the workload's tcp/{port} is not reachable from the harness host")
        if not self._sh(stage, preexisting.workload_egress()).ok:
            host, out = preexisting.EGRESS
            problems.append(f"the workload does not reach {host}:{out}")
        return problems

    def _preexisting_unchanged(self, stage: str, when: str) -> None:
        """The pre-existing components are as they were before the install.

        The Tailscale node keeps its identity, state and preferences (the
        snapshot's ``tailscale`` section), the components' packages keep
        their versions, and the workload keeps its connectivity.
        """
        t = self.target
        problems = []
        if "tailscale" in t.preexisting:
            now = self._sh(stage, snapshot.section_script("tailscale")).stdout.splitlines()
            changed = snapshot.section_differences("tailscale", self.before["tailscale"], now)
            if changed:
                problems.append(f"the Tailscale node changed: {', '.join(changed)}")
        if fixed := self._fixed():
            was = snapshot.versions(self.before["packages"])
            now_versions = snapshot.versions(
                self._sh(stage, preexisting.versions_script(fixed)).stdout.splitlines()
            )
            problems += [
                f"{p} {was.get(p)} -> {now_versions.get(p)}"
                for p in fixed
                if was.get(p) != now_versions.get(p)
            ]
        if "docker" in t.preexisting:
            problems += self._workload_problems(stage)
        if problems:
            raise StageError(f"{when}: {'; '.join(problems)}")

    def snapshot(self) -> None:
        """After a reboot, the host as it is before the install (the uninstall lane).

        On the pre-existing variant, the node must be running and the
        workload reachable: the baseline the later stages compare with.
        """
        self._reboot("snapshot")
        self.before = self._snapshot("snapshot", "before")
        if "tailscale" in self.target.preexisting:
            state = [line for line in self.before["tailscale"] if line.startswith("state ")]
            if state != ["state Running"]:
                raise StageError(f"the owner's Tailscale node is not running: {state}")
        if "docker" in self.target.preexisting:
            problems = self._workload_problems("snapshot")
            if problems:
                raise StageError(f"before the install: {'; '.join(problems)}")

    def _bootstrap(self, stage: str, options: str) -> int:
        script = (
            f"set -a; . {GUEST_SECRETS}; set +a; cd {GUEST_INFRA} && "
            f"./bootstrap/bootstrap.sh --non-interactive --vault-password-file {GUEST_VAULT_PASS} "
            + options
            + (" --accept-experimental" if self.consents else "")
        )
        result = self._sh(stage, script, timeout=BOOTSTRAP_TIMEOUT)
        state_file = self.dir / f"{stage}-state.json"
        if not self.incus.pull(self.name, STATE_FILE, state_file):
            raise StageError(f"bootstrap wrote no state file (exit {result.returncode})")
        state = json.loads(state_file.read_text(encoding="utf-8"))
        log_file = str(state.get("log_file") or "")
        if log_file:
            self.incus.pull(self.name, log_file, self.dir / f"{stage}.log")
        # 1: finished, doctor warned (no backup has run yet on a fresh lab).
        if result.returncode not in (0, 1):
            raise StageError(
                f"bootstrap ended with {state.get('result')} (exit {result.returncode})"
                f" in stage {state.get('stage')}"
            )
        return result.returncode

    @property
    def consents(self) -> bool:
        """Whether this test consents to an experimental tier (only on one)."""
        return self.tier == "experimental"

    def bootstrap(self) -> None:
        """First bootstrap from the answers; the host profile must show the variant."""
        self._bootstrap(
            "bootstrap",
            f"--answers {self._answers_path()} --accept-degraded",
        )
        state = json.loads((self.dir / "bootstrap-state.json").read_text(encoding="utf-8"))
        if state.get("infra_source") != "package":
            raise StageError(f"bootstrap ran from {state.get('infra_source')}, not the package")
        profile = self.dir / "host-profile.json"
        if not self.incus.pull(self.name, PROFILE_FILE, profile):
            raise StageError("no host profile after bootstrap")
        backend = (json.loads(profile.read_text(encoding="utf-8")).get("firewall") or {}).get(
            "backend"
        )
        if backend != self.target.firewall:
            raise StageError(f"firewall backend {backend}, expected {self.target.firewall}")

    def _changed(self, stage: str) -> int:
        """Bootstrap again with the machine's host_vars; the count of changed tasks."""
        self._bootstrap(stage, f"--machine {self.name}")
        log = self.dir / f"{stage}.log"
        text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        changed = changed_tasks(text)
        if changed is None:
            raise StageError(f"the {stage} run's log has no PLAY RECAP")
        return changed

    def idempotent(self) -> None:
        """A second bootstrap must change nothing."""
        self.changed = self._changed("idempotent")
        if self.changed:
            raise StageError(f"the second run changed {self.changed} task(s)")

    def smoke(self) -> None:
        """Back up once, then ``pinka doctor --smoke`` must exit 0."""
        self._require("smoke", "pinka backup now", "the first backup", timeout=3600)
        self._require("smoke", "pinka doctor --smoke", "pinka doctor --smoke", timeout=3600)

    def access(self) -> None:
        """What existed before the install is still there and reachable.

        On the pre-existing variant: the Tailscale node, the
        components' versions and the workload's connectivity are unchanged.
        On the ufw and firewalld lanes, before and after ``ufw reload``
        or ``firewall-cmd --reload``: the access guard drops new connections
        to the closed listener; the harness host reaches the kept one and
        not the closed one, and so does a second node over the tailnet; and
        SSH over the tailnet still works.
        """
        if self.target.preexisting:
            self._preexisting_unchanged("access", "after the install")
        if not self.closes_listeners:
            return
        address = self._address("access")
        self._access_holds(address, "after the install")
        self._require("access", RELOAD[self.target.firewall], f"reloading {self.target.firewall}")
        self._access_holds(address, f"after {RELOAD[self.target.firewall]}")

    def _access_holds(self, address: str, when: str) -> None:
        guard = self._sh("access", "nft list table inet pinka_access_guard")
        if not guard.ok or f"tcp dport {CLOSED_PORT} drop" not in guard.stdout:
            raise StageError(f"{when}: the access guard does not drop tcp/{CLOSED_PORT}")
        if not self.settings.reachable(address, KEPT_PORT):
            raise StageError(f"{when}: the kept listener tcp/{KEPT_PORT} is not reachable")
        if self.settings.reachable(address, CLOSED_PORT):
            raise StageError(f"{when}: the closed listener tcp/{CLOSED_PORT} is reachable")
        self._over_the_tailnet(when)

    def _over_the_tailnet(self, when: str) -> None:
        """From a second tailnet node inside the VM: SSH works, tcp/8080 is closed, tcp/8081 not."""
        sock = f"{TAILNET_CLIENT}/tailscaled.sock"
        start = (
            f"set -a; . {GUEST_SECRETS}; set +a; mkdir -p {TAILNET_CLIENT}"
            f' && systemd-run --unit={TAILNET_CLIENT_UNIT} --collect "$(command -v tailscaled)"'
            f" --tun=userspace-networking --socket={sock} --statedir={TAILNET_CLIENT} --port=0"
            f" --socks5-server={TAILNET_SOCKS}"
            f" && for i in $(seq 30); do test -S {sock} && break; sleep 1; done"
            f' && tailscale --socket={sock} up --auth-key="$PINKA_SECRET_TAILSCALE_AUTHKEY"'
            f" --hostname={self.name}-client --accept-dns=false --timeout=120s"
        )
        login = (
            "ssh -i /root/ci-researcher -o BatchMode=yes -o StrictHostKeyChecking=no"
            " -o UserKnownHostsFile=/dev/null -o ConnectTimeout=30"
            f' -o ProxyCommand="tailscale --socket={sock} nc %h %p"'
            ' researcher1@"$(tailscale ip -4)" true'
        )
        try:
            self._require("access", start, f"{when}: starting the tailnet client")
            self._require("access", login, f"{when}: SSH over the tailnet")
            if not self._sh("access", tailnet_http(KEPT_PORT)).ok:
                raise StageError(
                    f"{when}: the kept listener tcp/{KEPT_PORT} is not reachable over the tailnet"
                )
            if self._sh("access", tailnet_http(CLOSED_PORT)).ok:
                raise StageError(
                    f"{when}: the closed listener tcp/{CLOSED_PORT} is reachable over the tailnet"
                )
        finally:
            self._sh(
                "access",
                f"tailscale --socket={sock} logout; systemctl stop {TAILNET_CLIENT_UNIT}; true",
            )

    # --- the reference platform -------------------------------------------------------------

    def _apply(self, stage: str, changes: Mapping[str, Any], options: str = "") -> None:
        """Bootstrap from the CI answers with a stage's changes (the installer's replay).

        The answers are kept as ``<stage>-answers.yml`` in the results.
        """
        text = self._render(changes)
        (self.dir / f"{stage}-answers.yml").write_text(text, encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            answers = Path(tmp, "answers.yml")
            answers.write_text(text, encoding="utf-8")
            self.incus.push(self.name, answers, self._answers_path(), mode="0644")
        self._bootstrap(stage, " ".join([f"--answers {self._answers_path()}", options]).strip())

    def _deployed(self, stage: str, name: str) -> None:
        """The active platform is ``name`` and its controller answers with its database."""
        active = self.dir / f"{stage}-active.json"
        if not self.incus.pull(self.name, refplat.ACTIVE, active):
            raise StageError("no active platform after the deployment")
        found = json.loads(active.read_text(encoding="utf-8")).get("name")
        if found != name:
            raise StageError(f"the active platform is {found}, expected {name}")
        status = self._answer(stage, [refplat.CLI, "status"], "refplat status")
        if status.get("database") != "ok":
            raise StageError(
                f"the controller does not reach its database: {status.get('database')}"
            )

    def _agent_report(self, stage: str) -> None:
        """The agent's own probe (untrusted-agent) must reach nothing."""
        report = self._answer(
            stage, refplat.guest("wait-report", "--timeout", "600"), "the agent's probe report"
        )
        problems = isolation.agent_problems(report)
        if problems:
            raise StageError("; ".join(problems))

    def _standin(self, stage: str) -> None:
        """The inference API's stand-in on the vLLM port (the VMs have no GPU)."""
        lab_file = self.dir / "lab.json"
        if not self.incus.pull(self.name, refplat.LAB, lab_file):
            raise StageError("no /etc/pinka/lab.json after the bootstrap")
        port = refplat.vllm_port(json.loads(lab_file.read_text(encoding="utf-8")))
        self._require(stage, refplat.standin_script(port), "the inference stand-in")

    def platform(self) -> None:
        """Deploy the reference platform from the VM's clone; it must be healthy.

        The platform requires ``inference``, so the stand-in serves the
        inference API first; the broker must then get its model list.
        """
        self._standin("platform")
        repo = f"file://{refplat.GUEST_REPO}"
        commit = self.settings.commit
        self.platform_answers = refplat.platform_answers(
            refplat.source(repo, commit, refplat.RELEASE_PATH),
            {"cases": refplat.source(repo, commit, refplat.CASES_PATH)},
        )
        self._apply("platform", {"mode": "modify", **self.platform_answers})
        self._deployed("platform", refplat.manifest()["name"])
        self._require("platform", "pinka doctor --smoke", "pinka doctor --smoke", timeout=3600)
        models = self._answer("platform", [refplat.CLI, "infer"], "refplat infer").get("models")
        if models != [refplat.STANDIN_MODEL]:
            raise StageError(f"the broker did not get the inference API's models: {models}")

    def isolation(self) -> None:
        """The agent's probe reaches nothing; each loopback-capable profile reaches what it may."""
        self._agent_report("isolation")
        endpoints_file = self.dir / "endpoints.toml"
        if not self.incus.pull(self.name, refplat.ENDPOINTS, endpoints_file):
            raise StageError("no endpoints.toml after the deployment")
        endpoints = tomllib.loads(endpoints_file.read_text(encoding="utf-8"))
        ports = {k: int(v) for k, v in endpoints["ports"].items()}
        self._standin("isolation")
        control = self._sh("isolation", isolation.ENGINE_CONTROL)
        problems = [
            f"control: {path.replace('|', ' or ')} is not a socket on the VM, so the probes'"
            " check of it shows nothing"
            for path in control.stdout.split()
        ]
        if not control.ok:
            problems.append(
                f"control: the check of the engine sockets failed (exit {control.returncode})"
            )
        reports = []
        for probe in isolation.plan(refplat.manifest(), self.contract, ports):
            create, remove = isolation.account_script(probe)
            if probe.temporary:
                self._require("isolation", create, f"the account of the {probe.profile} probe")
            try:
                unit = f"pinka-test-probe-{probe.profile}"
                argv = isolation.command(probe, str(endpoints["platform"]), unit)
                result = self._run("isolation", argv, timeout=600)
            finally:
                if probe.temporary:
                    self._sh("isolation", remove)
            try:
                report = refplat.last_json(result.stdout)
            except ValueError:
                problems.append(f"{probe.profile}: no report (exit {result.returncode})")
                continue
            reports.append(report)
            problems += isolation.compare(probe, report)
        text = json.dumps(reports, indent=2, sort_keys=True)
        (self.dir / "isolation.json").write_text(text + "\n", encoding="utf-8")
        if problems:
            shown = "; ".join(problems[:SHOWN_PROBLEMS])
            extra = len(problems) - SHOWN_PROBLEMS
            more = f" and {extra} more" if extra > 0 else ""
            raise StageError(shown + more)

    def sandbox(self) -> None:
        """Two targets on two run networks reach only their bridge's DNS and their own listener."""
        try:
            remote, image = sandbox_mod.base_image(self.settings.arch)
        except sandbox_mod.SandboxError as exc:
            raise StageError(str(exc)) from exc
        argv = refplat.guest(
            "sandbox", "--image", image, "--remote", remote, "--internet", sandbox_mod.INTERNET
        )
        kept: dict[str, Any] = {}
        try:
            kept = self._answer(
                "sandbox", argv, "the sandbox check", timeout=sandbox_mod.STAGE_TIMEOUT
            )
        except StageError as exc:
            kept = {"error": str(exc)}
            raise
        finally:
            text = json.dumps(kept, indent=2, sort_keys=True)
            (self.dir / "sandbox.json").write_text(text + "\n", encoding="utf-8")
        problems = sandbox_mod.compare(kept)
        if problems:
            shown = "; ".join(problems[:SHOWN_PROBLEMS])
            extra = len(problems) - SHOWN_PROBLEMS
            more = f" and {extra} more" if extra > 0 else ""
            raise StageError(shown + more)

    def images(self) -> None:
        """The image store and the offline build profile, as a platform uses them.

        A client restricted like a platform service creates in the image
        store, never changes it: for each set of projects a profile's
        certificate is restricted to, and each of its projects
        (pinka_test_distros.imagestore). Then an instance launched in
        ``build`` with only the build-offline profile starts with nothing but
        ``lo`` (pinka_test_distros.offline).
        """
        problems: list[str] = []
        reports: list[dict[str, Any]] = []
        try:
            for projects, project in imagestore.runs(self.contract):
                problems += self._image_store(projects, project, reports)
        finally:
            text = json.dumps(reports, indent=2, sort_keys=True)
            (self.dir / "images.json").write_text(text + "\n", encoding="utf-8")
        try:
            problems += self._build_offline()
        except StageError as exc:
            problems.append(f"build-offline: {exc}")
        if problems:
            shown = "; ".join(problems[:SHOWN_PROBLEMS])
            extra = len(problems) - SHOWN_PROBLEMS
            more = f" and {extra} more" if extra > 0 else ""
            raise StageError(shown + more)

    def _build_offline(self) -> list[str]:
        """The guest helper's offline build check; its report goes to ``build-offline.json``."""
        report: dict[str, Any] = {}
        try:
            try:
                remote, image = sandbox_mod.base_image(self.settings.arch)
            except sandbox_mod.SandboxError as exc:
                raise StageError(str(exc)) from exc
            argv = refplat.guest("build-offline", "--image", image, "--remote", remote)
            report = self._answer(
                "images", argv, "the offline build check", timeout=offline.STAGE_TIMEOUT
            )
        except StageError as exc:
            report = {"error": str(exc)}
            raise
        finally:
            text = json.dumps(report, indent=2, sort_keys=True)
            (self.dir / "build-offline.json").write_text(text + "\n", encoding="utf-8")
        return [f"build-offline: {problem}" for problem in offline.compare(report)]

    def _image_store(
        self, projects: list[str], project: str, reports: list[dict[str, Any]]
    ) -> list[str]:
        """One run of the guest helper's image store check; its report joins ``reports``."""
        argv = refplat.guest(
            "image-store",
            "--projects",
            ",".join(projects),
            "--project",
            project,
            "--address",
            imagestore.ADDRESS,
            "--server-cert",
            imagestore.SERVER_CERT,
        )
        try:
            report = self._answer(
                "images",
                argv,
                f"the image store check in {project}",
                timeout=imagestore.STAGE_TIMEOUT,
            )
        except StageError as exc:
            reports.append({"projects": projects, "project": project, "error": str(exc)})
            raise
        reports.append({"projects": projects, "project": project, **report})
        return imagestore.compare(report, project)

    def training(self) -> None:
        """Dataset, the CPU-only job, its adapter and lineage."""
        self._answer("training", [refplat.CLI, "dataset"], "refplat dataset")
        train = [refplat.CLI, "train", "--job", "tunecpu", "--seed", "1", "--wait", "1200"]
        run = self._answer("training", train, "the training run", timeout=1800)
        lineage = self._answer("training", [refplat.CLI, "lineage", str(run["run"])], "the lineage")
        adapter = (lineage.get("lineage") or {}).get("adapter") or {}
        if not run.get("adapter") or adapter.get("sha256") != run.get("adapter"):
            raise StageError(f"run {run['run']} registered no matching adapter")

    def resume(self) -> None:
        """A run interrupted by a reboot is suspended, resumed at boot and succeeds."""
        argv = [refplat.CLI, "train", "--job", "tunecpu", "--seed", "2"]
        argv += ["--steps", str(refplat.RESUME_STEPS)]
        argv += ["--step-seconds", str(refplat.RESUME_STEP_SECONDS)]
        run = str(self._answer("resume", argv, "the training run")["run"])
        wait = ["wait-checkpoint", run, "--step", str(refplat.RESUME_AFTER_STEP)]
        self._answer("resume", refplat.guest(*wait), "the run's checkpoint")
        self.incus.restart(self.name)
        self.incus.wait_ready(self.name)
        ended = refplat.guest("wait-run", run, "--timeout", "1800")
        self._answer("resume", ended, f"run {run} after the reboot", timeout=2400)
        log = self.dir / "transitions.jsonl"
        if not self.incus.pull(self.name, refplat.TRANSITIONS, log):
            raise StageError("no transition log")
        outcomes = refplat.run_outcomes(log.read_text(encoding="utf-8"), run)
        if "suspended" not in outcomes or "resumed" not in outcomes:
            raise StageError(f"run {run} was not suspended and resumed: {outcomes}")

    def redeploy(self) -> None:
        """A second deployment of the same release must change nothing."""
        changed = self._changed("redeploy")
        if changed:
            raise StageError(f"the second deployment changed {changed} task(s)")

    def replace(self) -> None:
        """A renamed copy replaces the platform; its agent's probe reaches nothing."""
        script = refplat.renamed_copy_script()
        commit = (
            self._require("replace", script, "the renamed copy").stdout.strip().splitlines()[-1]
        )
        repo = f"file://{refplat.RENAMED_REPO}"
        self.platform_answers = refplat.platform_answers(
            refplat.source(repo, commit, "release"),
            {"cases": refplat.source(repo, commit, "cases")},
        )
        old = refplat.manifest()["name"]
        changes = {"mode": "modify", **self.platform_answers}
        self._apply("replace", changes, f"--replace-platform {old}")
        self._deployed("replace", refplat.RENAMED_NAME)
        self._agent_report("replace")

    def restore(self) -> None:
        """Back up, lose a controller record, restore the latest snapshot."""
        self._answer("restore", [refplat.CLI, "dataset"], "refplat dataset")
        record = f"/srv/pinka/platforms/{refplat.RENAMED_NAME}/state/ctl/records/datasets.json"
        self._require("restore", "pinka backup now", "the backup", timeout=3600)
        self._require("restore", f"rm -f {record}", "removing a controller record")
        changes = {"mode": "restore", "restore": {"snapshot": "latest"}, **self.platform_answers}
        self._apply("restore", changes)
        self._require("restore", f"test -s {record}", "the restored controller record")
        self._deployed("restore", refplat.RENAMED_NAME)
        self._require("restore", "pinka doctor --smoke", "pinka doctor --smoke", timeout=3600)

    # --- the uninstall lane --------------------------------------------------------------------

    def uninstall(self) -> None:
        """Uninstall; after a reboot the host equals its snapshot before the install.

        The harness first removes what it added itself (the inference
        stand-in). Bootstrap uninstalls non-interactively with the typed
        machine name, backing up first, and must exit 0; a second run must
        find nothing left. Every difference kept on purpose is listed with
        its reason in ``uninstall-differences.txt``; any other fails the
        stage. The kept data must keep the marks set before the uninstall,
        the accounts uninstall noted as kept must be locked, the lab root
        locked to root so that PostgreSQL's kept account reads nothing
        inside, and the backups must open with the kept key; the snapshot
        excuses the noted accounts and groups. On the pre-existing variant
        the components are checked again.
        """
        self._require("uninstall", refplat.standin_removal(), "removing the inference stand-in")
        stamp = f"kept-{self.name}"
        marked = self._require(
            "uninstall", mark_kept_data(stamp), "marking the kept data"
        ).stdout.split()
        command = (
            f"cd {GUEST_INFRA} && ./bootstrap/bootstrap.sh --uninstall --non-interactive"
            f" --confirm-machine {self.name}"
        )
        result = self._sh("uninstall", command, timeout=UNINSTALL_TIMEOUT)
        report = self._uninstall_report()
        if result.returncode != 0:
            failed = [
                f"{i.get('name')}: {i.get('reason')}"
                for i in report.get("items") or []
                if isinstance(i, dict) and i.get("result") == "failed"
            ]
            raise StageError(
                f"uninstall ended with exit {result.returncode}"
                + (
                    f"; could not remove or lock {'; '.join(failed[:SHOWN_PROBLEMS])}"
                    if failed
                    else ""
                )
            )
        again = self._sh("uninstall", command, timeout=UNINSTALL_TIMEOUT)
        if again.returncode != 0 or NOTHING_LEFT not in again.stdout + again.stderr:
            raise StageError(
                f"a second uninstall still found something of pinka's (exit {again.returncode})"
            )
        self._reboot("uninstall")
        self._require("uninstall", check_kept_data(marked, stamp), "the kept data")
        note = kept_note(
            self._require(
                "uninstall", f"cat {KEPT_NOTE}", "reading the note of the kept accounts"
            ).stdout
        )
        (self.dir / "kept-accounts.json").write_text(json.dumps(note, indent=2), encoding="utf-8")
        self._require(
            "uninstall", check_kept_locked(note), "the kept accounts and the lab root locked"
        )
        self._require("uninstall", KEPT_BACKUP, "opening the backups with the kept key")
        after = self._snapshot("uninstall", "after")
        platforms = [str(refplat.manifest()["name"]), refplat.RENAMED_NAME]
        failing, kept = snapshot.differences(self.before, after, platforms, self._fixed(), note)
        lines = [f"failing: {d}" for d in failing] + [f"kept: {d}" for d in kept]
        (self.dir / "uninstall-differences.txt").write_text(
            "".join(f"{line}\n" for line in lines), encoding="utf-8"
        )
        if failing:
            extra = len(failing) - SHOWN_PROBLEMS
            more = f" and {extra} more" if extra > 0 else ""
            raise StageError(
                f"after the uninstall, unlike before the install: "
                f"{'; '.join(failing[:SHOWN_PROBLEMS])}{more}"
            )
        if self.target.preexisting:
            self._preexisting_unchanged("uninstall", "after the uninstall")

    def _uninstall_report(self) -> dict[str, Any]:
        """The newest uninstall report, kept as ``uninstall-report.json``; empty if none."""
        newest = self._sh(
            "uninstall", f"ls -1t {UNINSTALL_REPORTS}/*.json 2>/dev/null | head -n 1"
        ).stdout.strip()
        local = self.dir / "uninstall-report.json"
        if not newest or not self.incus.pull(self.name, newest, local):
            return {}
        data = json.loads(local.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    # --- the whole test -----------------------------------------------------------------------

    def collect(self) -> None:
        """Copy the journal's warnings out of the VM (best effort)."""
        self._sh("collect", "journalctl -b -p warning --no-pager | tail -n 2000")

    def cleanup(self, passed: bool) -> bool:
        """Delete the VM unless it is kept.

        Args:
            passed: Whether every stage passed.

        Returns:
            Whether the VM was kept.
        """
        keep = self.settings.keep == "always" or (self.settings.keep == "failed" and not passed)
        if keep:
            # One test VM at a time: the next target starts only after this one stopped.
            if not self.settings.keep_running:
                self.incus.stop(self.name)
            return True
        # Leave the test tailnet at once (the auth key is ephemeral anyway).
        self.incus.exec(self.name, ["tailscale", "logout"], timeout=60)
        self.incus.delete(self.name)
        return False

    def run(self) -> dict[str, Any]:
        """Run every stage; after a failure the rest are skipped.

        Returns:
            The result record of tests/distros/results.yml.
        """
        started = self.settings.now()
        stages = dict.fromkeys(STAGES, "skipped")
        error = None
        for stage in STAGES:
            try:
                getattr(self, stage)()
            except (StageError, IncusError, OSError, ValueError) as exc:
                stages[stage] = "failed"
                error = f"{stage}: {exc}"
                break
            stages[stage] = "passed"
        if self.created:
            self.collect()
            self.kept = self.cleanup(error is None)
        minutes = int((self.settings.now() - started).total_seconds() // 60)
        return {
            "target": self.target.id,
            "image": self.target.image_ref,
            "image_fingerprint": self.fingerprint or None,
            "arch": self.settings.arch,
            "tier": self.tier,
            "accept_experimental": self.consents,
            "tested_on": started.strftime("%Y-%m-%d"),
            "commit": self.settings.commit,
            "stages": stages,
            "changed_on_second_run": self.changed,
            "error": error,
            "duration_minutes": minutes,
        }
