"""Rotations that stop anywhere and run again (real ansible-playbook runs against localhost).

The tasks of the roles run as they are, without root: the files are in a
temporary folder, ``incus``, ``systemctl``, ``docker`` and the backup helper's
``restic`` are programs of the test that keep their state there, and PostgreSQL
is a real throwaway server. A run is killed (SIGKILL, like a lost connection
followed by a reboot) before a chosen task, or inside a chosen command. Then
the rotation runs again, and afterwards only the new secret is accepted.
"""

from __future__ import annotations

import base64
import getpass
import grp
import hashlib
import json
import os
import shutil
import ssl
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from postgres_testlib import BINDIRS
from test_postgres_sql import SUPERUSER_PASSWORD, Cluster, infra_bootstrap, throwaway_cluster

from ansible_testlib import ANSIBLE, INFRA, ROLES

USER = getpass.getuser()
GROUP = grp.getgrgid(os.getgid()).gr_name

# Kills the whole run before the task KILL_BEFORE starts.
CALLBACK = '''
import os, signal
from ansible.plugins.callback import CallbackBase

DOCUMENTATION = """
name: kill_before
type: notification
short_description: Kills the run before a task
description: [For the tests.]
"""


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "notification"
    CALLBACK_NAME = "kill_before"

    def v2_playbook_on_task_start(self, task, is_conditional):
        if task.get_name().split(" : ")[-1] == os.environ.get("KILL_BEFORE"):
            os.kill(os.getpid(), signal.SIGKILL)
'''

# What the programs below share: their folder, and the death of the whole run
# after the command KILL_AFTER has done its work (the first time).
COMMON = """
import base64, hashlib, json, os, pathlib, shutil, signal, subprocess, sys
base = pathlib.Path(os.environ["ROTATION_BASE"])
argv = sys.argv[1:]


def done(code=0):
    sys.stdout.flush()
    wanted = os.environ.get("KILL_AFTER")
    if wanted and wanted in " ".join([pathlib.Path(sys.argv[0]).name, *argv]):
        line = [os.getpid()]
        while line[-1] != int(os.environ["ROTATION_PID"]):
            stat = pathlib.Path(f"/proc/{line[-1]}/stat").read_text()
            line.append(int(stat.rpartition(")")[2].split()[1]))
        for pid in reversed(line):  # ansible-playbook first, this program last
            os.kill(pid, signal.SIGKILL)
    sys.exit(code)
"""

INCUS = """
store = base / "trust.json"
trust = json.loads(store.read_text())
if argv[:3] == ["config", "trust", "list"]:
    print(json.dumps(trust))
elif argv[:3] == ["config", "trust", "remove"]:
    left = [t for t in trust if t["fingerprint"] != argv[3]]
    if left == trust:
        print("Error: Certificate not found", file=sys.stderr)
        done(1)
    store.write_text(json.dumps(left))
elif argv[:3] == ["query", "-X", "GET"]:
    print(json.dumps(trust))
elif argv[:3] == ["query", "-X", "POST"]:
    body = json.loads(argv[argv.index("-d") + 1])
    der = base64.b64decode(body.pop("certificate"))
    trust.append({**body, "fingerprint": hashlib.sha256(der).hexdigest()})
    store.write_text(json.dumps(trust))
else:
    sys.exit(f"incus {argv}")
done()
"""

# The unit recreates the containers: they see the secret files as they are then.
SYSTEMCTL = """
with (base / "systemctl.log").open("a") as log:
    log.write(" ".join(argv) + "\\n")
if argv[0] in ("restart", "start") and argv[1] == "pinka-core.service":
    running = base / "mounted"
    if argv[0] == "restart" or not running.exists():
        shutil.rmtree(running, ignore_errors=True)
        shutil.copytree(base / "secrets", running)
elif argv[0] == "try-restart":
    (base / "controller.key").unlink(missing_ok=True)
    shutil.copy(base / "signing" / "signing.key", base / "controller.key")
elif argv[0] == "show":
    print("LoadState=loaded\\nActiveState=active\\nSubState=exited")
done()
"""

DOCKER = """
assert argv[0] == "exec" and "--user" in argv
rest = argv[argv.index("pinka-postgres") + 1:]
places = {"/run/secrets": str(base / "mounted"), "/etc/postgresql": os.environ["PG_CONF"],
          "/var/run/postgresql": os.environ["PG_SOCKETS"]}
for inside, outside in places.items():
    rest = [a.replace(inside, outside) for a in rest]
sys.stdout.flush()
done(subprocess.run(rest).returncode)
"""

