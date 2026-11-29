"""The CI skip list: which tests may skip, or fail or pass against their mark, in CI, and why.

``ci_skips.json`` names every test that may skip in CI, with the run it skips
in (``pytest``, or ``py39`` and ``py314`` for the unittest runs of ``make
test-py39`` and ``make test-py314``) and its
reason. An entry's ``kind`` says what the test may do: ``skip`` (the default),
``xfail`` (fail as its mark expects) or ``xpass`` (pass although marked to
fail). In CI (``CI=true``) any other skip, expected failure or unexpected pass
fails the job. Every run names each one with its reason in one line of the
form of :func:`line`, locally too, so the gate and the CI logs list them.

Standard library only and source-compatible with Python 3.9: the unittest runs
use it on CPython 3.9.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path

LIST = Path(__file__).with_name("ci_skips.json")
LINE_PREFIX = "skipped test: "
XPASS_PREFIX = "unexpected pass: "
KINDS = ("skip", "xfail", "xpass")
# A unittest expected failure that passed has no reason of its own.
UNITTEST_XPASS_REASON = "marked as an expected failure, but passed"


def allowed(run: str, path: Path = LIST, kind: str = "skip") -> dict[str, str]:
    """The tests that may skip (or fail or pass against their mark) in CI in one run.

    Args:
        run: ``pytest``, ``py39`` or ``py314``.
        path: The list.
        kind: ``skip``, ``xfail`` or ``xpass``; an entry without ``kind`` is a skip.

    Returns:
        Test id to reason.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        str(e["test"]): str(e["reason"])
        for e in data["skips"]
        if e["run"] == run and e.get("kind", "skip") == kind
    }


def in_ci(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this runs in CI (GitHub Actions sets ``CI=true``).

    Args:
        environ: The environment (default: this process's).

    Returns:
        True in CI.
    """
    return (os.environ if environ is None else environ).get("CI") == "true"


def line(test: str, reason: str, kind: str = "skip") -> str:
    """The line that names a skipped test, an expected failure or an unexpected pass.

    Args:
        test: Its id (``path::Class::test``).
        reason: Why it skipped, or the reason its mark gives.
        kind: ``skip``, ``xfail`` or ``xpass``.

    Returns:
        ``skipped test: <id> (reason: <reason>)``; for an expected failure
        ``skipped test: <id> (expected failure; reason: <reason>)``, as the
        counts take it for a test that did not run to a pass; for an
        unexpected pass ``unexpected pass: <id> (reason: <reason>)``.
    """
    text = " ".join(reason.split())
    if kind == "xpass":
        return f"{XPASS_PREFIX}{test} (reason: {text})"
    if kind == "xfail":
        return f"{LINE_PREFIX}{test} (expected failure; reason: {text})"
    return f"{LINE_PREFIX}{test} (reason: {text})"


def refusal(test: str, reason: str, kind: str = "skip") -> str:
    """The failure message in CI of a skip, xfail or xpass that the list does not name.

    Args:
        test: Its id.
        reason: Why it skipped, or the reason its mark gives.
        kind: ``skip``, ``xfail`` or ``xpass``.

    Returns:
        The message.
    """
    what = {
        "skip": "skipped",
        "xfail": "failed as its mark expects (xfail)",
        "xpass": "passed although marked to fail (xpass)",
    }[kind]
    return (
        f"{test} {what} in CI, and the CI skip list "
        f"(tools/repo-checks/pinka_repo_checks/ci_skips.json) does not name it: {reason}"
    )
