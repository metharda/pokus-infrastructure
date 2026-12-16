"""Results of the full-install test on real machines (``tests/real-machine/results.yml``).

The test installs the lab on a machine from scratch (resumed after a restart of
WSL or the machine where bootstrap asks for one), runs bootstrap a second time,
which must change nothing, and then ``pinka doctor --smoke``. Each run comes
back as a result file, which ``make record-real-machine`` adds to the results;
nobody edits them by hand. The support matrix's pending verification of the
environments ``baremetal`` and ``wsl2`` follows the latest result of the role
that tests each (:func:`latest`).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import yaml

from pinka_platform import loader
from pinka_test_distros.results import is_date

HEADER = (
    "# Managed by pinka (tests/real-machine/results.yml). Written by `make record-real-machine`.\n"
    "#\n"
    "# Every result of the full-install test on real machines, in the order they were\n"
    "# recorded; commit it after a recording. The support matrix's pending verification\n"
    "# of the environments baremetal and wsl2 is generated from the latest result on a\n"
    "# bare-metal host and on a WSL2 host (make generate); other roles are kept but not\n"
    "# counted.\n"
)
# The roles a machine plays in the test, with the environments preflight can
# detect there. A GPU host is one of the other three with a GPU.
ROLES: dict[str, tuple[str, ...]] = {
    "bare-metal-host": ("baremetal",),
    "wsl2-host": ("wsl2",),
    "vm-host": ("vm",),
    "gpu-host": ("baremetal", "wsl2", "vm"),
}
# The role whose results decide an environment's pending verification.
COUNTED_ROLES = {"baremetal": "bare-metal-host", "wsl2": "wsl2-host"}
# flaky: passed only on a retry, so it does not count as passed. A test that
# was not run, or that its environment could not finish, has no result.
RESULTS = ("passed", "failed", "flaky")
FIELDS = ("commit", "tree", "role", "environment", "tested_on", "result")
HASH_RE = re.compile(r"[0-9a-f]{40}")


class Commit(NamedTuple):
    """What a result is checked against: its commit's tree and day.

    Attributes:
        tree: The tree hash.
        day: The UTC day it was committed (``YYYY-MM-DD``).
    """

    tree: str
    day: str


def check(record: object, where: str) -> dict[str, str]:
    """Check one result.

    Args:
        record: The result as its file holds it.
        where: What to name in an error.

    Returns:
        The record, its fields in the order of :data:`FIELDS`.

    Raises:
        ValueError: If a field is missing, unknown or malformed, or the role
            does not test the environment.
    """
    if not isinstance(record, dict):
        raise ValueError(f"{where}: not a mapping of {', '.join(FIELDS)}")
    if set(record) != set(FIELDS):
        missing = [f for f in FIELDS if f not in record]
        unknown = sorted(repr(k) for k in record if k not in FIELDS)
        raise ValueError(
            f"{where}: the fields are {', '.join(FIELDS)};"
            f" missing: {', '.join(missing) or 'none'}; unknown: {', '.join(unknown) or 'none'}"
        )
    for name in ("commit", "tree"):
        value = record[name]
        if not isinstance(value, str) or not HASH_RE.fullmatch(value):
            raise ValueError(f"{where}: {name} is not a full hash (40 hex digits): {value!r}")
    role, environment = record["role"], record["environment"]
    if not isinstance(role, str) or role not in ROLES:
        raise ValueError(f"{where}: role is none of {', '.join(ROLES)}: {role!r}")
    if environment not in ROLES[role]:
        raise ValueError(
            f"{where}: a {role} has the environment {' or '.join(ROLES[role])}, not {environment!r}"
        )
    day = record["tested_on"]
    if not isinstance(day, str) or not is_date(day):
        raise ValueError(f"{where}: tested_on is not a date (YYYY-MM-DD, quoted): {day!r}")
    if record["result"] not in RESULTS:
        raise ValueError(
            f"{where}: result is none of {', '.join(RESULTS)} (a test that was not run or"
            f" that its environment could not finish has no result to record): {record['result']!r}"
        )
    return {name: record[name] for name in FIELDS}


def load(path: Path) -> list[dict[str, str]]:
    """Read the results.

    Args:
        path: ``tests/real-machine/results.yml``.

    Returns:
        One record per result, in the order they were recorded.

    Raises:
        ValueError: If it is not YAML, has another schema version or other keys,
            or holds a result :func:`check` refuses.
    """
    data = _read(path)
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError(f"{path}: schema_version 1 expected")
    if set(data) != {"schema_version", "results"} or not isinstance(data["results"], list):
        raise ValueError(f"{path}: schema_version and the list results expected, nothing else")
    return [check(record, f"{path}: result {n}") for n, record in enumerate(data["results"], 1)]


def _read(path: Path) -> object:
    """Read a YAML file without anchors, aliases, duplicate or non-string keys."""
    try:
        return loader.parse(path.read_text(encoding="utf-8"))
    except (
        yaml.YAMLError,  # and what PyYAML's constructors raise on a malformed value:
        ArithmeticError,
        AttributeError,
        LookupError,
        RecursionError,
        TypeError,
        ValueError,  # text that is not UTF-8, too
    ) as exc:
        raise ValueError(f"{path}: not the YAML expected: {' '.join(str(exc).split())}") from exc


def record(
    path: Path, result_file: Path, commit_of: Callable[[str], Commit | None], today: str
) -> dict[str, str]:
    """Add the result of a result file after every earlier one; none is replaced.

    The newest day decides (:func:`latest`), so a day that cannot be true, after
    today or before the commit was made, is refused. So is a ``passed`` result
    that is there already: recorded again after a failed run of that day, it
    would count as a later pass. A repeated ``failed`` or ``flaky`` result is
    added, since it can be a later run that failed again.

    Args:
        path: ``tests/real-machine/results.yml``.
        result_file: The file the test returned.
        commit_of: Looks up a commit of this repository by its full hash; None
            for one it does not have.
        today: The UTC day (``YYYY-MM-DD``).

    Returns:
        The added record.

    Raises:
        ValueError: If the result is refused, does not fit its commit, or is a
            ``passed`` one recorded already.
        OSError: If a file cannot be read or written.
    """
    new = check(_read(result_file), str(result_file))
    commit = commit_of(new["commit"])
    if commit is None:
        raise ValueError(f"{result_file}: this repository has no commit {new['commit']}")
    if commit.tree != new["tree"]:
        raise ValueError(
            f"{result_file}: the tree of commit {new['commit']} is {commit.tree}, not the"
            f" file's {new['tree']}"
        )
    if not commit.day <= new["tested_on"] <= today:
        raise ValueError(
            f"{result_file}: tested_on {new['tested_on']} is not between the day of the commit"
            f" ({commit.day}) and today ({today}), both UTC"
        )
    earlier = load(path)
    if new["result"] == "passed" and new in earlier:
        raise ValueError(
            f"{result_file}: this passed result is recorded already; it is not added again"
        )
    body = yaml.safe_dump(
        {"schema_version": 1, "results": [*earlier, new]},
        sort_keys=False,
        default_flow_style=False,
    )
    path.write_text(HEADER + body, encoding="utf-8")
    return new


def latest(records: list[dict[str, str]], environment: str) -> dict[str, str] | None:
    """The latest result that counts for an environment.

    The newest ``tested_on`` among the results of the role that tests it
    (:data:`COUNTED_ROLES`); of results of the same day, the one recorded last.

    Args:
        records: Every result (:func:`load`).
        environment: ``baremetal`` or ``wsl2``.

    Returns:
        The record, or None without one.
    """
    found: dict[str, str] | None = None
    for item in records:
        if item["role"] != COUNTED_ROLES[environment]:
            continue
        if found is None or item["tested_on"] >= found["tested_on"]:
            found = item
    return found
