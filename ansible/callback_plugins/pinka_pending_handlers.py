# Managed by pinka (ansible/callback_plugins/pinka_pending_handlers.py). Local changes will be overwritten.
"""The handlers a run still owes, in a file that outlives the run.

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

It writes nothing in check mode, nor where ``/var/lib/pinka`` does not exist.
A handler that gets another name in a later version is not found under the
old one any more.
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
short_description: Keeps the notified handlers that have not run yet in a file
description:
  - Writes the notifications whose handlers have not run yet to
    /var/lib/pinka/pending-handlers.json (or the file $PINKA_PENDING_HANDLERS names), so that
    the next run can notify them again after a run that stopped early. Writes nothing in check mode.
requirements:
  - enabled in ansible.cfg (callbacks_enabled)
"""

PENDING_FILE = "/var/lib/pinka/pending-handlers.json"
UNREACHED = "PINKA_UNREACHED_HANDLERS"
SCHEMA_VERSION = 1


def _names(value: Any) -> list[str]:
    """A ``notify`` or ``listen`` as Ansible keeps it: nothing, one name or a list."""
    return [str(name) for name in ([value] if isinstance(value, str) else value or [])]


def _notifications(task: Any) -> list[str]:
    """The names a task notifies; a template's names are in the file already."""
    return [name for name in _names(task.notify) if "{{" not in name]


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
        self._pending: list[str] = self._read()
        self._pass_on(self._pending)
        # By task: the names it added when it started.
        self._added: dict[str, list[str]] = {}
        # By notification: the handlers of this flush that have not succeeded yet.
        self._outstanding: dict[str, set[str]] = {}

    def _read(self) -> list[str]:
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
            names = document["handlers"]
            if not isinstance(names, list):
                raise TypeError("handlers is not a list")
            return [str(name) for name in names]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError) as error:
            self._display.warning(
                f"{self._path} cannot be read ({error}): handlers an earlier run did not reach"
                " are not known"
            )
            return []

    def _pass_on(self, unreached: list[str]) -> None:
        """Tell the roles what earlier runs left and this one has not run yet."""
        self._unreached = unreached
        os.environ[UNREACHED] = json.dumps(unreached)

    def _write(self) -> None:
        if not self._path.parent.is_dir():
            return
        document = {"schema_version": SCHEMA_VERSION, "handlers": self._pending}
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
                f" does not know these handlers: {', '.join(self._pending) or 'none'}"
            )

    def _forget(self, names: list[str]) -> None:
        kept = [name for name in self._pending if name not in names]
        if kept != self._pending:
            self._pending = kept
            self._pass_on([name for name in self._unreached if name not in names])
            self._write()

    def v2_playbook_on_task_start(self, task: Any, is_conditional: bool) -> None:
        """A task starts: note what it notifies before it changes anything.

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
        if not changed:
            self._forget(added)

    def v2_runner_on_ok(self, result: Any) -> None:
        """A task or a handler succeeded.

        Args:
            result: Its result.
        """
        self._task_succeeded(result.task, bool(result.is_changed()))

    def v2_runner_on_skipped(self, result: Any) -> None:
        """A task or a handler was skipped.

        Args:
            result: Its result.
        """
        self._task_succeeded(result.task, changed=False)
