"""The results of the full-install test on real machines."""

from __future__ import annotations

import datetime as dt
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pinka_test_distros import cli, real_machine

INFRA = Path(__file__).resolve().parents[3]
COMMIT, TREE = "a" * 40, "b" * 40
COMMITTED, TODAY = "2026-10-01", "2026-11-02"
RESULT: dict[str, Any] = {
    "commit": COMMIT,
    "tree": TREE,
    "role": "bare-metal-host",
    "environment": "baremetal",
    "tested_on": "2026-11-01",
    "result": "passed",
}
EMPTY = real_machine.HEADER + "schema_version: 1\nresults: []\n"


def commit_of(commit: str) -> real_machine.Commit | None:
    return real_machine.Commit(TREE, COMMITTED) if commit == COMMIT else None


def record(results: Path, returned: Path) -> dict[str, str]:
    return real_machine.record(results, returned, commit_of, TODAY)


def files(tmp_path: Path, result: object) -> tuple[Path, Path]:
    results, returned = tmp_path / "results.yml", tmp_path / "returned.yml"
    if not results.exists():
        results.write_text(EMPTY, encoding="utf-8")
    returned.write_text(yaml.safe_dump(result), encoding="utf-8")
    return results, returned


def test_the_committed_results_are_valid() -> None:
    path = INFRA / "tests" / "real-machine" / "results.yml"
    assert path.read_text(encoding="utf-8").startswith(real_machine.HEADER)
    real_machine.load(path)


def test_every_result_is_kept_in_the_order_it_was_recorded(tmp_path: Path) -> None:
    second = {**RESULT, "tested_on": "2026-10-30", "result": "failed"}
    # The days a result may have: from the commit's to today.
    edges = [{**RESULT, "tested_on": COMMITTED}, {**RESULT, "tested_on": TODAY}]
    for item in (RESULT, second, *edges):
        results, returned = files(tmp_path, item)
        assert record(results, returned) == item
    assert real_machine.load(results) == [RESULT, second, *edges]
    assert results.read_text(encoding="utf-8").startswith(real_machine.HEADER)


def test_a_pass_is_recorded_once_and_a_repeated_failure_again(tmp_path: Path) -> None:
    # Again after a failed run of the same day, it would count as the latest.
    failed = {**RESULT, "result": "failed"}
    for item in (RESULT, failed):
        results, returned = files(tmp_path, item)
        record(results, returned)
    files(tmp_path, RESULT)
    with pytest.raises(ValueError, match="recorded already"):
        record(results, returned)
    assert real_machine.load(results) == [RESULT, failed]
    # The same day: it passed again on another commit, and failed again.
    other = "d" * 40
    files(tmp_path, {**RESULT, "commit": other})
    real_machine.record(results, returned, lambda _: real_machine.Commit(TREE, COMMITTED), TODAY)
    for result in ("failed", "flaky", "flaky"):
        files(tmp_path, {**RESULT, "result": result})
        record(results, returned)
        latest = real_machine.latest(real_machine.load(results), "baremetal")
        assert latest is not None
        assert latest["result"] == result
    assert len(real_machine.load(results)) == 6


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"commit": "a" * 39}, "commit is not a full hash"),
        ({"commit": "A" * 40}, "commit is not a full hash"),
        ({"commit": "a" * 40 + "\n"}, "commit is not a full hash"),
        ({"tree": None}, "tree is not a full hash"),
        ({"role": "laptop"}, "role is none of"),
        ({"role": ["bare-metal-host"]}, "role is none of"),
        ({"environment": "wsl2"}, "a bare-metal-host has the environment baremetal, not 'wsl2'"),
        ({"role": "wsl2-host"}, "a wsl2-host has the environment wsl2, not 'baremetal'"),
        ({"role": "vm-host"}, "a vm-host has the environment vm, not 'baremetal'"),
        (
            {"role": "gpu-host", "environment": "container"},
            "a gpu-host has the environment baremetal or wsl2 or vm, not 'container'",
        ),
        ({"tested_on": "01.11.2026"}, "tested_on is not a date"),
        ({"tested_on": "2026-02-30"}, "tested_on is not a date"),
        ({"result": "not run"}, "result is none of passed, failed, flaky"),
        ({"result": True}, "result is none of"),
        ({"result": ["passed"]}, "result is none of"),
        ({"hostname": "lab"}, "missing: none; unknown: 'hostname'"),
        ({"\x1b[2J": "lab"}, r"unknown: '\x1b[2J'"),
        ({"tested_on": "2026-11-03"}, "tested_on 2026-11-03 is not between"),
        ({"tested_on": "2026-09-30"}, "the day of the commit (2026-10-01) and today (2026-11-02)"),
        ({"commit": "c" * 40}, "this repository has no commit c"),
        ({"tree": "c" * 40}, f"is {TREE}, not the file's {'c' * 40}"),
    ],
)
def test_a_wrong_result_is_refused_and_nothing_is_written(
    tmp_path: Path, change: dict[str, Any], problem: str
) -> None:
    results, returned = files(tmp_path, {**RESULT, **change})
    with pytest.raises(ValueError, match="returned") as refused:
        record(results, returned)
    assert problem in str(refused.value)
    assert results.read_text(encoding="utf-8") == EMPTY


