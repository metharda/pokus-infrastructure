"""Handlers that a run did not reach run in the next one.

Real ansible-playbook runs of a small role against localhost, with the
callback, the filter and the shared tasks the roles import. The role's files are
in the test's folder and its handlers append their name to a log there.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pinka_pending_handlers
import pytest

import pinka
from ansible_testlib import ANSIBLE, ROLES, load_yaml, role_names

NOTE = "Notify the handlers an earlier run did not reach"
SHARED = ANSIBLE / "tasks" / "unreached_handlers.yml"
TASKS = """
- name: First
  ansible.builtin.import_tasks: ../../../tasks/unreached_handlers.yml
  vars:
    pinka_unreached_among: "{{ among | default('[]') | from_json }}"
  when: here | default(true) | bool

- name: Write one
  ansible.builtin.copy:
    content: "{{ text | default('new') }}"
    dest: "{{ base }}/one"
    mode: "0600"
  notify: Topic

- name: Flush
  ansible.builtin.meta: flush_handlers
  when: flush | default(false) | bool

- name: Write two
  ansible.builtin.copy:
    content: "{{ item }}"
    dest: "{{ base }}/two-{{ item }}"
    mode: "0600"
  loop: [a, b]
  notify: [Plain, Topic]

- name: Nothing to do
  ansible.builtin.debug:
    msg: never
  when: false
  notify: Other

- name: Stop here
  ansible.builtin.shell: "{{ stop | default('true') }}"
  changed_when: false
"""
HANDLERS = """
- name: Check
  ansible.builtin.shell: "test ! -e {{ base }}/broken && echo check >> {{ base }}/log"
  changed_when: false
  listen: Topic

- name: Reload
  ansible.builtin.shell: "test ! -e {{ base }}/no-reload && echo reload >> {{ base }}/log"
  changed_when: false
  listen: Topic

- name: Plain
  ansible.builtin.shell: "echo plain >> {{ base }}/log"
  changed_when: false
  when: not (absent | default(false) | bool)

- name: Other
  ansible.builtin.shell: "echo other >> {{ base }}/log"
  changed_when: false
"""
PLAY = """
- name: Play
  hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - name: The role
      ansible.builtin.import_role:
        name: demo
    - name: The role once more, as the firewall role applies ssh again
      ansible.builtin.include_role:
        name: demo
      when: twice | default(false) | bool
"""
PART = """
- name: The part
  ansible.builtin.include_tasks: part.yml
"""
FROM = """
- name: Play
  hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - name: One part of the role
      ansible.builtin.include_role:
        name: demo
        tasks_from: part
