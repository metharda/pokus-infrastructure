"""The CI skip list: every skip is named, and in CI only the listed ones may skip."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pinka_repo_checks import ci_skips, unittest_run

ROOT = Path(__file__).resolve().parents[3]
REPO_CHECKS = ROOT / "tools" / "repo-checks"
TESTS = """
import pytest

def test_runs():
    pass

def test_listed():
    pytest.skip("listed reason")

def test_unlisted():
    pytest.skip("needs a GPU")
"""


def skip_list(path: Path, *entries: tuple[str, ...]) -> Path:
    # (test, run) or (test, run, kind)
    skips = [
        {"test": e[0], "run": e[1], "reason": "a reason", **({"kind": e[2]} if e[2:] else {})}
        for e in entries
    ]
    path.write_text(json.dumps({"skips": skips}), encoding="utf-8")
    return path


def run_pytest(
    tmp_path: Path, ci: bool, *extra: str, module_skip: bool = True
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "test_a.py").write_text(TESTS, encoding="utf-8")
    if module_skip:
        (tmp_path / "test_gone.py").write_text(
            "import pytest\npytest.skip('module gone', allow_module_level=True)\n",
            encoding="utf-8",
        )
    listed = skip_list(tmp_path / "skips.json", ("test_a.py::test_listed", "pytest"))
    env = {k: v for k, v in os.environ.items() if k != "CI"}
    env["PYTHONPATH"] = str(REPO_CHECKS)
    if ci:
        env["CI"] = "true"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "pinka_repo_checks.skip_policy",
            "-c",
            os.devnull,
            "--rootdir",
            str(tmp_path),
            "-o",
            f"ci_skip_list={listed}",
            *extra,
            str(tmp_path),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_every_skip_is_named_outside_ci(tmp_path: Path) -> None:
    done = run_pytest(tmp_path, ci=False)
    assert done.returncode == 0, done.stdout
    lines = [line for line in done.stdout.splitlines() if line.startswith("skipped test: ")]
    assert sorted(lines) == [
        "skipped test: test_a.py::test_listed (reason: listed reason)",
        "skipped test: test_a.py::test_unlisted (reason: needs a GPU)",
        "skipped test: test_gone.py (reason: module gone)",
    ]


def test_with_pytest_xdist_every_skip_is_named_and_judged_too(tmp_path: Path) -> None:
    # The workers run the tests; the main process prints the summary.
    done = run_pytest(tmp_path, False, "-n", "2")
    assert done.returncode == 0, done.stdout
    lines = [line for line in done.stdout.splitlines() if line.startswith("skipped test: ")]
    assert sorted(lines) == [
        "skipped test: test_a.py::test_listed (reason: listed reason)",
        "skipped test: test_a.py::test_unlisted (reason: needs a GPU)",
        "skipped test: test_gone.py (reason: module gone)",
    ]
    done = run_pytest(tmp_path, True, "-n", "2", module_skip=False)
    assert done.returncode == 1
    assert "skipped test: test_a.py::test_listed (reason: listed reason)" in done.stdout
    assert ci_skips.refusal("test_a.py::test_unlisted", "needs a GPU") in done.stdout
    assert "1 failed, 1 passed, 1 skipped" in done.stdout


def test_in_ci_only_the_listed_skip_passes(tmp_path: Path) -> None:
    done = run_pytest(tmp_path, ci=True, module_skip=False)
    assert done.returncode == 1
    assert "skipped test: test_a.py::test_listed (reason: listed reason)" in done.stdout
    assert ci_skips.refusal("test_a.py::test_unlisted", "needs a GPU") in done.stdout
    assert "1 failed, 1 passed, 1 skipped" in done.stdout
    # A module skipped as a whole is a collection error in CI: nothing runs.
    done = run_pytest(tmp_path, ci=True)
    assert done.returncode == 2
    assert ci_skips.refusal("test_gone.py", "module gone") in done.stdout


def test_the_unittest_runs_name_their_skips_and_obey_the_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
) -> None:
    # A module name no other test uses, removed afterwards: unittest's discovery
    # refuses a module of the same name that an earlier test left imported.
    (tmp_path / "test_skips_case.py").write_text(
        "import unittest\n\n"
        "class Case(unittest.TestCase):\n"
        "    def test_runs(self):\n        pass\n"
        "    def test_listed(self):\n        self.skipTest('listed reason')\n"
        "    def test_unlisted(self):\n        self.skipTest('needs a GPU')\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    request.addfinalizer(lambda: sys.modules.pop("test_skips_case", None))
    listed = skip_list(
        tmp_path / "skips.json", ("x/tests/test_skips_case.py::Case::test_listed", "py39")
    )
    argv = ["--prefix", "x/tests", "--skip-list", str(listed), "discover", "-s", str(tmp_path)]
    monkeypatch.delenv("CI", raising=False)
    assert unittest_run.main(argv) == 0
    out = capsys.readouterr().out
    unlisted = "x/tests/test_skips_case.py::Case::test_unlisted"
    assert f"skipped test: {unlisted} (reason: needs a GPU)" in out
    monkeypatch.setenv("CI", "true")
    assert unittest_run.main(argv) == 1
    out = capsys.readouterr().out
    assert ci_skips.refusal(unlisted, "needs a GPU") in out
    assert "test_listed (reason" in out and "refusal" not in out
    # An entry names one run: the py314 run is refused a skip listed for py39 only.
    assert unittest_run.main(["--run", "py314", *argv]) == 1
    out = capsys.readouterr().out
    assert ci_skips.refusal("x/tests/test_skips_case.py::Case::test_listed", "listed reason") in out
    # And the reverse: entries for py314 alone pass the py314 run and not the py39 run.
    only314 = skip_list(
        tmp_path / "skips314.json",
        ("x/tests/test_skips_case.py::Case::test_listed", "py314"),
        (unlisted, "py314"),
    )
    argv314 = ["--prefix", "x/tests", "--skip-list", str(only314), "discover", "-s", str(tmp_path)]
    assert unittest_run.main(["--run", "py314", *argv314]) == 0
    capsys.readouterr()
    assert unittest_run.main(argv314) == 1
    out = capsys.readouterr().out
    assert ci_skips.refusal(unlisted, "needs a GPU") in out


def test_the_list_names_real_tests_with_their_reasons() -> None:
    data = json.loads(ci_skips.LIST.read_text(encoding="utf-8"))
    for entry in data["skips"]:
        assert {"test", "run", "reason"} <= set(entry) <= {"test", "run", "reason", "kind"}, entry
        assert entry.get("kind", "skip") in ci_skips.KINDS, entry
        assert entry["run"] in ("pytest", *unittest_run.RUNS), entry
        assert len(entry["reason"]) > 20, entry  # a reason, not a word
        path, *names = entry["test"].split("::")
        text = (ROOT / path).read_text(encoding="utf-8")
        assert f"def {names[-1]}(" in text, entry
    # Empty or nearly so: a test that can run in CI runs there.
    assert len(data["skips"]) <= 3


def test_every_pytest_run_loads_the_plugin_and_the_unittest_runs_use_the_runner() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "-p pinka_repo_checks.skip_policy" in pyproject
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    for target, run in (("test-py39", None), ("test-py314", "py314")):
        block = makefile[makefile.index(f"\n{target}:") :].split("\n\n", 1)[0]
        commands = [line for line in block.splitlines() if not line.lstrip().startswith("@#")]
        assert not [line for line in commands if "python -m unittest" in line], target
        # preflight, pinka, the install record module and the uninstall module
        assert block.count("python -m pinka_repo_checks.unittest_run") == 4, target
        if run:
            # Each names its run, so the CI skip list's entries for it apply.
            assert block.count(f"--run {run}") == 4, target


MARKED = """
import pytest