# The part of restic the helper uses, with the exit codes and the lock of restic 0.19.1.
RESTIC = """
store = base / "repository.json"
repo = json.loads(store.read_text())
password = pathlib.Path(os.environ["RESTIC_PASSWORD_FILE"]).read_text().strip()
locked = "--no-lock" not in argv
argv = [a for a in argv if a != "--no-lock"]
mine = [k for k, p in repo["keys"].items() if p == password]


def fail(code, text):
    print(text, file=sys.stderr)
    sys.exit(code)


if not mine:
    fail(12, "Fatal: wrong password or no key found")
if argv[0] == "unlock":
    repo["lock"] = False
elif locked and repo["lock"]:
    fail(11, "unable to create lock in backend: repository is already locked")
elif argv[:2] == ["key", "list"]:
    print(json.dumps([{"id": k, "current": k == mine[0]} for k in repo["keys"]]))
elif argv[:2] == ["key", "add"]:
    new = pathlib.Path(argv[argv.index("--new-password-file") + 1]).read_text().strip()
    repo["next"] += 1
    repo["keys"][f"key{repo['next']}"] = new
elif argv[:2] == ["key", "remove"]:
    if argv[2] == mine[0]:
        fail(1, "Fatal: refusing to remove key currently used to access repository")
    del repo["keys"][argv[2]]
elif argv != ["cat", "config"]:
    fail(1, f"restic {argv}")
# A run that is killed leaves its lock; only unlock removes it.
if argv[0] == "key" and locked:
    repo["lock"] = os.environ.get("KILL_AFTER", "nothing") in " ".join(["restic", *argv])
store.write_text(json.dumps(repo))
done()
"""

PLAY = """
- hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - ansible.builtin.include_role: {name: "{{ role }}", tasks_from: "{{ entry }}"}
"""


class Lab:
    """A folder with the roles, the programs and the secrets of one rotation."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.secrets = base / "secrets"
        self.env: dict[str, str] = {}
        self.path: list[str] = []  # more folders with programs
        for name in ("secrets", "bin", "callbacks", "roles"):
            (base / name).mkdir()
        (base / "callbacks" / "kill_before.py").write_text(CALLBACK, encoding="utf-8")
        for name, text in (
            ("incus", INCUS),
            ("systemctl", SYSTEMCTL),
            ("docker", DOCKER),
            ("restic", RESTIC),
        ):
            program = base / "bin" / name
            program.write_text(f"#!{sys.executable} -I\n{COMMON}{text}", encoding="utf-8")
            program.chmod(0o755)
        (base / "play.yml").write_text(PLAY, encoding="utf-8")

    def role(self, *names: str) -> None:
        """Copy roles; root's group and the lab's become the one of the test."""
        for name in names:
            copy = self.base / "roles" / name
            shutil.copytree(ROLES / name, copy, ignore=shutil.ignore_patterns("tests"))
            for path in (copy / "tasks").glob("*.yml"):
                text = path.read_text(encoding="utf-8")
                for group in ("root", "pinka"):
                    text = text.replace(f"group: {group}\n", f"group: {GROUP}\n")
                path.write_text(text.replace("owner: root\n", f"owner: {USER}\n"), "utf-8")

    def run(
        self,
        role: str,
        entry: str,
        variables: dict[str, Any],
        *,
        ok: bool = True,
        stop: dict[str, str] | None = None,
    ) -> str:
        """Run one entry point of a role.

        Args:
            role: The role.
            entry: Its tasks file.
            variables: The play's variables.
            ok: Whether the run is to succeed.
            stop: Where it is killed: KILL_BEFORE or KILL_AFTER.

        Returns:
            What it printed.
        """
        playbook = str(Path(sys.executable).with_name("ansible-playbook"))
        command = [playbook, "-i", "localhost,", "-e", json.dumps(variables)]
        command += ["-e", json.dumps({"role": role, "entry": entry}), str(self.base / "play.yml")]
        done = subprocess.run(
            # The shell's process ID is the run's.
            ["/bin/sh", "-c", 'ROTATION_PID=$$ exec "$@"', "sh", *command],
            env={
                **os.environ,
                **self.env,
                **(stop or {}),
                "PATH": ":".join([str(self.base / "bin"), *self.path, os.environ["PATH"]]),
                "ROTATION_BASE": str(self.base),
                "ANSIBLE_HOME": str(self.base / "home"),
                "ANSIBLE_CONFIG": str(self.base / "none.cfg"),
                "ANSIBLE_ROLES_PATH": str(self.base / "roles"),
                "ANSIBLE_COLLECTIONS_PATH": str(INFRA / ".ansible-collections"),
                "ANSIBLE_FILTER_PLUGINS": str(ANSIBLE / "filter_plugins"),
                "ANSIBLE_CALLBACK_PLUGINS": str(self.base / "callbacks"),
                "ANSIBLE_CALLBACKS_ENABLED": "kill_before",
                "ANSIBLE_LOCALHOST_WARNING": "False",
                "ANSIBLE_PYTHON_INTERPRETER": sys.executable,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        output = f"{done.stdout}{done.stderr}"
        if stop:
            assert done.returncode == -9, output  # it really stopped there
        else:
            assert (done.returncode == 0) is ok, output
        return output


def openssl(*arguments: str) -> str:
    """Run openssl.

    Args:
        arguments: Its arguments.

    Returns:
        Its output.
    """
    done = subprocess.run(["openssl", *arguments], check=True, capture_output=True, text=True)
    return done.stdout


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def stop_id(stop: dict[str, str]) -> str:
    """A test's name for a place where the run is killed."""
    ((how, where),) = stop.items()
    return f"{how.lower().replace('_', '-')}: {where}"


