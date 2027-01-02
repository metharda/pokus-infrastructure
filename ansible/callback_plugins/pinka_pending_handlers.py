# Managed by pinka (ansible/callback_plugins/pinka_pending_handlers.py). Local changes will be overwritten.
"""The handlers and restarts a run still owes, in a file that outlives the run.

Ansible keeps notified handlers in memory only. A run that stops before they
ran (a failed task, a killed process, a power loss) leaves the changed file
in place, and the next run finds it unchanged and notifies nobody: sshd or
the firewall would keep their old settings.

So this callback writes the name of each notification to
``/var/lib/pinka/pending-handlers.json`` when its task starts, which is
before the task changes anything, and takes it out again when the task
changed nothing, or when every handler of that name has succeeded or was
skipped (its ``when``: the unit is not installed). A task or a handler that fails keeps its
name there. Each role with handlers notifies again what earlier runs left
(``ansible/tasks/unreached_handlers.yml``); it finds the names, those of this
run excluded, in the environment variable ``PINKA_UNREACHED_HANDLERS``.

Some services are restarted by a task right after the change, not by a
handler, because what follows needs them. Ansible knows of the change only
from the result of the task that made it, which the next run does not have.
Such a task names the one that acts on its change in its variable
``pinka_then``; the name is kept in the same file, in the same way, until the
task of that name has succeeded. That task asks the filter ``pinka_owed``,
which reads the names from the environment variable ``PINKA_OWED_TASKS``.

It writes nothing in check mode, nor where ``/var/lib/pinka`` does not exist.
A handler or a task that gets another name in a later version is not found
under the old one any more.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ansible.playbook.handler import Handler
from ansible.plugins.callback import CallbackBase

from ansible import context  # type: ignore[attr-defined] # a module mypy does not find

DOCUMENTATION = """
name: pinka_pending_handlers
type: notification
short_description: Keeps the notified handlers and the restarts that have not run yet in a file
description:
  - Writes the notifications whose handlers have not run yet to
    /var/lib/pinka/pending-handlers.json (or the file $PINKA_PENDING_HANDLERS names), so that
    the next run can notify them again after a run that stopped early. Does the same for the tasks
    that other tasks name in pinka_then. Writes nothing in check mode.
requirements:
  - enabled in ansible.cfg (callbacks_enabled)
"""

PENDING_FILE = "/var/lib/pinka/pending-handlers.json"
UNREACHED = "PINKA_UNREACHED_HANDLERS"
OWED = "PINKA_OWED_TASKS"
SCHEMA_VERSION = 1


def _names(value: Any) -> list[str]:
    """A ``notify`` or ``listen`` as Ansible keeps it: nothing, one name or a list."""
    return [str(name) for name in ([value] if isinstance(value, str) else value or [])]


def _notifications(task: Any) -> list[str]:
    """The names a task notifies; a template's names are in the file already."""
    return [name for name in _names(task.notify) if "{{" not in name]


def _then(task: Any) -> list[str]:
    """The names of the tasks that act on a task's change (``vars: {pinka_then: ...}``)."""
    return _names((task.vars or {}).get("pinka_then"))


