"""unittest with the CI skip list: the unittest runs of ``make test-py39`` and ``make test-py314``.

``python -m pinka_repo_checks.unittest_run --prefix <dir> discover -s <start>
-t <top>`` or ``... --prefix <dir> <module> ...`` runs the tests like ``python
-m unittest`` (the same output, which the gate counts), then names every
skipped test, expected failure and unexpected pass with its reason
(:func:`pinka_repo_checks.ci_skips.line`). Test ids take the form of pytest's
(``<dir>/<module>.py::<Class>::<test>``), so the CI skip list names a test the
same way for both runs. ``--run`` names the run (``py39``, the default, or
``py314``); in CI (``CI=true``) a skip, expected failure or unexpected pass
that the list does not name for that run, with that kind, fails it, and a
listed unexpected pass is a pass (in unittest's summary line and the JUnit
XML too; outside CI one fails the run, as unittest has it).

``--junit-xml <file>`` also writes every test's result as JUnit XML, with the
class names and test names pytest's ``--junitxml`` gives the same test, so CI
keeps each test's name and result as an artifact.

Standard library only and source-compatible with Python 3.9.
"""

from __future__ import annotations

import argparse
import functools
import re
import sys
import time
import unittest
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pinka_repo_checks import ci_skips

RUN = "py39"
# The unittest runs: the oldest Python the code supports, and the newest
# supported distribution's (Ubuntu 26.04's 3.14).
RUNS = (RUN, "py314")
FIXTURE_RE = re.compile(r"^(?P<fixture>\w+) \((?P<owner>[\w.]+)\)\Z")
XPASS_REASON = ci_skips.UNITTEST_XPASS_REASON


def test_id(test: unittest.TestCase, prefix: str) -> str:
    """A test's id in pytest's form.

    Args:
        test: The test (a subtest counts as its test).
        prefix: The test directory relative to the repository root.

    Returns:
        ``<prefix>/<module path>.py::<Class>::<method>``.
    """
    case = getattr(test, "test_case", test)
    method = getattr(case, "_testMethodName", None)
    if method is None:
        return f"{prefix}::{case.id()}"
    cls = type(case)
    module = cls.__module__.replace(".", "/")
    return f"{prefix}/{module}.py::{cls.__qualname__}::{method}"


def junit_names(test: unittest.TestCase, prefix: str) -> tuple[str, str]:
    """A test's class name and name in the form of pytest's JUnit XML.

    Args:
        test: The test (a subtest counts as its test), or the holder unittest
            makes for a failed class or module fixture
            (``setUpClass (module.Class)``).
        prefix: The test directory relative to the repository root.

    Returns:
        ``(<prefix with dots>.<module>.<Class>, <method>)``, like pytest's
        ``classname`` and ``name``; for a fixture, its class or module and the
        fixture's name.
    """
    case = getattr(test, "test_case", test)
    dotted = prefix.replace("/", ".")
    if getattr(case, "_testMethodName", None) is None:
        match = FIXTURE_RE.match(case.id())
        if match is None:
            return dotted, case.id()
        return f"{dotted}.{match.group('owner')}", match.group("fixture")
    cls = type(case)
    return f"{dotted}.{cls.__module__}.{cls.__qualname__}", str(case._testMethodName)