# --- Incus client certificates ---------------------------------------------------------------


CONTAINER_SECRETS = "{{ postgres_container_secrets_dir }}"
CERTIFICATES: list[dict[str, Any]] = [
    {"account": USER, "short": "demo-ctl", "name": "pinka-demo-ctl", "projects": ["main"]},
]
METRICS: dict[str, Any] = {
    "account": USER,
    "short": "metrics",
    "name": "pinka-metrics",
    "type": "metrics",
}
OPERATORS = {"name": "operator-laptop", "type": "client", "fingerprint": "f" * 64}


def fingerprint(path: Path) -> str:
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(path.read_text())).hexdigest()


class IncusLab:
    """The Incus certificates of a lab with one service, and the metrics certificate."""

    def __init__(self, lab: Lab) -> None:
        self.lab = lab
        lab.role("incus", "active_platform")
        (lab.base / "server.crt").write_text("server\n")
        (lab.base / "incus").mkdir()
        self.trust_file = lab.base / "trust.json"
        self.variables = {
            "pinka_family": "debian",
            "active_platform": {"incus_certificates": CERTIFICATES},
            "incus_cert_dir": str(lab.base / "incus"),
            "incus_server_certificate": str(lab.base / "server.crt"),
            "incus_metrics_certificate": METRICS,
        }
        for certificate in (*CERTIFICATES, METRICS):
            folder = lab.base / "incus" / str(certificate["short"])
            folder.mkdir()
            openssl(
                *("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:secp384r1"),
                *("-nodes", "-subj", f"/CN={certificate['name']}", "-days", "30"),
                *("-keyout", str(folder / "client.key"), "-out", str(folder / "client.crt")),
            )
        entries = [{"name": n, "fingerprint": f} for n, f in self.files().items()]
        self.trust_file.write_text(json.dumps([OPERATORS, *entries]))

    def files(self) -> dict[str, str]:
        """The fingerprint of each certificate file, by name in the trust store."""
        return {
            str(c["name"]): fingerprint(self.lab.base / "incus" / str(c["short"]) / "client.crt")
            for c in (*CERTIFICATES, METRICS)
        }

    def trusted(self) -> list[tuple[str, str]]:
        """Name and fingerprint of every trust entry but the operator's."""
        entries = json.loads(self.trust_file.read_text())
        assert OPERATORS in entries  # never touched
        return sorted((e["name"], e["fingerprint"]) for e in entries if e != OPERATORS)


INCUS_STOPS = [
    {"KILL_BEFORE": "Generate the private keys"},  # the keys are gone
    {"KILL_BEFORE": "Trust the client certificates"},  # new certificates, none trusted
    {"KILL_AFTER": "incus query -X POST"},  # one of them trusted
    {"KILL_BEFORE": "Read the Incus trust store"},  # old and new trusted
    {"KILL_AFTER": "incus config trust remove"},  # one of the old removed
]


@pytest.mark.parametrize("stop", INCUS_STOPS, ids=stop_id)
def test_a_stopped_certificate_rotation_is_completed_by_the_next(
    lab: Lab, stop: dict[str, str]
) -> None:
    incus = IncusLab(lab)
    first = incus.files()
    assert incus.trusted() == sorted(first.items())
    lab.run("incus", "rotate_certificates", incus.variables, stop=stop)
    left = incus.trusted()
    if "KILL_BEFORE" in stop:
        assert set(first.items()) <= set(left)  # the old ones still open Incus
    lab.run("incus", "rotate_certificates", incus.variables)
    last = incus.files()
    assert incus.trusted() == sorted(last.items())
    assert not set(last.values()) & ({f for _, f in left} | set(first.values()))


# --- the database superuser and the exporter -------------------------------------------------