def test_a_file_that_is_not_such_a_mapping_is_refused(tmp_path: Path) -> None:
    results, returned = files(tmp_path, {})
    for text, problem in (
        (yaml.safe_dump(RESULT).replace("'2026-11-01'", "2026-11-01"), "YYYY-MM-DD, quoted"),
        (yaml.safe_dump({k: v for k, v in RESULT.items() if k != "tree"}), "missing: tree;"),
        ("- passed\n", "not a mapping of commit"),
        ("", "not a mapping of commit"),
        ("a: [\n", "not the YAML expected"),
        (yaml.safe_dump({**RESULT, "result": "failed"}) + "result: passed\n", "duplicate key"),
        ("a: &x [1]\nb: *x\n", "anchors are not allowed"),
        ("tested_on: 2026-13-01\n", "returned.yml: not the YAML expected: month"),
        ("a: !!bool x\n", "returned.yml: not the YAML expected"),
        ("a: !!timestamp x\n", "returned.yml: not the YAML expected"),
        ("a: !!map [x]\n", "returned.yml: not the YAML expected"),
        ("a: 1" + ":00" * 400 + ".0\n", "returned.yml: not the YAML expected"),
        ("a: " + "[" * 5000 + "\n", "returned.yml: not the YAML expected"),
    ):
        returned.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match=problem):
            record(results, returned)
    returned.write_bytes(b"result: pass\xe9\n")
    with pytest.raises(ValueError, match=r"returned.yml: not the YAML expected: 'utf-8'"):
        record(results, returned)
    assert results.read_text(encoding="utf-8") == EMPTY


def test_the_results_file_is_checked_when_it_is_read(tmp_path: Path) -> None:
    path = tmp_path / "results.yml"
    for document, problem in (
        ({"schema_version": 2, "results": []}, "schema_version 1 expected"),
        (None, "schema_version 1 expected"),
        ({"schema_version": 1, "results": [RESULT, {**RESULT, "result": "x"}]}, "result 2: result"),
        ({"schema_version": 1}, "the list results expected"),
        ({"schema_version": 1, "results": None}, "the list results expected"),
        ({"schema_version": 1, "results": [], "note": "x"}, "nothing else"),
    ):
        path.write_text(yaml.safe_dump(document), encoding="utf-8")
        with pytest.raises(ValueError, match=problem):
            real_machine.load(path)
    path.write_text("results: [\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not the YAML expected"):
        real_machine.load(path)
    with pytest.raises(FileNotFoundError):
        real_machine.load(tmp_path / "gone.yml")