def flatten(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    """The tests of a suite, in order (before it runs: a run empties it)."""
    tests: list[unittest.TestCase] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            tests += flatten(item)
        else:
            tests.append(item)
    return tests


class TimedResult(unittest.TextTestResult):
    """The text result, with each test's duration; a listed unexpected success is a pass."""

    def __init__(
        self,
        *args: Any,  # noqa: ANN401 - unittest's, durations from 3.12
        passes: Callable[[unittest.TestCase], bool] | None = None,
        **kwargs: Any,  # noqa: ANN401 - unittest's, durations from 3.12
    ) -> None:
        """Like :class:`unittest.TextTestResult` (Python 3.12 adds ``durations``).

        Args:
            *args: unittest's.
            passes: Whether an unexpected success counts as a pass (one the
                CI skip list names, in CI); such a one is kept in
                ``listed_passes``.
            **kwargs: unittest's.
        """
        super().__init__(*args, **kwargs)
        self.seconds: dict[str, float] = {}
        self._start = 0.0
        self._passes = passes
        self.listed_passes: list[unittest.TestCase] = []

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:  # noqa: N802 - unittest's name
        """A listed one is a pass; any other one fails the run, as unittest has it."""
        if self._passes is not None and self._passes(test):
            self.listed_passes.append(test)
            self.addSuccess(test)
            return
        super().addUnexpectedSuccess(test)

    def startTest(self, test: unittest.TestCase) -> None:  # noqa: N802 - unittest's name
        """Note the start."""
        self._start = time.monotonic()
        super().startTest(test)

    def stopTest(self, test: unittest.TestCase) -> None:  # noqa: N802 - unittest's name
        """Note the duration."""
        self.seconds[test.id()] = time.monotonic() - self._start
        super().stopTest(test)


def junit(
    tests: Sequence[unittest.TestCase],
    result: TimedResult,
    prefix: str,
    seconds: float,
    run: str = RUN,
) -> ET.ElementTree:
    """The run as JUnit XML, in the form of pytest's ``--junitxml``.

    Args:
        tests: The suite's tests, in order.
        result: The run's result.
        prefix: The test directory relative to the repository root.
        seconds: How long the run took.
        run: The run's name, the test suite's name with the prefix.

    Returns:
        ``<testsuites><testsuite>`` with one ``<testcase>`` per test. An error
        outside a test (a class or module fixture) is a test case of its own,
        and a test that never started because of it is an error, not a pass.
    """
    outcomes: dict[str, list[tuple[str, str, str]]] = {}
    extra: list[unittest.TestCase] = []
    known = {test.id() for test in tests}

    def note(test: unittest.TestCase, kind: str, message: str, text: str) -> None:
        key = getattr(test, "test_case", test).id()
        if key not in known and key not in outcomes:
            extra.append(test)
        outcomes.setdefault(key, []).append((kind, message, text))

    for test, text in result.errors:
        # Like pytest: an exception in a test is a failure, one in a fixture an error.
        in_test = getattr(getattr(test, "test_case", test), "_testMethodName", None) is not None
        kind = "failure" if in_test else "error"
        note(test, kind, text.strip().splitlines()[-1] if text.strip() else kind, text)
    for test, text in result.failures:
        note(test, "failure", text.strip().splitlines()[-1] if text.strip() else "failure", text)
    for test, reason in result.skipped:
        note(test, "skipped", reason, "")
    for test, text in result.expectedFailures:
        note(test, "skipped", "expected failure", text)
    for test in result.unexpectedSuccesses:
        note(test, "failure", "unexpected success", "")
    for test in tests:
        if test.id() not in result.seconds and test.id() not in outcomes:
            note(test, "error", "not run: a class or module fixture failed", "")
    suite = ET.Element("testsuite", name=f"{run} {prefix}", time=f"{seconds:.3f}")
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for test in [*tests, *extra]:
        classname, name = junit_names(test, prefix)
        case = ET.SubElement(
            suite,
            "testcase",
            classname=classname,
            name=name,
            time=f"{result.seconds.get(test.id(), 0.0):.3f}",
        )
        counts["tests"] += 1
        kinds = outcomes.get(getattr(test, "test_case", test).id(), [])
        for kind, message, text in kinds:
            element = ET.SubElement(case, kind, message=message)
            element.text = text or None
        if kinds:
            worst = {kind for kind, _, _ in kinds}
            key = "errors" if "error" in worst else "failures" if "failure" in worst else "skipped"
            counts[key] += 1
    for key, value in counts.items():
        suite.set(key, str(value))
    root = ET.Element("testsuites")
    root.append(suite)
    return ET.ElementTree(root)


def load(names: Sequence[str]) -> unittest.TestSuite:
    """The suite of ``discover -s START -t TOP`` or of test names.

    Args:
        names: Like ``python -m unittest``'s arguments.

    Returns:
        The suite.
    """
    loader = unittest.TestLoader()
    if names and names[0] == "discover":
        parser = argparse.ArgumentParser(prog="unittest_run discover")
        parser.add_argument("-s", dest="start", default=".")
        parser.add_argument("-t", dest="top", default=None)
        args = parser.parse_args(list(names[1:]))
        return loader.discover(args.start, top_level_dir=args.top)
    return loader.loadTestsFromNames(list(names))


def main(argv: Sequence[str] | None = None) -> int:
    """Run the tests.

    Args:
        argv: ``--prefix DIR`` and the test selection.

    Returns:
        0 when the tests passed and, in CI, every skip is on the list.
    """
    parser = argparse.ArgumentParser(prog="unittest_run")
    parser.add_argument("--prefix", required=True, help="the test directory, from the root")
    parser.add_argument("--skip-list", type=Path, default=ci_skips.LIST, help="the CI skip list")
    parser.add_argument("--junit-xml", type=Path, help="also write every result as JUnit XML")
    parser.add_argument(
        "--run", choices=RUNS, default=RUN, help="the run, as the CI skip list names it"
    )
    parser.add_argument(
        "names", nargs=argparse.REMAINDER, help="discover -s START -t TOP, or test names"
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if not args.names:
        parser.error("name the tests: discover -s START -t TOP, or test names")
    suite = load(args.names)
    tests = flatten(suite)
    allowed = {kind: ci_skips.allowed(args.run, args.skip_list, kind) for kind in ci_skips.KINDS}
    in_ci = ci_skips.in_ci()

    def passes(test: unittest.TestCase) -> bool:
        return in_ci and test_id(test, args.prefix) in allowed["xpass"]

    start = time.monotonic()
    runner = unittest.TextTestRunner(
        verbosity=1, resultclass=functools.partial(TimedResult, passes=passes)
    )
    result = runner.run(suite)
    assert isinstance(result, TimedResult)  # noqa: S101 - the runner's result class
    if args.junit_xml is not None:
        args.junit_xml.parent.mkdir(parents=True, exist_ok=True)
        tree = junit(tests, result, args.prefix, time.monotonic() - start, args.run)
        tree.write(args.junit_xml, encoding="utf-8", xml_declaration=True)
    noted = [(test_id(test, args.prefix), reason, "skip") for test, reason in result.skipped]
    noted += [
        (test_id(test, args.prefix), _last_line(text) or "expected failure", "xfail")
        for test, text in result.expectedFailures
    ]
    noted += [
        (test_id(test, args.prefix), XPASS_REASON, "xpass")
        for test in [*result.unexpectedSuccesses, *result.listed_passes]
    ]
    for test, reason, kind in noted:
        print(ci_skips.line(test, reason, kind))
    refused = []
    if in_ci:
        refused = [
            (test, reason, kind) for test, reason, kind in noted if test not in allowed[kind]
        ]
    for test, reason, kind in refused:
        print(f"FAILED: {ci_skips.refusal(test, reason, kind)}")
    return 0 if result.wasSuccessful() and not refused else 1


def _last_line(text: str) -> str:
    """The last line of a traceback: the error an expected failure raised."""
    lines = text.strip().splitlines()
    return lines[-1].strip() if lines else ""


if __name__ == "__main__":
    sys.exit(main())