"""


class Lab:
    """A play with one role, its files and the record of pending handlers.

    Args:
        base: The test's folder.
        part: The role's tasks are in part.yml, which its main.yml includes.
    """

    def __init__(self, base: Path, part: bool = False) -> None:
        self.base = base
        self.state = base / "state"
        self.state.mkdir()
        self.pending = self.state / "pending-handlers.json"
        self.log = base / "log"
        role = base / "play" / "roles" / "demo"
        for name, text in (("tasks", TASKS), ("handlers", HANDLERS)):
            (role / name).mkdir(parents=True)
            (role / name / "main.yml").write_text(text, encoding="utf-8")
        if part:
            (role / "tasks" / "main.yml").rename(role / "tasks" / "part.yml")
            (role / "tasks" / "main.yml").write_text(PART, encoding="utf-8")
        (base / "play" / "tasks").mkdir()
        (base / "play" / "tasks" / SHARED.name).write_text(
            SHARED.read_text(encoding="utf-8"), encoding="utf-8"
        )
        (base / "play" / "site.yml").write_text(PLAY, encoding="utf-8")

    def command(self, *options: str, **variables: str) -> dict[str, Any]:
        """The arguments of subprocess for one run.

        Args:
            options: Options of ansible-playbook.
            variables: The play's variables.

        Returns:
            ``args`` and ``env``.
        """
        extra = {"base": str(self.base), **variables}
        return {
            "args": [
                str(Path(sys.executable).with_name("ansible-playbook")),
                "-i",
                "localhost,",
                "-e",
                json.dumps(extra),
                *options,
                str(self.base / "play" / "site.yml"),
            ],
            "env": {
                **os.environ,
                "ANSIBLE_HOME": str(self.base / "home"),
                "ANSIBLE_CONFIG": str(self.base / "none.cfg"),
                "ANSIBLE_CALLBACK_PLUGINS": str(ANSIBLE / "callback_plugins"),
                "ANSIBLE_CALLBACKS_ENABLED": "pinka_pending_handlers",
                "ANSIBLE_FILTER_PLUGINS": str(ANSIBLE / "filter_plugins"),
                "ANSIBLE_LOCALHOST_WARNING": "False",
                "ANSIBLE_PYTHON_INTERPRETER": sys.executable,
                "PINKA_PENDING_HANDLERS": str(self.pending),
            },
        }

    def run(self, *options: str, ok: bool = True, **variables: str) -> str:
        """Run the play.

        Args:
            options: Options of ansible-playbook.
            ok: Whether the run is to succeed.
            variables: The play's variables.

        Returns:
            Everything it printed.
        """
        done = subprocess.run(
            **self.command(*options, **variables), capture_output=True, text=True, check=False
        )
        output = f"{done.stdout}{done.stderr}"
        assert (done.returncode == 0) is ok, output
        return output

    def names(self) -> list[str] | None:
        """The names on record (None: no file)."""
        if not self.pending.exists():
            return None
        document = json.loads(self.pending.read_text(encoding="utf-8"))
        assert document["schema_version"] == 1
        names = document["handlers"]
        assert isinstance(names, list)
        return names

    def handled(self) -> list[str]:
        """The handlers that ran since the last call."""
        lines = self.log.read_text(encoding="utf-8").split() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return lines


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def test_a_failed_task_leaves_its_handlers_to_the_next_run(lab: Lab) -> None:
    lab.run(ok=False, stop="false")
    assert lab.handled() == []
    assert lab.names() == ["Topic", "Plain"]
    assert lab.pending.stat().st_mode & 0o777 == 0o600
    # Every file is as it should be, so only the record brings the handlers back.
    output = lab.run()
    assert (
        "before these handlers of demo ran; this run notifies them again: Topic, Plain." in output
    )
    assert lab.handled() == ["check", "reload", "plain"]
    assert lab.names() == []
    # And a third run changes nothing.
    output = lab.run()
    assert "changed=0" in output and "An earlier run" not in output
    assert lab.handled() == []
    assert list(lab.state.iterdir()) == [lab.pending]


def test_a_killed_run_leaves_its_handlers_to_the_next_run(lab: Lab) -> None:
    started = lab.base / "started"
    with subprocess.Popen(
        **lab.command(stop=f"touch {started}; sleep 60"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as run:
        for _ in range(600):
            if started.exists():
                break
            time.sleep(0.1)
        os.killpg(run.pid, 9)
    assert started.exists() and lab.handled() == []
    assert lab.names() == ["Topic", "Plain"]
    lab.run()
    assert lab.handled() == ["check", "reload", "plain"]
    assert lab.names() == []


def test_a_failed_handler_stays_on_record_with_those_after_it(lab: Lab) -> None:
    (lab.base / "broken").touch()
    lab.run(ok=False)
    assert lab.handled() == []
    assert lab.names() == ["Topic", "Plain"]
    # As long as it fails, it stays, and nothing after it runs.
    lab.run(ok=False)
    assert lab.handled() == []
    assert lab.names() == ["Topic", "Plain"]
    (lab.base / "broken").unlink()
    lab.run()
    assert lab.handled() == ["check", "reload", "plain"]
    assert lab.names() == []


def test_a_topic_stays_on_record_until_its_last_handler_succeeded(lab: Lab) -> None:
    (lab.base / "no-reload").touch()
    lab.run(ok=False)
    assert lab.handled() == ["check"]
    assert lab.names() == ["Topic", "Plain"]
    (lab.base / "no-reload").unlink()
    lab.run()
    assert lab.handled() == ["check", "reload", "plain"]
    assert lab.names() == []


def test_a_task_that_fails_after_a_change_keeps_its_handlers(lab: Lab) -> None:
    (lab.base / "two-b").mkdir()  # the loop writes two-a, then fails at two-b
    lab.run(ok=False)
    assert (lab.base / "two-a").is_file() and lab.handled() == []
    (lab.base / "two-b").rmdir()
    (lab.base / "two-b").write_text("b", encoding="utf-8")
    (lab.base / "two-b").chmod(0o600)
    lab.run()
    assert lab.handled() == ["check", "reload", "plain"]
    assert lab.names() == []


def test_a_flush_in_the_middle_leaves_only_what_came_after_it(lab: Lab) -> None:
    lab.run(ok=False, flush="true", stop="false")
    assert lab.handled() == ["check", "reload"]
    assert lab.names() == ["Plain", "Topic"]
    # The role applied again after the flush has nothing of an earlier run left.
    output = lab.run(flush="true", twice="true")
    assert output.count("An earlier run stopped") == 1
    assert lab.handled() == ["check", "reload", "plain"]
    assert lab.names() == []


def test_a_role_can_notify_some_of_them_and_keeps_the_rest(lab: Lab) -> None:
    lab.run(ok=False, stop="false")
    lab.run(among='["Plain"]')
    assert lab.handled() == ["plain"]
    assert lab.names() == ["Topic"]
    lab.run(here="false")
    assert lab.handled() == []
    assert lab.names() == ["Topic"]
    lab.run()
    assert lab.handled() == ["check", "reload"]
    assert lab.names() == []


@pytest.mark.parametrize("entry", ["include_tasks", "tasks_from"])
def test_a_file_the_role_includes_notifies_them_too(tmp_path: Path, entry: str) -> None:
    lab = Lab(tmp_path, part=True)
    if entry == "tasks_from":
        (tmp_path / "play" / "site.yml").write_text(FROM, encoding="utf-8")
    lab.run(ok=False, stop="false")
    assert lab.handled() == []
    lab.run()
    assert lab.handled() == ["check", "reload", "plain"]
    assert lab.names() == []


def test_a_handler_with_nothing_to_do_here_leaves_the_record(lab: Lab) -> None:
    lab.run(ok=False, stop="false")
    lab.run(absent="true")
    assert lab.handled() == ["check", "reload"]
    assert lab.names() == []


def test_a_clean_run_leaves_nothing_on_record(lab: Lab) -> None:
    # The second time, the role's own notifications are still open: no earlier run's.
    assert "An earlier run" not in lab.run(twice="true")
    assert lab.handled() == ["check", "reload", "plain"]
    assert lab.names() == []
    # A change of one file notifies its own handlers only.
    lab.run(text="newer", twice="true")
    assert lab.handled() == ["check", "reload"]
    assert lab.names() == []


def test_check_mode_says_it_and_writes_nothing(lab: Lab) -> None:
    lab.run("--check")
    assert lab.names() is None
    lab.run(ok=False, stop="false")
    before = lab.pending.read_bytes()
    assert "notifies them again: Topic, Plain." in lab.run("--check")
    assert lab.handled() == []
    assert lab.pending.read_bytes() == before


def test_nothing_is_written_where_the_state_directory_is_missing(lab: Lab) -> None:
    lab.state.rmdir()
    lab.run()
    assert lab.handled() == ["check", "reload", "plain"]
    assert not lab.state.exists()


def test_a_link_in_place_of_the_new_file_is_not_followed(lab: Lab) -> None:
    other = lab.base / "other"
    other.write_text("theirs", encoding="utf-8")
    (lab.state / "pending-handlers.json.new").symlink_to(other)
    output = lab.run()
    assert "cannot be written" in output.replace("\n", " ")
    assert other.read_text(encoding="utf-8") == "theirs"
    assert lab.names() is None


@pytest.mark.parametrize(
    "text", ["", "{", "[]", '{"handlers": 3}', '{"handlers": "ab"}', '{"schema_version": 1}']
)
def test_a_file_that_cannot_be_read_is_named_and_written_anew(lab: Lab, text: str) -> None:
    lab.pending.write_text(text, encoding="utf-8")
    output = lab.run()
    assert "cannot be read" in output.replace("\n", " ")
    assert lab.handled() == ["check", "reload", "plain"]
    assert lab.names() == []


def test_the_filter_names_what_the_role_knows() -> None:
    noted = json.dumps(["Plain", "Gone", "Topic", "Reload"])
    assert pinka.unreached_handlers(noted, HANDLERS) == ["Plain", "Topic", "Reload"]
    assert pinka.unreached_handlers(noted, HANDLERS, ["Reload", "Plain", "Gone"]) == [
        "Plain",
        "Reload",
    ]
    assert pinka.unreached_handlers("", HANDLERS) == []
    assert pinka.unreached_handlers("[]", HANDLERS) == []


def notifying_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found = []
    for task in tasks:
        for part in ("block", "rescue", "always"):
            found += notifying_tasks(task.get(part, []))
        if "notify" in task:
            found.append(task)
    return found


ROLES_WITH_HANDLERS = [r for r in role_names() if (ROLES / r / "handlers" / "main.yml").is_file()]


IMPORT = ("ansible.builtin.import_tasks", "../../../tasks/unreached_handlers.yml")
FLUSH = ("ansible.builtin.meta", "flush_handlers")
# Where a role notifies what earlier runs left: file, place in it, which handlers (none: all) and
# the condition. The docker role's handler is for a Docker Engine pinka installed only; provider_vm
# uses provider_baremetal's files one by one.
PLACES: dict[str, list[tuple[str, int, list[str], str | None]]] = {
    "docker": [("install.yml", 0, [], None)],
    "firewall": [
        # Its handler has no condition of its own: elsewhere firewalld may be stopped or gone.
        ("main.yml", 0, ["Reload firewalld"], "pinka_firewall_backend == 'firewalld'"),
        (
            "main.yml",
            -1,
            ["Reload the pinka nftables table", "Restart the Docker-Incus compatibility unit"],
            None,
        ),
    ],
    "provider_baremetal": [
        ("nvidia.yml", 0, ["Rebuild the initramfs"], None),
        ("power.yml", 0, ["Reload systemd for the power policy"], None),
    ],
}


def flat(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tasks and those of their blocks."""
    found = []
    for task in tasks:
        found.append(task)
        for part in ("block", "rescue", "always"):
            found += flat(task.get(part) or [])
    return found