def test_the_latest_result_of_the_role_counts() -> None:
    old = {**RESULT, "tested_on": "2026-10-01", "result": "failed"}
    same_day = {**RESULT, "result": "flaky"}
    gpu = {**RESULT, "role": "gpu-host", "tested_on": "2026-12-01"}
    wsl = {**RESULT, "role": "wsl2-host", "environment": "wsl2", "tested_on": "2026-12-01"}
    latest = real_machine.latest
    assert latest([], "baremetal") is None
    assert latest([gpu, wsl], "baremetal") is None
    assert latest([RESULT, old, gpu, wsl], "baremetal") is RESULT
    assert latest([RESULT, same_day], "baremetal") is same_day
    assert latest([same_day, RESULT], "baremetal") is RESULT
    assert latest([RESULT, gpu, wsl], "wsl2") is wsl


def test_the_command_records_a_result_of_a_commit_this_repository_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = cli._git("rev-parse", "HEAD")
    tree = cli._git("rev-parse", "HEAD^{tree}")
    today = dt.datetime.now(dt.UTC).date().isoformat()
    result = {**RESULT, "commit": commit, "tree": tree, "tested_on": today}
    results, returned = files(tmp_path, result)
    monkeypatch.setattr(cli, "REAL_MACHINE_RESULTS", results)
    assert cli.main(["record-real-machine", str(returned)]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"recorded: passed on a bare-metal-host (baremetal, {today}, commit ")
    assert "run make generate and commit both" in out
    assert real_machine.load(results) == [result]
    # A tree, a commit it does not have, and a file that does not exist.
    files(tmp_path, {**result, "commit": tree})
    assert cli.main(["record-real-machine", str(returned)]) == 2
    assert f"this repository has no commit {tree}" in capsys.readouterr().err
    files(tmp_path, {**result, "commit": "0" * 40})
    assert cli.main(["record-real-machine", str(returned)]) == 2
    assert "refused: " in (err := capsys.readouterr().err)
    assert "this repository has no commit " + "0" * 40 in err
    assert cli.main(["record-real-machine", str(tmp_path / "gone.yml")]) == 2
    assert len(real_machine.load(results)) == 1


def test_a_commit_is_looked_up_by_its_own_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=r", "-c", "user.email=r@example.com",
             "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        return done.stdout.strip()

    git("init", "--quiet")
    # 23:30 on 31 October, two hours behind UTC: 1 November there.
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-10-31T23:30:00-02:00")
    git("commit", "--quiet", "--allow-empty", "--message", "one")
    git("tag", "--annotate", "--message", "one", "v1")
    commit, tree, tag = (git("rev-parse", name) for name in ("HEAD", "HEAD^{tree}", "v1"))
    assert tag != commit
    monkeypatch.setattr(cli, "INFRA", tmp_path)
    assert cli.commit_of(commit) == (tree, "2026-11-01")
    # A signed commit (as GitHub's merge commits are) whose signature the
    # user's git checks, and a commit replaced by another.
    gpg = tmp_path / "gpg"
    gpg.write_text("#!/bin/sh\necho 'gpg: no public key' >&2\nexit 1\n", encoding="utf-8")
    gpg.chmod(0o755)
    git("config", "gpg.program", str(gpg))
    git("config", "log.showSignature", "true")
    header, message = git("cat-file", "commit", commit).split("\n\n", 1)
    raw = tmp_path / "commit"
    raw.write_text(
        f"{header}\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n"
        f" -----END PGP SIGNATURE-----\n\n{message}\n",
        encoding="utf-8",
    )
    signed = git("hash-object", "-t", "commit", "-w", str(raw))
    assert git("show", "--no-patch", "--format=%H", signed).startswith("gpg: ")
    assert cli.commit_of(signed) == (tree, "2026-11-01")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-01T00:00:00Z")
    git("commit", "--quiet", "--allow-empty", "--message", "two")
    git("replace", commit, "HEAD")
    assert cli.commit_of(commit) == (tree, "2026-11-01")
    assert cli.commit_of(tree) is None
    assert cli.commit_of(tag) is None
    assert cli.commit_of("0" * 40) is None