@pytest.mark.xfail(reason="bug 1")
def test_xfail_listed():
    assert False

@pytest.mark.xfail(reason="bug 2")
def test_xfail_unlisted():
    assert False

@pytest.mark.xfail(reason="bug 3")
def test_xpass_listed():
    pass

@pytest.mark.xfail(reason="bug 4")
def test_xpass_unlisted():
    pass

@pytest.mark.xfail(reason="bug 5")
def test_xfail_listed_as_a_skip():
    assert False
"""


def run_marked(tmp_path: Path, ci: bool, *extra: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "test_m.py").write_text(MARKED, encoding="utf-8")
    listed = skip_list(
        tmp_path / "skips.json",
        ("test_m.py::test_xfail_listed", "pytest", "xfail"),
        ("test_m.py::test_xpass_listed", "pytest", "xpass"),
        # Listed with another kind: still refused.
        ("test_m.py::test_xfail_listed_as_a_skip", "pytest"),
    )
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "PYTEST_ADDOPTS")}
    env["PYTHONPATH"] = str(REPO_CHECKS)
    if ci:
        env["CI"] = "true"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "pinka_repo_checks.skip_policy",
            "-c",
            os.devnull,
            "--rootdir",
            str(tmp_path),
            "-o",
            f"ci_skip_list={listed}",
            *extra,
            str(tmp_path),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def named(stdout: str) -> list[str]:
    prefixes = (ci_skips.LINE_PREFIX, ci_skips.XPASS_PREFIX)
    return sorted(line for line in stdout.splitlines() if line.startswith(prefixes))


def test_every_xfail_and_xpass_is_named_outside_ci(tmp_path: Path) -> None:
    done = run_marked(tmp_path, ci=False)
    assert done.returncode == 0, done.stdout
    assert named(done.stdout) == [
        "skipped test: test_m.py::test_xfail_listed (expected failure; reason: bug 1)",
        "skipped test: test_m.py::test_xfail_listed_as_a_skip (expected failure; reason: bug 5)",
        "skipped test: test_m.py::test_xfail_unlisted (expected failure; reason: bug 2)",
        "unexpected pass: test_m.py::test_xpass_listed (reason: bug 3)",
        "unexpected pass: test_m.py::test_xpass_unlisted (reason: bug 4)",
    ]


@pytest.mark.parametrize("workers", [(), ("-n", "2")])
def test_in_ci_only_the_listed_xfail_and_xpass_pass(
    tmp_path: Path, workers: tuple[str, ...]
) -> None:
    done = run_marked(tmp_path, True, *workers)
    assert done.returncode == 1, done.stdout
    assert named(done.stdout) == [
        "skipped test: test_m.py::test_xfail_listed (expected failure; reason: bug 1)",
        "unexpected pass: test_m.py::test_xpass_listed (reason: bug 3)",
    ]
    for test, reason, kind in (
        ("test_xfail_unlisted", "bug 2", "xfail"),
        ("test_xpass_unlisted", "bug 4", "xpass"),
        ("test_xfail_listed_as_a_skip", "bug 5", "xfail"),
    ):
        assert ci_skips.refusal(f"test_m.py::{test}", reason, kind) in done.stdout, test
    # The listed xpass is a plain pass, so whatever counts the results counts a pass.
    assert "3 failed, 1 passed, 1 xfailed" in done.stdout


def test_the_unittest_runs_name_expected_failures_and_unexpected_passes_and_obey_the_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
) -> None:
    (tmp_path / "test_marked_case.py").write_text(
        "import unittest\n\n"
        "class Case(unittest.TestCase):\n"
        "    def test_runs(self):\n        pass\n"
        "    @unittest.expectedFailure\n"
        "    def test_xfail(self):\n        raise ValueError('bug 1')\n"
        "    @unittest.expectedFailure\n"
        "    def test_xpass(self):\n        pass\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    request.addfinalizer(lambda: sys.modules.pop("test_marked_case", None))
    xfail = "x/tests/test_marked_case.py::Case::test_xfail"
    xpass = "x/tests/test_marked_case.py::Case::test_xpass"

    def run(*entries: tuple[str, ...]) -> tuple[int, str]:
        listed = skip_list(tmp_path / "skips.json", *entries)
        argv = ["--prefix", "x/tests", "--skip-list", str(listed), "discover", "-s", str(tmp_path)]
        code = unittest_run.main(argv)
        return code, capsys.readouterr().out

    monkeypatch.delenv("CI", raising=False)
    code, out = run()
    # Outside CI an unexpected pass fails the run, as unittest has it.
    assert code == 1
    assert f"skipped test: {xfail} (expected failure; reason: ValueError: bug 1)" in out
    assert f"unexpected pass: {xpass} (reason: {unittest_run.XPASS_REASON})" in out
    monkeypatch.setenv("CI", "true")
    code, out = run()
    assert code == 1
    assert f"FAILED: {ci_skips.refusal(xfail, 'ValueError: bug 1', 'xfail')}" in out
    assert f"FAILED: {ci_skips.refusal(xpass, unittest_run.XPASS_REASON, 'xpass')}" in out
    # Listed with their kinds, both pass in CI, the xpass as a pass in
    # unittest's summary line and the JUnit XML too, still named.
    code, out = run((xfail, "py39", "xfail"), (xpass, "py39", "xpass"))
    assert code == 0, out
    assert "FAILED" not in out
    assert f"unexpected pass: {xpass} (reason: {unittest_run.XPASS_REASON})" in out
    # Listed as skips, or for the other run, they are refused.
    code, out = run((xfail, "py39"), (xpass, "py314", "xpass"))
    assert code == 1
    assert "FAILED: " + ci_skips.refusal(xfail, "ValueError: bug 1", "xfail") in out
    assert "FAILED: " + ci_skips.refusal(xpass, unittest_run.XPASS_REASON, "xpass") in out


UNITTEST_MARKED = """
import unittest

