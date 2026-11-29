"""pytest plugin: every skip, xfail and xpass is named, and in CI only the listed ones pass.

Loaded for every pytest run (``-p pinka_repo_checks.skip_policy`` in
``pyproject.toml``). After the run it prints one line per skipped test,
expected failure (xfail) and unexpected pass (xpass) with its reason
(:func:`pinka_repo_checks.ci_skips.line`), locally too. In CI (``CI=true``)
a skipped test, a module skipped at collection, an xfail or an xpass that
the CI skip list does not name for the ``pytest`` run, with that kind, is
reported as failed, and a listed xpass as passed, so whatever counts the
run's results (the gate) counts it as a pass. (A strict xpass fails in any
case.) A unittest test marked ``expectedFailure`` that passes counts as an
xpass too, although pytest fails it as unittest does.

The judgement happens where the test runs; the skips are recorded where the
run reports them (``pytest_runtest_logreport`` and ``pytest_collectreport``),
so with pytest-xdist the main process, which prints the summary, records the
skips of every worker.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from _pytest.unittest import TestCaseFunction

from pinka_repo_checks import ci_skips

RUN = "pytest"
ALLOWED = pytest.StashKey[dict[str, dict[str, str]]]()
SKIPPED = pytest.StashKey[list[tuple[str, str, str]]]()
NO_REASON = "no reason given"
# An xpass that carries no wasxfail (a listed one made a pass in CI, a
# unittest one) keeps its kind and reason in these user properties.
KIND_PROPERTY = "ci_skip_kind"
REASON_PROPERTY = "ci_skip_reason"
OWN_PROPERTIES = (KIND_PROPERTY, REASON_PROPERTY)
# How pytest fails a unittest test marked expectedFailure that passed.
UNITTEST_XPASS = "Unexpected success"


def _properties(report: pytest.TestReport | pytest.CollectReport) -> dict[str, object]:
    return dict(getattr(report, "user_properties", ()))


def _unittest_xpass(item: pytest.Item, call: pytest.CallInfo[None]) -> bool:
    """Whether pytest failed a unittest ``expectedFailure`` test because it passed.

    Read from the test's kind and the exception pytest raised, not from the
    report's text, which ``--fulltrace`` and a test's own failure could give.
    """
    if not isinstance(item, TestCaseFunction) or call.when != "call" or call.excinfo is None:
        return False
    failure = call.excinfo.value
    return isinstance(failure, pytest.fail.Exception) and (
        failure.msg == UNITTEST_XPASS or str(failure.msg).startswith(f"{UNITTEST_XPASS}: ")
    )


def _mark(report: pytest.TestReport, kind: str, reason: str) -> None:
    # A new list: the item's own never carries the marks.
    report.user_properties = [
        *(p for p in report.user_properties if p[0] not in OWN_PROPERTIES),
        (KIND_PROPERTY, kind),
        (REASON_PROPERTY, reason),
    ]


def _unmark(report: pytest.TestReport | pytest.CollectReport) -> None:
    if isinstance(report, pytest.TestReport):
        report.user_properties = [p for p in report.user_properties if p[0] not in OWN_PROPERTIES]


def _kind(report: pytest.TestReport | pytest.CollectReport) -> str | None:
    """``skip``, ``xfail``, ``xpass`` or None for any other outcome."""
    marked = _properties(report).get(KIND_PROPERTY)
    if marked is not None:
        return str(marked)
    if hasattr(report, "wasxfail"):
        if report.skipped:
            return "xfail"
        if report.passed:
            return "xpass"
        return None
    return "skip" if report.skipped else None


def _reason(report: pytest.TestReport | pytest.CollectReport) -> str:
    marked = _properties(report).get(REASON_PROPERTY)
    if marked is not None:
        return str(marked)
    if hasattr(report, "wasxfail"):
        return str(report.wasxfail).removeprefix("reason: ") or NO_REASON
    longrepr = report.longrepr
    text = longrepr[2] if isinstance(longrepr, tuple) else str(longrepr)
    return text.removeprefix("Skipped: ")


def pytest_addoption(parser: pytest.Parser) -> None:
    """The ``ci_skip_list`` ini option (the plugin's own tests use another list)."""
    parser.addini("ci_skip_list", "the CI skip list", default=str(ci_skips.LIST))


def pytest_configure(config: pytest.Config) -> None:
    """Read the CI skip list once."""
    listed = Path(str(config.getini("ci_skip_list")))
    config.stash[ALLOWED] = {kind: ci_skips.allowed(RUN, listed, kind) for kind in ci_skips.KINDS}
    config.stash[SKIPPED] = []
    config.pluginmanager.register(_Recorder(config), "pinka-skip-recorder")


def _judge(
    config: pytest.Config, report: pytest.TestReport | pytest.CollectReport, kind: str
) -> None:
    if not ci_skips.in_ci():
        return
    reason = _reason(report)
    listed = report.nodeid in config.stash[ALLOWED][kind]
    if listed and kind != "xpass":
        return
    old = report.longrepr
    if listed and isinstance(report, pytest.TestReport):
        # A listed xpass passes: as a plain pass, still named with its reason.
        report.outcome = "passed"
        report.longrepr = None
        _mark(report, kind, reason)
    else:
        # Refused: named by the refusal, as a refused skip is.
        _unmark(report)
        report.outcome = "failed"
        refusal = ci_skips.refusal(report.nodeid, reason, kind)
        # An xfail's or xpass's own report (an error in teardown, say) stays readable.
        report.longrepr = f"{refusal}\n\n{old}" if kind != "skip" and old else refusal
    if hasattr(report, "wasxfail"):
        # pytest neither counts nor shows a report with it as a failure or a plain pass.
        del report.wasxfail


class _Recorder:
    """Records each skip, xfail and xpass the run reports (with pytest-xdist: also the workers')."""

    def __init__(self, config: pytest.Config) -> None:
        self.config = config

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """A skipped test, an expected failure or an unexpected pass."""
        kind = _kind(report)
        if kind is not None:
            self.config.stash[SKIPPED].append((report.nodeid, _reason(report), kind))

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        """A module skipped as a whole at collection."""
        if report.skipped:
            self.config.stash[SKIPPED].append((report.nodeid, _reason(report), "skip"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """In CI, fail a skipped test, an xfail or an xpass unless the list names it so."""
    report = yield
    if _unittest_xpass(item, call):
        _mark(report, "xpass", ci_skips.UNITTEST_XPASS_REASON)
    kind = _kind(report)
    if kind is not None:
        _judge(item.config, report, kind)
    return report


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(
    collector: pytest.Collector,
) -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    """The same for a module skipped as a whole at collection."""
    report = yield
    if report.skipped:
        _judge(collector.config, report, "skip")
    return report


def pytest_terminal_summary(
    terminalreporter: pytest.TerminalReporter, config: pytest.Config
) -> None:
    """Name every skipped test, xfail and xpass, also with ``-q``."""
    for test, reason, kind in config.stash[SKIPPED]:
        terminalreporter.write_line(ci_skips.line(test, reason, kind))