@pytest.mark.parametrize("role", ROLES_WITH_HANDLERS)
def test_every_role_with_handlers_notifies_what_earlier_runs_left(role: str) -> None:
    places = PLACES.get(role, [("main.yml", 0, [], None)])
    named: list[str] = []
    for file, index, among, when in places:
        task = dict(load_yaml(ROLES / role / "tasks" / file)[index])
        assert task.pop("name").startswith("Notify the ")
        expected: dict[str, Any] = dict([IMPORT])
        if among:
            expected["vars"] = {"pinka_unreached_among": among}
        if when:
            expected["when"] = when
        assert task == expected, (file, index)
        named += among
    # Every handler of a role that names them, each in one place.
    assert not named or sorted(named) == sorted(h["name"] for h in own_handlers(role))
    # Nowhere else, above all not in a file included by a name made of facts.
    tasks = {
        path.name: flat(load_yaml(path) or []) for path in (ROLES / role / "tasks").glob("*.yml")
    }
    files = [name for name, found in tasks.items() for task in found if IMPORT in task.items()]
    assert sorted(files) == sorted(file for file, _, _, _ in places)
    included = {
        task.get("ansible.builtin.include_tasks") for found in tasks.values() for task in found
    }
    assert set(files) <= {"main.yml"} | included