class Case(unittest.TestCase):
    @unittest.expectedFailure
    def test_xfail(self):
        raise ValueError("bug 1")

    @unittest.expectedFailure
    def test_xpass_listed(self):
        pass

    @unittest.expectedFailure
    def test_xpass_unlisted(self):
        pass


def test_fails_with_the_same_words():
    # A plain test's own failure is no unexpected success, listed or not.
    import pytest
    pytest.fail("Unexpected success", pytrace=False)
"""


def test_pytest_judges_a_unittest_expected_failure_like_an_xfail_or_xpass(
    tmp_path: Path,
) -> None:
    # pytest fails a unittest expected failure that passed ("Unexpected
    # success"), as unittest does: it counts as an xpass for the list.
    (tmp_path / "test_m.py").write_text(UNITTEST_MARKED, encoding="utf-8")
    listed = skip_list(
        tmp_path / "skips.json",
        ("test_m.py::Case::test_xfail", "pytest", "xfail"),
        ("test_m.py::Case::test_xpass_listed", "pytest", "xpass"),
        ("test_m.py::test_fails_with_the_same_words", "pytest", "xpass"),
    )
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "PYTEST_ADDOPTS")}
    env["PYTHONPATH"] = str(REPO_CHECKS)
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-p",
        "pinka_repo_checks.skip_policy",
        "-c",
        os.devnull,
        "--rootdir",
        str(tmp_path),
        "-o",
        f"ci_skip_list={listed}",
        str(tmp_path),
    ]
    reason = ci_skips.UNITTEST_XPASS_REASON

    def run(ci: bool, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*command, *extra],
            cwd=tmp_path,
            env={**env, "CI": "true"} if ci else env,
            capture_output=True,
            text=True,
            check=False,
        )

    done = run(ci=False)
    # Outside CI both fail, as pytest and unittest have it, and are named.
    assert done.returncode == 1
    assert named(done.stdout) == [
        "skipped test: test_m.py::Case::test_xfail (expected failure; reason: no reason given)",
        f"unexpected pass: test_m.py::Case::test_xpass_listed (reason: {reason})",
        f"unexpected pass: test_m.py::Case::test_xpass_unlisted (reason: {reason})",
    ]
    # --fulltrace changes the report's text, not the judgement.
    for extra in ((), ("--fulltrace",)):
        done = run(True, *extra)
        assert done.returncode == 1
        assert named(done.stdout) == [
            "skipped test: test_m.py::Case::test_xfail (expected failure; reason: no reason given)",
            f"unexpected pass: test_m.py::Case::test_xpass_listed (reason: {reason})",
        ], extra
        refusal = ci_skips.refusal("test_m.py::Case::test_xpass_unlisted", reason, "xpass")
        assert refusal in done.stdout, extra
        assert "2 failed, 1 passed, 1 xfailed" in done.stdout, extra
        assert "FAILED test_m.py::test_fails_with_the_same_words" in done.stdout, extra


def test_a_refused_xfail_keeps_its_own_report(tmp_path: Path) -> None:
    # An xfail-marked test whose teardown fails: pytest reports the teardown as
    # an xfail; refused in CI, its error stays in the report.
    (tmp_path / "test_m.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def broken():\n    yield\n    raise RuntimeError('teardown broke')\n\n"
        "@pytest.mark.xfail(reason='bug 3')\n"
        "def test_x(broken):\n    pass\n",
        encoding="utf-8",
    )
    listed = skip_list(tmp_path / "skips.json", ("test_m.py::test_x", "pytest", "xpass"))
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "PYTEST_ADDOPTS")}
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "pinka_repo_checks.skip_policy",
            "-c",
            os.devnull,
            "--rootdir",
            str(tmp_path),
            "-o",
            f"ci_skip_list={listed}",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={**env, "PYTHONPATH": str(REPO_CHECKS), "CI": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1, done.stdout
    assert ci_skips.refusal("test_m.py::test_x", "bug 3", "xfail") in done.stdout
    assert "RuntimeError: teardown broke" in done.stdout


def test_a_listed_unexpected_success_is_a_pass_in_the_junit_xml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
) -> None:
    (tmp_path / "test_junit_case.py").write_text(
        "import unittest\n\n"
        "class Case(unittest.TestCase):\n"
        "    @unittest.expectedFailure\n"
        "    def test_xpass(self):\n        pass\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    request.addfinalizer(lambda: sys.modules.pop("test_junit_case", None))
    test = "x/tests/test_junit_case.py::Case::test_xpass"
    listed = skip_list(tmp_path / "skips.json", (test, "py39", "xpass"))
    xml = tmp_path / "junit.xml"
    argv = ["--prefix", "x/tests", "--skip-list", str(listed), "--junit-xml", str(xml)]
    argv += ["discover", "-s", str(tmp_path)]
    monkeypatch.setenv("CI", "true")
    assert unittest_run.main(argv) == 0
    capsys.readouterr()
    text = xml.read_text(encoding="utf-8")
    assert 'failures="0"' in text and "<failure" not in text, text
    # Outside CI it fails, as unittest has it.
    monkeypatch.delenv("CI")
    assert unittest_run.main(argv) == 1
    capsys.readouterr()
    assert '<failure message="unexpected success"' in xml.read_text(encoding="utf-8")