class PostgresLab:
    """A server with the lab's configuration and the two generated passwords."""

    def __init__(self, lab: Lab, cluster: Cluster) -> None:
        self.lab = lab
        self.cluster = cluster
        lab.role("postgres", "active_platform")
        lab.env = {
            "PG_CONF": str(cluster.root / "conf"),
            "PG_SOCKETS": str(cluster.socket_dir),
        }
        lab.path = [str(cluster.bindir)]
        self.write("postgres-superuser", SUPERUSER_PASSWORD)
        self.write("pinka-monitor", "first-monitor-password")
        self.variables = {
            "active_platform": {},
            "pinka_container_accounts": {"postgres": USER, "postgres_exporter": USER},
            "postgres_container": "pinka-postgres",
            "postgres_container_secrets_dir": str(lab.secrets),
        }
        self.seen = {("postgres", SUPERUSER_PASSWORD), ("pinka_monitor", "first-monitor-password")}
        subprocess.run(
            [str(lab.base / "bin" / "systemctl"), "restart", "pinka-core.service"],
            env={"ROTATION_BASE": str(lab.base)},
            check=True,
        )
        assert infra_bootstrap(cluster)
        cluster.ok("ALTER ROLE pinka_monitor PASSWORD 'first-monitor-password'", db="postgres")
        assert self.accepted() == self.seen

    def write(self, name: str, text: str) -> None:
        """Write a secret file."""
        (self.lab.secrets / name).write_text(text)

    def files(self) -> set[tuple[str, str]]:
        """Role and password of each secret file."""
        names = {
            "postgres-superuser": "postgres",
            "postgres-superuser.new": "postgres",
            "pinka-monitor": "pinka_monitor",
        }
        return {
            (role, path.read_text())
            for name, role in names.items()
            if (path := self.lab.secrets / name).exists()
        }

    def accepted(self) -> set[tuple[str, str]]:
        """Of all passwords seen so far, those the server takes."""
        self.seen |= self.files()
        return {
            (role, password)
            for role, password in self.seen
            if self.cluster.psql("SELECT 1", role, password, db="postgres").returncode == 0
        }


@pytest.fixture
def postgres(lab: Lab) -> Iterator[PostgresLab]:
    if not BINDIRS:
        pytest.skip("needs the PostgreSQL server binaries; allowed to skip only outside CI")
    with throwaway_cluster(BINDIRS[max(BINDIRS, key=int)]) as cluster:
        yield PostgresLab(lab, cluster)


POSTGRES_STOPS = [
    {"KILL_BEFORE": "Set the new superuser password with the current one"},
    {"KILL_BEFORE": "Replace the superuser password file"},  # only .new opens the server
    {"KILL_BEFORE": "Write the new exporter password"},  # the container has the old file
    {"KILL_BEFORE": "Recreate the containers with the new secret files"},
    {"KILL_BEFORE": "Set the passwords whose stored secret does not match"},
]


@pytest.mark.parametrize("stop", POSTGRES_STOPS, ids=stop_id)
def test_a_stopped_password_rotation_is_completed_by_the_next(
    postgres: PostgresLab, stop: dict[str, str]
) -> None:
    lab = postgres.lab
    lab.run("postgres", "rotate", postgres.variables, stop=stop)
    before = postgres.accepted()
    lab.run("postgres", "rotate", postgres.variables)
    now = postgres.files()
    assert not (lab.secrets / "postgres-superuser.new").exists()
    assert postgres.accepted() == now
    assert len(now) == 2
    assert not now & before
    mounted = lab.base / "mounted"
    assert {(p.name, p.read_text()) for p in mounted.iterdir()} == {
        (p.name, p.read_text()) for p in lab.secrets.iterdir()
    }


def test_a_run_that_stops_while_it_completes_the_earlier_one(postgres: PostgresLab) -> None:
    lab = postgres.lab
    lab.run(
        "postgres",
        "rotate",
        postgres.variables,
        stop={"KILL_BEFORE": "Replace the superuser password file"},
    )
    lab.run(
        "postgres",
        "rotate",
        postgres.variables,
        stop={"KILL_BEFORE": "Start PostgreSQL with the password in place"},
    )
    lab.run("postgres", "rotate", postgres.variables)
    assert postgres.accepted() == postgres.files()


# --- the backup repository's password --------------------------------------------------------


