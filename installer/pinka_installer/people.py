"""The lab's researchers in ``host_vars/<machine>.yml``.

The installer writes ``researchers`` and ``researchers_removed`` into the
machine's own file, which git ignores, and never into the tracked
``group_vars/all/main.yml``: bootstrap refuses a checkout with changed files.
Fields the installer does not manage (``shell``, ``keys_file`` and any other
key an operator added) stay as they are. It writes each researcher as one
``- {name: ...}`` line, which bootstrap and ``pinka user`` read too.

An earlier version wrote the list into ``group_vars/all/main.yml``. It is
taken over from there while host_vars has none.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError
from ruamel.yaml.resolver import VersionedResolver

from pinka_installer.answers import Answers, Researcher
from pinka_installer.paths import Paths

DEFAULT_SHELL = "/bin/bash"
# The list group_vars/all/main.yml is published with: nobody's.
PLACEHOLDERS = ("researcher1", "researcher2", "researcher3")
OWN = "ansible/inventory/host_vars/{}.yml"
SHARED = "ansible/group_vars/all/main.yml"
COMMENTS = {
    "researchers": "The lab's researchers, one line each (docs/how-to/manage-researchers.md).",
    "researchers_removed": "Researchers who left: locked, never deleted.",
}


@dataclass(frozen=True)
class People:
    """The researchers a machine has.

    Attributes:
        researchers: The list, without the fields the installer does not manage.
        removed: Those who left.
        entries: Each researcher's whole entry, by name.
        inherited: Whether they are still in ``group_vars/all/main.yml``.
        known: Whether there is a list, be it empty; not with the placeholders.
        sources: The file each name comes from.
        elsewhere: Names that only the file of another machine name has: nobody
            of the lab installed here.
    """

    researchers: list[Researcher]
    removed: list[str]
    entries: dict[str, dict[str, Any]]
    inherited: bool
    known: bool = True
    sources: dict[str, str] = field(default_factory=dict)
    elsewhere: frozenset[str] = frozenset()

    @property
    def active(self) -> list[Researcher]:
        """The lab's, without who is locked: a name in both lists is, as in the play."""
        return [
            r
            for r in self.researchers
            if r.name not in self.removed and r.name not in self.elsewhere
        ]


class PeopleError(ValueError):
    """The researchers of a file cannot be read."""


class _Resolver(VersionedResolver):
    """YAML 1.1 as Ansible's PyYAML reads it: a plain ``y`` or ``n`` is a string."""

    def resolve(self, kind: object, value: object, implicit: object) -> object:
        """A scalar's tag."""
        tag = super().resolve(kind, value, implicit)
        return self.DEFAULT_SCALAR_TAG if value in ("y", "Y", "n", "N") else tag


def _load(path: Path | None) -> dict[str, Any]:
    """A file as Ansible reads it: in YAML 1.1, where ``no`` is false."""
    if path is None or not path.is_file():
        return {}
    loader = YAML(typ="safe", pure=True)
    loader.Resolver = _Resolver
    loader.version = (1, 1)
    try:
        found = loader.load(path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, YAMLError) as exc:
        raise PeopleError(f"{path} cannot be read as YAML: {exc}") from exc
    if not isinstance(found, dict):
        raise PeopleError(f"{path} must hold settings by name")
    return found


def _researcher(entry: Mapping[str, Any]) -> Researcher:
    return Researcher(
        name=str(entry["name"]),
        admin=entry.get("admin") is True,  # as the play's "is true": no string is
        display_name=str(entry.get("display_name", "")),
        grafana=bool(entry.get("grafana", True)),
    )


def current(paths: Paths, machine: str) -> People:
    """The researchers a machine's files name.

    Like Ansible, it takes each of the two lists from host_vars when it is
    there, else from ``group_vars/all/main.yml``.

    Args:
        paths: Installer paths.
        machine: The machine.

    Returns:
        The researchers; the published file's placeholders count as nobody.

    Raises:
        PeopleError: If a file cannot be read, or a list in it is not one of
            researchers, each once, or of names.
    """
    own, shared = _load(paths.host_vars(machine) if machine else None), _load(paths.group_vars_main)
    inherited = "researchers" not in own
    listed = (shared if inherited else own).get("researchers") or []
    removed = (own if "researchers_removed" in own else shared).get("researchers_removed") or []
    source = SHARED if inherited else OWN.format(machine)
    locks = OWN.format(machine) if "researchers_removed" in own else SHARED
    if not isinstance(listed, list) or not all(
        isinstance(r, dict) and r.get("name") for r in listed
    ):
        raise PeopleError(f"researchers in {source} must be a list of {{name: ...}} entries")
    if not isinstance(removed, list):
        raise PeopleError(f"researchers_removed in {locks} must be a list of names")
    entries = {str(r["name"]): dict(r) for r in listed}
    if len(entries) < len(listed):
        raise PeopleError(f"researchers in {source} names somebody twice")
    known = bool(entries) or not inherited
    if inherited and tuple(entries) == PLACEHOLDERS:
        entries, inherited, known = {}, False, False
    return People(
        [_researcher(r) for r in entries.values()],
        [str(n) for n in removed],
        entries,
        inherited,
        known,
        dict.fromkeys(entries, source) | {str(n): locks for n in removed},
    )