def test_firewalld_has_its_new_zones_before_it_uses_them() -> None:
    tasks = load_yaml(ROLES / "firewall" / "tasks" / "firewalld.yml")
    assert [i for i, task in enumerate(flat(tasks)) if FLUSH in task.items()] == [1]
    assert tasks[0]["name"] == "Create the pinka zones"
    assert tasks[0]["notify"] == "Reload firewalld"
    assert dict([("name", tasks[1]["name"]), FLUSH]) == tasks[1]  # without a condition


def reached(role: str, file: str) -> list[dict[str, Any]]:
    """The tasks of a role's file and of the files it includes by a literal name."""
    found: list[dict[str, Any]] = []
    for task in flat(load_yaml(ROLES / role / "tasks" / file) or []):
        found.append(task)
        for kind in ("ansible.builtin.include_tasks", "ansible.builtin.import_tasks"):
            name = task.get(kind, "")
            if name and "{{" not in name and "/" not in name:
                found += reached(role, name)
    return found


def entries(tasks: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Role and file of each ``tasks_from``."""
    found = []
    for task in tasks:
        for part in ("block", "rescue", "always", "tasks", "pre_tasks", "post_tasks"):
            found += entries(task.get(part) or [])
        for kind in ("ansible.builtin.include_role", "ansible.builtin.import_role"):
            if "tasks_from" in task.get(kind, {}):
                found.append((task[kind]["name"], task[kind]["tasks_from"] + ".yml"))
    return found


def test_another_entry_into_a_role_notifies_what_earlier_runs_left_too() -> None:
    texts = [load_yaml(path) for path in [*ANSIBLE.glob("*.yml"), *ROLES.glob("*/tasks/*.yml")]]
    found = {entry for tasks in texts if isinstance(tasks, list) for entry in entries(tasks)}
    checked = set()
    for role, file in found:
        if role not in ROLES_WITH_HANDLERS:
            continue
        tasks = reached(role, file)
        if any("notify" in task for task in tasks):
            checked.add((role, file))
            # site.yml runs the whole firewall role before it.
            assert (role, file) == ("firewall", "install_path.yml") or any(
                IMPORT in task.items() for task in tasks
            ), (role, file)
    assert ("provider_baremetal", "power.yml") in checked
    assert ("provider_baremetal", "nvidia.yml") in checked


def test_the_initramfs_is_rebuilt_after_the_driver_and_before_a_reboot_is_asked_for() -> None:
    tasks = load_yaml(ROLES / "provider_baremetal" / "tasks" / "nvidia.yml")
    names = [task["name"] for task in tasks]
    flush = names.index("Rebuild the initramfs now")
    assert dict([("name", names[flush]), FLUSH]) == tasks[flush]  # without a condition
    assert names.index("Install the NVIDIA driver") < flush
    assert flush < names.index("Check the Machine Owner Key enrollment")
    main = load_yaml(ROLES / "provider_baremetal" / "tasks" / "main.yml")
    assert not any(FLUSH in task.items() for task in main)


def own_handlers(role: str) -> list[dict[str, Any]]:
    handlers = load_yaml(ROLES / role / "handlers" / "main.yml")
    assert isinstance(handlers, list)
    return handlers


def test_the_callback_knows_every_notification() -> None:
    """Names as they are in the file, each of one role, and no handler behind two."""
    owners: dict[str, str] = {}
    topics = set()
    for role in ROLES_WITH_HANDLERS:
        for handler in own_handlers(role):
            listen = handler.get("listen", [])
            for name in {handler["name"], *([listen] if isinstance(listen, str) else listen)}:
                # Of two handlers with one name Ansible runs the last, with its role's own `when`.
                assert owners.setdefault(name, role) == role, name
            if listen:
                topics.add(handler["name"])
    for role in role_names():
        for path in sorted((ROLES / role / "tasks").glob("*.yml")):
            for task in notifying_tasks(load_yaml(path) or []):
                notify = task["notify"]
                for name in [notify] if isinstance(notify, str) else notify:
                    assert owners[name] == role, (path, name)
                    # Notified by its own name, a topic's handler would answer for the topic.
                    assert name not in topics, (path, name)


# Units of the distribution's or a vendor's packages, there whenever the role notifies them.
PACKAGED = {"docker.service", "firewalld", "nvidia-cdi-refresh.service"}


@pytest.mark.parametrize("role", ROLES_WITH_HANDLERS)
def test_a_handler_skips_a_unit_that_is_not_installed(role: str) -> None:
    """It may be notified before this run writes the unit, or on a node without it."""
    for handler in own_handlers(role):
        unit = handler.get("ansible.builtin.systemd_service", {}).get("name")
        if unit is None or unit in PACKAGED or unit == "{{ pinka_service_names.ssh }}":
            continue
        variable = unit.removeprefix("{{ ").removesuffix(" }}")
        path = f"'/etc/systemd/system/{unit}'"
        if variable != unit:
            path = f"('/etc/systemd/system/' ~ {variable})"
        assert f"{path} is exists" in handler["when"], handler["name"]


def test_the_callback_is_enabled_and_passes_the_names_to_the_task() -> None:
    config = (ANSIBLE / "ansible.cfg").read_text(encoding="utf-8")
    assert "\ncallbacks_enabled = pinka_events, pinka_pending_handlers\n" in config
    (task,) = load_yaml(SHARED)
    assert task["name"] == NOTE
    assert f"'{pinka_pending_handlers.UNREACHED}'" in task["vars"]["pinka_unreached"]
    assert pinka_pending_handlers.PENDING_FILE == "/var/lib/pinka/pending-handlers.json"