class ResticLab:
    """A repository, its password file and the helper."""

    def __init__(self, lab: Lab) -> None:
        self.lab = lab
        lab.role("backup")
        self.repository = lab.base / "repository.json"
        self.store({"first": "one"})
        for name, text in (("repository", "/srv/repository"), ("password", "one")):
            (lab.secrets / name).write_text(text)
        config = lab.base / "backup.json"
        config.write_text(
            json.dumps(
                {
                    "secrets_dir": str(lab.secrets),
                    "cache_dir": str(lab.base / "cache"),
                    "restic": str(lab.base / "bin" / "restic"),
                }
            )
        )
        helper = lab.base / "bin" / "backup"
        source = ROLES / "backup" / "files" / "pinka_backup.py"
        helper.write_text(
            f'#!/bin/sh\nexec {sys.executable} -I {source} --config {config} "$@"\n', "utf-8"
        )
        helper.chmod(0o755)
        self.variables = {
            "backup_secrets_dir": str(lab.secrets),
            "backup_helper": str(helper),
            "backup_repository": "/srv/repository",
        }

    def store(self, keys: dict[str, str]) -> None:
        """Write the repository's keys."""
        self.repository.write_text(json.dumps({"keys": keys, "lock": False, "next": 0}))

    def passwords(self) -> list[str]:
        """The password of each key of the repository."""
        return sorted(json.loads(self.repository.read_text())["keys"].values())

    def rotate(self, password: str, *, ok: bool = True, stop: dict[str, str] | None = None) -> str:
        """Run the rotation with this password in the vault."""
        variables = {**self.variables, "backup_password": password}
        return self.lab.run("backup", "rotate", variables, ok=ok, stop=stop)


RESTIC_STOPS = [
    ({"KILL_BEFORE": "Replace the repository key"}, "three"),
    ({"KILL_AFTER": "restic unlock"}, "three"),
    ({"KILL_AFTER": "restic key add"}, "two"),
    ({"KILL_AFTER": "restic key add"}, "three"),
    ({"KILL_AFTER": "restic key remove"}, "three"),
    ({"KILL_BEFORE": "Replace the password file"}, "two"),
    ({"KILL_BEFORE": "Replace the password file"}, "three"),
]


@pytest.mark.parametrize(
    ("stop", "vault"), RESTIC_STOPS, ids=[f"{stop_id(s)}-{v}" for s, v in RESTIC_STOPS]
)
def test_a_stopped_repository_password_change_is_completed_by_the_next(
    lab: Lab, stop: dict[str, str], vault: str
) -> None:
    """Also when the vault holds another password by then."""
    restic = ResticLab(lab)
    restic.rotate("two", stop=stop)
    restic.rotate(vault)
    assert restic.passwords() == [vault]
    assert not json.loads(restic.repository.read_text())["lock"]  # backups can run again
    assert (lab.secrets / "password").read_text() == vault
    assert not (lab.secrets / "password.new").exists()


def test_a_failed_repository_password_change_keeps_the_staged_password(lab: Lab) -> None:
    restic = ResticLab(lab)
    restic.store({"other": "unknown"})
    output = restic.rotate("two", ok=False)
    assert "neither the password in use nor the new one opens the repository" in output
    assert "with the tag restic again" in " ".join(output.split())
    assert (lab.secrets / "password.new").read_text() == "two"
    assert (lab.secrets / "password").read_text() == "one"
    restic.store({"first": "one", "other": "unknown"})
    restic.rotate("two")
    assert restic.passwords() == ["two", "unknown"]  # another key is not pinka's to remove


def test_a_staged_password_that_never_reached_the_disk_is_not_in_the_way(lab: Lab) -> None:
    restic = ResticLab(lab)
    (lab.secrets / "password.new").write_text("")
    restic.rotate("one")  # nothing to change
    assert not (lab.secrets / "password.new").exists()
    (lab.secrets / "password.new").write_text("")
    restic.rotate("two")
    assert restic.passwords() == ["two"]


def test_an_empty_password_in_the_vault_is_refused_before_anything_is_staged(lab: Lab) -> None:
    restic = ResticLab(lab)
    assert "vault_restic_password is empty" in restic.rotate("", ok=False)
    assert not (lab.secrets / "password.new").exists()
    restic.rotate("two")
    assert restic.passwords() == ["two"]


def test_without_a_repository_only_its_own_tag_fails(lab: Lab) -> None:
    restic = ResticLab(lab)
    restic.variables["backup_repository"] = ""
    restic.rotate("")
    play = lab.base / "play.yml"
    play.write_text(play.read_text() + "      tags: [always]\n")
    include = '{name: "{{ role }}", tasks_from: "{{ entry }}"}'
    assert include in play.read_text()
    play.write_text(
        play.read_text().replace(include, include[:-1] + ", apply: {tags: [restic]}}"), "utf-8"
    )
    lab.env["ANSIBLE_RUN_TAGS"] = "restic"
    assert "No backup repository is configured" in restic.rotate("", ok=False)


# --- the signing key -------------------------------------------------------------------------