class CallbackModule(CallbackBase):  # type: ignore[misc] # ansible ships no type hints
    """The ``pinka_pending_handlers`` notification callback."""

    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "notification"
    CALLBACK_NAME = "pinka_pending_handlers"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self, display: Any = None) -> None:
        """Read what earlier runs left.

        Args:
            display: Ansible's display object.
        """
        super().__init__(display=display)
        self._path = Path(os.environ.get("PINKA_PENDING_HANDLERS") or PENDING_FILE)
        self._check = bool(context.CLIARGS.get("check"))
        self._pending: list[str] = []
        self._owed: list[str] = []
        self._read()
        self._pass_on(self._pending)
        self._pass_on_owed()
        # By task: the names it added when it started.
        self._added: dict[str, list[str]] = {}
        self._added_tasks: dict[str, list[str]] = {}
        # By notification: the handlers of this flush that have not succeeded yet.
        self._outstanding: dict[str, set[str]] = {}

    def _read(self) -> None:
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
            handlers = document["handlers"]
            # Not there in a file written before this list existed.
            tasks = document.get("tasks", [])
            if not isinstance(handlers, list) or not isinstance(tasks, list):
                raise TypeError("handlers or tasks is not a list")
            self._pending = [str(name) for name in handlers]
            self._owed = [str(name) for name in tasks]
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as error:
            self._display.warning(
                f"{self._path} cannot be read ({error}): handlers and restarts an earlier run did"
                " not reach are not known"
            )

    def _pass_on(self, unreached: list[str]) -> None:
        """Tell the roles what earlier runs left and this one has not run yet."""
        self._unreached = unreached
        os.environ[UNREACHED] = json.dumps(unreached)

    def _pass_on_owed(self) -> None:
        """Tell the tasks that act on a change which of them are due."""
        os.environ[OWED] = json.dumps(self._owed)

    def _write(self) -> None:
        if not self._path.parent.is_dir():
            return
        document = {
            "schema_version": SCHEMA_VERSION,
            "handlers": self._pending,
            "tasks": self._owed,
        }
        new = self._path.with_name(self._path.name + ".new")
        try:
            descriptor = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(document, indent=2) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            new.replace(self._path)
            directory = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as error:
            self._display.warning(
                f"{self._path} cannot be written ({error}): if this run stops early, the next one"
                " does not know these handlers and restarts:"
                f" {', '.join([*self._pending, *self._owed]) or 'none'}"
            )

    def _forget(self, names: list[str]) -> None:
        kept = [name for name in self._pending if name not in names]
        if kept != self._pending:
            self._pending = kept
            self._pass_on([name for name in self._unreached if name not in names])
            self._write()

    def v2_playbook_on_start(self, playbook: Any) -> None:
        """Say which restarts an earlier run left; the roles do so for their handlers.

        Args:
            playbook: Unused.
        """
        if self._owed:
            self._display.display(
                "An earlier run stopped after a change and before these tasks acted on it; they do"
                f" so when this run reaches them: {', '.join(self._owed)}."
            )

    def _settle(self, names: list[str]) -> None:
        kept = [name for name in self._owed if name not in names]
        if kept != self._owed:
            self._owed = kept
            self._pass_on_owed()
            self._write()

    def v2_playbook_on_task_start(self, task: Any, is_conditional: bool) -> None:
        """A task starts: note what it notifies and owes before it changes anything.

        Args:
            task: The task.
            is_conditional: Unused.
        """
        if self._check:
            return
        added = [name for name in _notifications(task) if name not in self._pending]
        if added:
            self._added[str(task._uuid)] = added
            self._pending = [*self._pending, *added]
        owed = [name for name in _then(task) if name not in self._owed]
        if owed:
            self._added_tasks[str(task._uuid)] = owed
            self._owed = [*self._owed, *owed]
            self._pass_on_owed()
        if added or owed:
            self._write()

    def v2_playbook_on_notify(self, handler: Any, host: Any) -> None:
        """A flush has chosen a handler: it now answers for its name and its topics.

        Args:
            handler: The handler.
            host: Unused.
        """
        if self._check:
            return
        for name in {str(handler.name), *_names(handler.listen)}:
            if name in self._pending:
                self._outstanding.setdefault(name, set()).add(str(handler._uuid))

    def _handler_succeeded(self, handler: str) -> None:
        done = []
        for name, handlers in list(self._outstanding.items()):
            handlers.discard(handler)
            if not handlers:
                del self._outstanding[name]
                done.append(name)
        self._forget(done)

    def _task_succeeded(self, task: Any, changed: bool) -> None:
        if self._check:
            return
        if isinstance(task, Handler):
            self._handler_succeeded(str(task._uuid))
            return
        added = self._added.pop(str(task._uuid), [])
        owed = self._added_tasks.pop(str(task._uuid), [])
        if not changed:
            self._forget(added)
            self._settle(owed)

    def v2_runner_on_ok(self, result: Any) -> None:
        """A task or a handler succeeded.

        Args:
            result: Its result.
        """
        self._task_succeeded(result.task, bool(result.is_changed()))
        if not self._check and not isinstance(result.task, Handler):
            self._settle([str(result.task.name)])

    def v2_runner_on_skipped(self, result: Any) -> None:
        """A task or a handler was skipped.

        Args:
            result: Its result.
        """
        self._task_succeeded(result.task, changed=False)
