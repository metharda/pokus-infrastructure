"""Every file a role writes has a directory to go to, on every family.

Check mode cannot show a missing directory: ansible.builtin.copy and template
report "changed" before they look for it, so only a real run stops there. This
test reads the tasks site.yml reaches, in the order it runs them, and asks of
every file a module of ``WRITES`` writes: did an earlier task create the
directory, under no condition the writing task does not have too, or does the
system bring it (``SYSTEM``)? It takes a command's ``creates`` as made, it does
not read handlers, and where only a run knows a loop's items it checks the
directory without what an item adds.
"""

from __future__ import annotations

import functools
import posixpath
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from test_roles import INCLUDE_ROLE, INCLUDE_TASKS, expand

from ansible_testlib import ANSIBLE, FAMILIES, GROUP_VARS, ROLES, ansible_vars, load_yaml
from ansible_testlib import template_value as ansible_value

# Directories that exist before the play or come with a package it needs, with
# who brings them. A directory that the package of one family lacks does not
# belong here when that family writes there.
SYSTEM = {
    "/etc": "every system",
    "/etc/apt/apt.conf.d": "apt",
    "/etc/apt/keyrings": "apt",
    "/etc/apt/preferences.d": "apt",
    "/etc/dnf": "dnf",
    "/etc/ld.so.conf.d": "the C library (WSL distributions)",
    "/etc/modprobe.d": "kmod",
    "/etc/pinka": "bootstrap (the host profile)",
    "/etc/pki/rpm-gpg": "the release package",
    "/etc/ssh": "the OpenSSH server",
    "/etc/ssh/sshd_config.d": "the OpenSSH server",
    "/etc/sudoers.d": "sudo",
    "/etc/sysctl.d": "systemd (procps on Debian and Ubuntu)",
    "/etc/systemd/system": "systemd",
    "/etc/tmpfiles.d": "systemd",
    "/run/pinka": "bootstrap (its run directory)",
    "/usr/local/bin": "every system",
}
WRITES = (
    "ansible.builtin.assemble",
    "ansible.builtin.blockinfile",
    "ansible.builtin.copy",
    "ansible.builtin.get_url",
    "ansible.builtin.lineinfile",
    "ansible.builtin.template",
    "ansible.posix.sysctl",
    "community.crypto.openssh_keypair",
    "community.crypto.openssl_privatekey",
    "community.crypto.openssl_publickey",
    "community.crypto.x509_certificate",
)
EXPRESSION = re.compile(r"\{\{.*?\}\}", re.DOTALL)
FILE_STATES = ("link", "hard", "touch")
# Destinations whose directory this test cannot follow, by role and task, with
# why it exists.
BY_HAND = {
    ("incus", "Give each service the Incus server certificate"): (
        'created for the same services by "Create the certificate directories"'
    ),
    ("incus", "Issue the client certificates"): "next to the keys generated before them",
    ("pkg", "Download the key of {{ pkg_repo_name }}"): "the temporary directory made just before",
    ("platform", "Generate the signing key"): "in the directory made just before",
    ("platform", "Write the signing key's public key"): "next to the signing key",
    ("platform", "Write the new signing key's public key"): "next to the signing key",
    ("platform", "Install the files of the deployment tool"): (
        'below the directories of "Create the directories of the deployment tool"'
    ),
    ("platform", "Install the researchers' CLI wrapper"): (
        'created by "Create the directory of the CLI wrappers"'
    ),
    ("platform", "Link the researchers' CLI into the PATH"): "a link in /usr/local/bin",
    ("platform", "Write the services' configuration"): "among the rendering's directories",
    ("platform", "Write the services' secrets"): "among the rendering's directories",
    ("platform", "Install the QA keys trusted for attestations"): (
        "among the rendering's directories"
    ),
}


def target_of(options: dict[str, Any]) -> str:
    """The path a module's options name."""
    target: str = next(options[k] for k in ("dest", "path", "sysctl_file") if k in options)
    return target


def directory_of(path: str) -> str:
    """The directory of a path a task names, templates in the file's own name left out."""
    plain = EXPRESSION.sub(lambda m: "x" * len(m.group(0)), path)
    if "/" not in plain:
        return "{{ (" + path.removeprefix("{{").removesuffix("}}").strip() + ") | dirname }}"
    return path[: plain.rindex("/")]


def conditions(task: dict[str, Any]) -> frozenset[str]:
    when = task.get("when", [])
    return frozenset(" ".join(str(w).split()) for w in (when if isinstance(when, list) else [when]))


@functools.cache
def role_variables(role: str, family: str) -> dict[str, Any]:
    """The variables a role's tasks see, with nothing known of the host but its family."""
    paths = [GROUP_VARS.with_name("versions.yml"), GROUP_VARS]
    for name in ("defaults/main.yml", "vars/main.yml", f"vars/{family}.yml"):
        if role and (ROLES / role / name).is_file():
            paths.append(ROLES / role / name)
    return ansible_vars(*paths, pinka_family=family, pinka_provider="vm")