class SigningLab:
    """The signing key of a platform, its published keys and the key its controller uses."""

    def __init__(self, lab: Lab) -> None:
        self.lab = lab
        lab.role("platform", "active_platform")
        (lab.base / "shared").mkdir()
        self.directory = lab.base / "signing"
        self.published_dir = lab.base / "shared" / "signing-keys"
        self.variables = {
            "active_platform": {
                "controller": "demo-ctl",
                "signing": {
                    "dir": str(self.directory),
                    "key": str(self.directory / "signing.key"),
                    "pub": str(self.directory / "signing.pub"),
                    "owner": USER,
                    "published_dir": str(self.published_dir),
                    "published_prefix": "demo-lab-",
                },
            },
        }
        # The account's group has its name on a host, not where the tests run.
        for path in (lab.base / "roles" / "platform" / "tasks").glob("*signing*.yml"):
            text = path.read_text(encoding="utf-8")
            path.write_text(
                text.replace('group: "{{ active_platform.signing.owner }}"', f"group: {GROUP}"),
                "utf-8",
            )
        self.directory.mkdir()
        # As after a run that stopped early: in use, and not published.
        openssl("genpkey", "-algorithm", "ed25519", "-out", str(self.directory / "signing.key"))
        self.used = {self.public(self.directory / "signing.key")}

    def public(self, key: Path) -> str:
        """The public key of a private key."""
        return openssl("pkey", "-in", str(key), "-pubout")

    def published(self) -> dict[str, str]:
        """The published keys by file name."""
        return {p.name: p.read_text() for p in self.published_dir.iterdir()}


def test_every_signing_key_of_one_day_is_published(lab: Lab) -> None:
    signing = SigningLab(lab)
    for _ in range(2):
        lab.run("platform", "rotate_signing", signing.variables)
        signing.used.add(signing.public(signing.directory / "signing.key"))
    published = signing.published()
    assert set(published.values()) == signing.used
    assert len(published) == 3  # the key before, and the two new ones
    day = min(published, key=len).removesuffix(".pub")
    assert set(published) == {f"{day}.pub", f"{day}-2.pub", f"{day}-3.pub"}
    lab.run("platform", "signing", signing.variables)  # as bootstrap does: nothing new
    assert signing.published() == published


@pytest.mark.parametrize(
    "task",
    [
        "Generate the signing key",
        "Write the new signing key's public key",
        "Have the new signing key and every published key on disk",
        "Put the new signing key into use",
        "Put its public key next to it",
        "Write the signing key's public key",
        "Restart the controller with the new key if it runs",
    ],
)
def test_a_stopped_signing_key_rotation_is_completed_by_the_next(lab: Lab, task: str) -> None:
    signing = SigningLab(lab)
    key = signing.directory / "signing.key"
    lab.run("platform", "signing", signing.variables)
    # Only in the part that makes the new key: the tasks before it run for the current one.
    folder = lab.base / "roles" / "platform" / "tasks"
    signing_tasks = (folder / "signing.yml").read_text()
    (folder / "signing_new.yml").write_text(
        signing_tasks.replace(f"- name: {task}\n", "- name: Stop\n")
    )
    rotate = folder / "rotate_signing.yml"
    text = rotate.read_text()
    head, renew, tail = text.partition("- name: Generate and publish the new signing key and put")
    assert renew
    rotate.write_text(head + renew + tail.replace(": signing.yml", ": signing_new.yml"))
    wanted = task if task in tail else "Stop"
    lab.run("platform", "rotate_signing", signing.variables, stop={"KILL_BEFORE": wanted})
    # The controller can start meanwhile, and sign: with a key that is published.
    signing.used.add(signing.public(key))
    assert signing.used <= set(signing.published().values())
    before = set(signing.used)
    lab.run("platform", "rotate_signing", signing.variables)
    now = signing.public(key)
    assert now not in before
    assert set(signing.published().values()) == before | {now}
    assert signing.public(lab.base / "controller.key") == now
    assert (signing.directory / "signing.pub").read_text() == now
    assert {p.name for p in signing.directory.iterdir()} == {"signing.key", "signing.pub"}


def test_the_first_signing_key_is_published_before_it_comes_into_use(lab: Lab) -> None:
    signing = SigningLab(lab)
    key = signing.directory / "signing.key"
    key.unlink()
    stop = {"KILL_BEFORE": "Put the new signing key into use"}
    lab.run("platform", "signing", signing.variables, stop=stop)
    assert not key.exists()
    (published,) = signing.published().values()
    lab.run("platform", "signing", signing.variables)
    assert signing.public(key) == published
    assert set(signing.published().values()) == {published}
    assert key.stat().st_mode & 0o777 == 0o400