def on_host(paths: Paths, machine: str) -> People:
    """The researchers this host has now, for answers that name the machine so.

    The accounts are those of the lab installed here, also when the answers give
    the machine another name. What only the other name's own file says is kept
    apart (``elsewhere``): the answers would replace it.

    Args:
        paths: Installer paths.
        machine: The machine name of the answers.

    Returns:
        The researchers.

    Raises:
        PeopleError: As :func:`current`, for either name.
    """
    other = current(paths, machine)
    installed = paths.installed_machine()
    if installed in ("", machine):
        return other
    lab = current(paths, installed)
    here = {*lab.entries, *lab.removed}
    # A list in group_vars is every machine's, and the lab's own file wins over it.
    found = [] if other.inherited else [r for r in other.researchers if r.name not in here]
    return People(
        [*lab.researchers, *found],
        [*lab.removed, *(n for n in other.removed if n not in here)],
        {r.name: other.entries[r.name] for r in found} | lab.entries,
        lab.inherited,
        lab.known,
        other.sources | lab.sources,
        frozenset(r.name for r in found),
    )


def take_over(answers: Answers, now: People) -> None:
    """Start from the machine's researchers instead of the answers' (modify mode).

    Args:
        answers: The answers.
        now: The host's researchers (:func:`on_host`).
    """
    if now.known:
        answers.researchers, answers.researchers_removed = now.active, list(now.removed)
        return
    answers.researchers = [r for r in answers.researchers if r.name not in now.removed]
    locked = [n for n in now.removed if n not in answers.researchers_removed]
    answers.researchers_removed = [*answers.researchers_removed, *locked]


def conflicts(answers: Answers, now: People) -> list[str]:
    """What the answers would give back, or leave out, compared with the machine now.

    ``pinka user`` and the operator change host_vars, not the answers file or a
    TUI session to resume. So older answers could let somebody back in who was
    locked, give back admin rights, give a Grafana account to somebody who has
    none, or drop somebody who was added. What takes rights away is no conflict:
    the answers say so.

    Args:
        answers: The answers.
        now: The host's researchers (:func:`on_host`).

    Returns:
        One line per researcher; empty when there is none.
    """
    wanted = {r.name: r for r in answers.researchers}
    here = {r.name: r for r in now.researchers}
    where = now.sources
    found = [
        f"{name} is locked on this machine ({where[name]}), and active in the answers"
        for name in sorted(set(wanted) & set(now.removed))
    ]
    found += [
        f"{name} has {right}: false on this machine ({where[name]}), "
        f"and {right}: true in the answers"
        for right in ("admin", "grafana")
        for name, researcher in wanted.items()
        if name in here
        and name not in now.removed
        and getattr(researcher, right)
        and not getattr(here[name], right)
    ]
    found += [
        f"{name} is a researcher on this machine ({where[name]}), "
        "and in neither list of the answers"
        for name in sorted(set(here) - set(wanted) - {*now.removed, *answers.researchers_removed})
    ]
    return found


def locks(answers: Answers, now: People) -> list[str]:
    """Whom the answers lock who is active on the host now.

    Args:
        answers: The answers.
        now: The host's researchers (:func:`on_host`).

    Returns:
        One line per researcher.
    """
    named = set(answers.researchers_removed)
    return [
        f"{r.name} is active on this machine and gets locked" for r in now.active if r.name in named
    ]


def _entry(researcher: Researcher, current: Mapping[str, Any]) -> CommentedMap:
    entry = CommentedMap()
    entry["name"] = researcher.name
    entry["admin"] = researcher.admin
    entry["shell"] = current.get("shell", DEFAULT_SHELL)
    entry["keys_file"] = current.get("keys_file", f"users/{researcher.name}.pub")
    if researcher.display_name:
        entry["display_name"] = researcher.display_name
    if not researcher.grafana:
        entry["grafana"] = False
    for key, value in current.items():
        if key not in entry and key not in ("display_name", "grafana"):
            entry[key] = value
    entry.fa.set_flow_style()
    return entry


def put(doc: CommentedMap, answers: Answers, now: People | None) -> None:
    """Write the researchers into a loaded host_vars file.

    Somebody who was locked stays on record, also where the answers do not
    name them at all: only then does the play lock the account.

    Args:
        doc: The file (round-trip mode).
        answers: The answers.
        now: The host's researchers (:func:`on_host`), for the fields the
            installer does not manage.
    """
    if not answers.researchers:
        return  # the TUI plans before its page on researchers
    entries = now.entries if now is not None else {}
    _replace(doc, "researchers", [_entry(r, entries.get(r.name, {})) for r in answers.researchers])
    named = {*(r.name for r in answers.researchers), *answers.researchers_removed}
    locked = [n for n in now.removed if n not in named] if now is not None else []
    _replace(doc, "researchers_removed", [*answers.researchers_removed, *locked], flow=True)


def _replace(doc: CommentedMap, key: str, items: Sequence[Any], *, flow: bool = False) -> None:
    """Refill a sequence in place, which keeps the comments attached to it."""
    seq = doc.get(key)
    if isinstance(seq, CommentedSeq):
        if list(seq) == list(items) and bool(seq.fa.flow_style()) == flow:
            return
        seq.clear()
        seq.extend(items)
    else:
        seq = CommentedSeq(items)
        doc[key] = seq
        doc.yaml_set_comment_before_after_key(key, before="\n" + COMMENTS[key])
    if flow:
        seq.fa.set_flow_style()
    else:
        seq.fa.set_block_style()