class Destinations:
    """The files written and the directories made, read in play order for one family."""

    def __init__(self, family: str) -> None:
        self.family = family
        self.made: dict[str, list[frozenset[str]]] = {}
        self.named: set[str] = set()  # made by name, not as the parent of another
        self.missing: dict[str, list[str]] = {}
        self.by_hand: set[tuple[str, str]] = set()
        self.system: set[str] = set()
        self.written = 0
        self.stack: list[Path] = []
        self.pkg: set[Path] = set()
        for play in load_yaml(ANSIBLE / "site.yml"):
            self.tasks("", ANSIBLE / "site.yml", play["tasks"], frozenset(), {})

    def file(self, role: str, path: Path, when: frozenset[str], given: dict[str, Any]) -> None:
        if not path.is_file() or path in self.stack:
            return  # another family's file, or a role that includes itself
        if role == "pkg":  # included by most roles; what it writes does not depend on who asks
            if path in self.pkg:
                return
            self.pkg.add(path)
        self.stack.append(path)
        self.tasks(role, path, load_yaml(path), when, given)
        self.stack.pop()

    def tasks(
        self,
        role: str,
        path: Path,
        tasks: list[dict[str, Any]] | None,
        when: frozenset[str],
        given: dict[str, Any],
    ) -> None:
        for task in tasks or []:
            own = when | conditions(task)
            passed = {**given, **task.get("vars", {})}
            for section in ("block", "rescue", "always"):
                self.tasks(role, path, task.get(section), own, passed)
            for module in INCLUDE_TASKS:
                if module in task:
                    value = task[module]
                    name = value if isinstance(value, str) else value["file"]
                    name = name.replace("{{ pinka_family }}", self.family)
                    for candidate in expand(name):
                        # One of several: what it makes counts only for itself.
                        only = own if candidate == name else own | {f"{role}: {candidate}"}
                        self.file(role, path.parent / candidate, only, passed)
            for module in INCLUDE_ROLE:
                if module in task:
                    tasks_from = task[module].get("tasks_from", "main")
                    for name in expand(task[module]["name"]):
                        only = own if name == task[module]["name"] else own | {f"role {name}"}
                        self.file(
                            name,
                            ROLES / name / "tasks" / f"{tasks_from}.yml",
                            only,
                            task.get("vars", {}),
                        )
            self.task(role, task, own, passed)

    def task(
        self, role: str, task: dict[str, Any], when: frozenset[str], given: dict[str, Any]
    ) -> None:
        variables = {**role_variables(role, self.family), **given}
        command = task.get("ansible.builtin.command")
        options = [o for o in (command, task.get("args")) if isinstance(o, dict)]
        creates = next((o["creates"] for o in options if "creates" in o), None)
        state = (task.get("ansible.builtin.file") or {}).get("state")
        if state == "directory":
            for target in self.values(task, target_of(task["ansible.builtin.file"]), variables):
                self.make(target, when)
        elif creates:
            for target in self.values(task, creates, variables):
                self.make(posixpath.dirname(target), when)
        written = [module for module in WRITES if module in task]
        if state in FILE_STATES:
            written.append("ansible.builtin.file")
        for module in written:
            whole = target_of(task[module])
            for target in self.values(task, whole, variables):
                # What only a run knows is left out with the file's own name.
                known = "{{" not in target
                directory = posixpath.dirname(target) if known else directory_of(target)
                for found in [directory] if known else self.values(task, directory, variables):
                    self.write(role, task["name"], found, when)

    def values(self, task: dict[str, Any], text: str, variables: dict[str, Any]) -> Iterator[str]:
        """The path of every item of the task's loop; as written where only a run knows it."""
        items: list[Any] = [None]
        if "loop" in task:
            loop = self.value(task["loop"], variables)
            items = loop if isinstance(loop, list) and loop else [None]
        for item in items:
            scope = variables if item is None else {**variables, "item": item}
            yield str(self.value(text, scope))

    def value(self, value: Any, variables: dict[str, Any]) -> Any:
        from ansible.errors import AnsibleError  # noqa: PLC0415 - heavy import

        try:
            return ansible_value(value, variables)
        except AnsibleError:
            return value

    def make(self, target: str, when: frozenset[str]) -> None:
        target = target.rstrip("/")
        self.named.add(target)
        while target and target != "/":
            self.made.setdefault(target, []).append(when)
            target = posixpath.dirname(target)

    def write(self, role: str, name: str, directory: str, when: frozenset[str]) -> None:
        self.written += 1
        if any(made <= when for made in self.made.get(directory, [])):
            return
        if directory in SYSTEM:
            self.system.add(directory)
            return
        if (role, name) in BY_HAND:
            self.by_hand.add((role, name))
            return
        self.missing.setdefault(directory, []).append(f"{role}: {name}")


@pytest.mark.parametrize("family", FAMILIES)
def test_every_file_has_a_directory_to_go_to(family: str) -> None:
    found = Destinations(family)
    assert found.written > 100
    assert found.missing == {}


def test_every_exception_is_still_needed() -> None:
    found = [Destinations(family) for family in FAMILIES]
    assert set(BY_HAND) == set().union(*(f.by_hand for f in found))
    assert set(SYSTEM) == set().union(*(f.system for f in found))