@pytest.mark.parametrize("damaged", ["", "no key", None])
def test_a_damaged_signing_key_is_replaced_and_its_public_key_published(
    lab: Lab, damaged: str | None
) -> None:
    signing = SigningLab(lab)
    key, pub = (signing.directory / f"signing.{kind}" for kind in ("key", "pub"))
    pub.write_text(signing.public(key))  # it may have signed before
    if damaged is None:
        key.unlink()
    else:
        key.write_text(damaged)
    lab.run("platform", "rotate_signing", signing.variables)
    assert set(signing.published().values()) == signing.used | {signing.public(key)}


@pytest.mark.parametrize("content", ["another key", "", "no key"])
def test_every_public_key_at_hand_is_published(lab: Lab, content: str) -> None:
    signing = SigningLab(lab)
    pub = signing.directory / "signing.pub"
    if content == "another key":
        openssl("genpkey", "-algorithm", "ed25519", "-out", str(lab.base / "other.key"))
        content = signing.public(lab.base / "other.key")
        signing.used.add(content)
    pub.write_text(content)
    lab.run("platform", "rotate_signing", signing.variables)
    now = signing.public(signing.directory / "signing.key")
    assert set(signing.published().values()) == signing.used | {now}
    assert pub.read_text() == now


@pytest.mark.parametrize("name", ["signing.key", "signing.pub"])
def test_a_signing_key_that_cannot_be_read_is_not_removed(lab: Lab, name: str) -> None:
    signing = SigningLab(lab)
    path = signing.directory / name
    path.unlink(missing_ok=True)
    path.mkdir()  # as an input or output error: it is there, and reading it fails
    before = {p.name: p.is_file() and p.read_text() for p in signing.directory.iterdir()}
    lab.run("platform", "rotate_signing", signing.variables, ok=False)
    after = {p.name: p.is_file() and p.read_text() for p in signing.directory.iterdir()}
    assert after == before


def test_a_taken_name_and_an_empty_file_do_not_stand_for_a_published_key(lab: Lab) -> None:
    signing = SigningLab(lab)
    lab.run("platform", "signing", signing.variables)
    (first,) = signing.published_dir.iterdir()
    first.unlink()
    first.symlink_to(lab.base / "play.yml")
    empty = first.with_name(f"{first.stem}-2.pub")
    empty.write_text("")  # a power loss during the copy
    lab.run("platform", "signing", signing.variables)
    (key,) = signing.used
    keys = [p for p in signing.published_dir.iterdir() if not p.is_symlink()]
    assert [p.read_text() for p in keys] == [key]
    assert first.is_symlink()


def test_the_lab_starts_when_the_signing_key_cannot_be_replaced(lab: Lab) -> None:
    signing = SigningLab(lab)
    (signing.directory / "signing.key").unlink()
    (signing.directory / "signing.key").mkdir()
    (play,) = yaml.safe_load((ANSIBLE / "rotate.yml").read_text(encoding="utf-8"))
    names = [task["name"] for task in play["tasks"]]
    step = play["tasks"][names.index("Rotate the signing key and start the lab")]
    start = step["always"][0]["ansible.builtin.systemd_service"]
    step["always"][0] = {  # systemd's module needs a running systemd
        "name": "Start the lab",
        "ansible.builtin.command": f"systemctl start {start['name']}",
        "tags": step["always"][0]["tags"],
    }
    assert start["state"] == "started"
    play = {"hosts": "localhost", "connection": "local", "gather_facts": False, "tasks": [step]}
    (lab.base / "play.yml").write_text(yaml.safe_dump([play]), encoding="utf-8")
    lab.run("", "", {**signing.variables, "node_role": "lab"}, ok=False)
    assert (lab.base / "systemctl.log").read_text().splitlines() == ["start pinka-lab.target"]


def test_an_empty_staged_superuser_password_is_not_in_the_way(postgres: PostgresLab) -> None:
    postgres.write("postgres-superuser.new", "")
    before = postgres.accepted()
    postgres.lab.run("postgres", "rotate", postgres.variables)
    now = postgres.files()
    assert postgres.accepted() == now
    assert not now & before


def test_prometheus_gets_the_new_metrics_certificate(lab: Lab) -> None:
    lab.role("observability")
    tasks = lab.base / "roles" / "observability" / "tasks" / "prometheus_certificate.yml"
    text = tasks.read_text()
    assert 'mode: "0500"' in text
    tasks.write_text(text.replace('mode: "0500"', 'mode: "0700"'))  # root needs no write bit
    metrics = lab.base / "metrics"
    metrics.mkdir()
    variables = {
        "observability_container_accounts": {"prometheus": USER},
        "observability_secrets_dir": str(lab.secrets),
        "observability_incus_cert_dir": str(metrics),
        "observability_incus_server_cert": str(lab.base / "server.crt"),
    }
    (lab.base / "server.crt").write_text("server")
    for content in ("old", "new"):
        for name in ("client.crt", "client.key"):
            (metrics / name).write_text(content)
        lab.run("observability", "prometheus_certificate", variables)
        copies = {p.name: p.read_text() for p in (lab.secrets / "prometheus-incus").iterdir()}
        assert copies == {"client.crt": content, "client.key": content, "server.crt": "server"}


def test_the_rotations_keep_their_secrets_out_of_the_output(postgres: PostgresLab) -> None:
    lab = postgres.lab
    postgres.write("postgres-superuser.new", "staged-and-never-set")
    assert ("postgres", "staged-and-never-set") not in postgres.accepted()
    lab.env["ANSIBLE_VERBOSITY"] = "3"  # with every module's arguments and result
    output = lab.run("postgres", "rotate", postgres.variables)
    assert postgres.accepted() == postgres.files()
    passwords = {password for _, password in postgres.seen}
    assert {"staged-and-never-set", SUPERUSER_PASSWORD} < passwords
    # Also as slurp returns a file.
    passwords |= {base64.b64encode(password.encode()).decode() for password in passwords}
    assert not [password for password in passwords if password in output]


def test_every_part_of_the_rotation_is_covered_and_in_order() -> None:
    (play,) = yaml.safe_load((ANSIBLE / "rotate.yml").read_text(encoding="utf-8"))
    steps = []
    flat = [
        step
        for task in play["tasks"]
        for step in (*task.get("block", [task]), *task.get("always", []))
    ]
    for task in flat:
        if include := task.get("ansible.builtin.include_role"):
            steps.append(f"{include['name']} {include['tasks_from']}")
        elif service := task.get("ansible.builtin.systemd_service"):
            steps.append(f"{service['name']} {service['state']}")
    assert steps == [
        "pinka-lab.target stopped",
        "postgres rotate",
        "incus rotate_certificates",
        "observability prometheus_certificate",  # its containers start with the new one
        "platform rotate_signing",  # the controller starts with the new key
        "pinka-lab.target started",
        "backup rotate",  # an unreachable backup server leaves no stopped lab
    ]


@pytest.mark.parametrize(
    ("path", "written", "sync", "what", "then"),
    [
        (
            "incus/tasks/rotate_certificates.yml",
            "Issue and trust new client certificates",
            "Have the new certificates on disk before the old ones go",
            ["{{ incus_cert_dir }}"],
            "Remove the trust entries of the replaced certificates",
        ),
        (
            "postgres/tasks/rotate.yml",
            "Stage the new superuser password",
            "Have the staged password on disk before it is set",
            [f"{CONTAINER_SECRETS}/postgres-superuser.new", CONTAINER_SECRETS],
            "Set the new superuser password with the current one",
        ),
        (
            "postgres/tasks/rotate.yml",
            "Write the new exporter password",
            "Have the new passwords on disk before the exporter's is set",
            [f"{CONTAINER_SECRETS}/pinka-monitor", CONTAINER_SECRETS],
            "Set the exporter's new password",
        ),
        (
            "backup/tasks/passwd.yml",
            None,  # rotate.yml staged it
            "Have the staged password on disk before the repository changes",
            ["{{ backup_secrets_dir }}/password.new", "{{ backup_secrets_dir }}"],
            "Replace the repository key",
        ),
        (
            "platform/tasks/signing.yml",
            "Publish the new signing key's public key",
            "Have the new signing key and every published key on disk",
            ["{{ active_platform.signing.dir }}", "{{ active_platform.signing.published_dir }}"],
            "Put the new signing key into use",
        ),
        (
            "platform/tasks/rotate_signing.yml",
            "Generate and publish the new signing key and put it into use",
            "Have the new signing key on disk before the rotation is over",
            ["{{ active_platform.signing.dir }}"],
            "Restart the controller with the new key if it runs",
        ),
    ],
)
def test_the_new_secret_is_on_disk_before_the_old_one_goes(
    path: str, written: str | None, sync: str, what: list[str], then: str
) -> None:
    """A power loss cannot be tried here; the order of the tasks can be checked."""

    def walk(tasks: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
        for task in tasks:
            yield task
            yield from walk(task.get("block", []))

    tasks = list(walk(yaml.safe_load((ROLES / path).read_text(encoding="utf-8"))))
    names = [task["name"] for task in tasks]
    assert names.index(sync) < names.index(then)
    assert written is None or names.index(written) < names.index(sync)
    argv = tasks[names.index(sync)]["ansible.builtin.command"]["argv"]
    # Folders with everything in them, or a file and the folder that holds its name.
    whole = [] if what[-1] == str(Path(what[0]).parent) else ["--file-system"]
    assert argv == ["sync", *whole, *what]
