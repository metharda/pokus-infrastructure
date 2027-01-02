"""Tests for bootstrap.sh and its libraries.

Nothing here provisions anything. ``bootstrap.sh`` itself only runs as an
unprivileged user (it stops at the root check), and ``main`` only runs with
every ``stage_*`` function replaced by a stub.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import collection_testlib
import jsonschema
import pytest
import yaml
from bashlib import BOOTSTRAP, INFRA, bash, q
from pinka_lab.checks import CHECKS
from pinka_lab.cli import build_parser
from pinka_lab.doctor import Finding, render_json
from pinka_lab.doctor import exit_code as doctor_exit_code
from pinka_lab.smoke import smoke_checks

FIXTURES = INFRA / "preflight" / "tests" / "fixtures"
CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")
UNPRIVILEGED = (
    ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups"] if os.geteuid() == 0 else []
)


def run_unprivileged(
    script: Sequence[str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command as an unprivileged user (nobody when the tests run as root)."""
    return subprocess.run(
        [*UNPRIVILEGED, *script],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
    )


def profile(tmp_path: Path, fixture: str, name: str = "profile.json") -> Path:
    """Write the host profile preflight produces for a fixture (with its ``args.json``)."""
    path = tmp_path / name
    args = FIXTURES / fixture / "args.json"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pinka_preflight",
            "--root",
            str(FIXTURES / fixture),
            "--offline",
            "--quiet",
            "--output",
            str(path),
            *(json.loads(args.read_text()) if args.exists() else []),
        ],
        cwd=INFRA / "preflight",
        check=False,
        capture_output=True,
    )
    assert path.exists()
    return path


# --- command line --------------------------------------------------------------


def test_help_lists_every_option() -> None:
    res = run_unprivileged(["bash", str(BOOTSTRAP / "bootstrap.sh"), "--help"])
    assert res.returncode == 0
    assert res.stdout.startswith(
        "Usage: sudo ./bootstrap/bootstrap.sh [--machine <name>] [options]"
    )
    for option in (
        "--machine",
        "--ref",
        "--restore",
        "--tags",
        "--skip-tags",
        "--check",
        "--accept-degraded",
        "--accept-experimental",
        "--force-unsupported",
        "--refresh-profile",
        "--allow-reboot",
        "--allow-dirty",
        "--adopt-incus",
        "--accept-mok-enrollment",
        "--mok-password-stdin",
        "--allow-community-repos",
        "--offline",
        "--non-interactive",
        "--vault-password-file",
        "--answers",
        "--tui",
        "--no-tui",
        "--inspect-platform",
        "--replace-platform",
        "--help",
    ):
        assert option in res.stdout


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "--machine is required"),
        (["--bogus"], "unknown option: --bogus"),
        (["--machine"], "option --machine needs a value"),
        (["--machine", "Bad_Name"], "invalid machine name"),
        (["--machine", "-starts-with-dash"], "invalid machine name"),
        (["--machine", "lab1", "--tags", "base images"], "invalid tag list"),
        (["--machine", "lab1", "--skip-tags", "images,"], "invalid tag list"),
        (["--machine", "lab1", "--tui", "--non-interactive"], "exclude each other"),
        (["--machine", "lab1", "--tui", "--mok-password-stdin"], "exclude each other"),
        (["--machine", "lab1", "--answers", "/nonexistent/answers.yml"], "is not readable"),
        (["--machine", "lab1", "--vault-password-file", "/nonexistent/pass"], "is not readable"),
        (["--machine", "lab1", "--replace-platform"], "needs a value"),
        (["--machine", "lab1", "--replace-platform", "Old-One"], "invalid platform name"),
        (["--machine", "lab1", "--replace-platform", "x"], "invalid platform name"),
        (["--machine", "lab1", "--restore=yes"], "option --restore takes no value"),
        (["--machine", "lab1", "--ref", "v1\x7f"], "invalid --ref"),
        (["--machine", "lab1", "--ref", "v1\x85"], "invalid --ref"),
        (["--machine", "lab1", "--ref", "v1\x1b[31m"], "invalid --ref"),
        (["--machine", "lab1", "--ref", "-x"], "invalid --ref"),
        (["--machine", "lab1", "--skip-tags=images,"], "invalid tag list"),
        (["--machine", "lab1", "--inspect-platform", "--check"], "--inspect-platform excludes"),
        (["--machine", "lab1", "--inspect-platform", "--restore"], "--inspect-platform excludes"),
        (
            ["--machine", "lab1", "--inspect-platform", "--tags", "base"],
            "--inspect-platform excludes",
        ),
    ],
)
def test_usage_errors_exit_64(args: list[str], message: str) -> None:
    res = run_unprivileged(["bash", str(BOOTSTRAP / "bootstrap.sh"), *args])
    assert res.returncode == 64
    assert message in res.stderr
    assert not CONTROL.search(res.stderr.replace("\n", "")), res.stderr  # never echoed


def test_a_ref_of_the_ref_characters_is_accepted() -> None:
    for ref in ("v1.2.3", "main", "release/2026.11", "0" * 40):
        res = bash(f"parse_args --machine lab1 --ref {ref} && validate_args && echo ok")
        assert res.stdout.strip() == "ok", (ref, res.stderr)


def test_an_option_value_may_follow_an_equals_sign() -> None:
    res = bash(
        """
        parse_args --machine=lab1 --skip-tags=images,models --tags=base \\
          --replace-platform=refplat --ref=v1=x
        echo "$OPT_MACHINE|$OPT_SKIP_TAGS|$OPT_TAGS|$OPT_REPLACE_PLATFORM|$OPT_REF"
        """
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "lab1|images,models|base|refplat|v1=x"


def test_bootstrap_accepts_every_option_the_tui_passes_on() -> None:
    # The TUI runs bootstrap with the operator's overrides and its own options.
    from pinka_installer.tui.model import Wizard  # noqa: PLC0415 - the installer's package

    wizard = Wizard()
    wizard.consents = {"accept_degraded", "accept_mok_enrollment"}
    wizard.answers.mode = "restore"
    wizard.answers.images_build = ["example-image"]
    wizard.build_images_now = False
    wizard.mok_password = "x"  # noqa: S105 - a test value
    passthrough = ["--allow-dirty", "--tags=base,images", "--replace-platform=refplat"]
    options = wizard.bootstrap_options(passthrough)
    assert "--skip-tags=images" in options
    res = bash(
        f"""
        validate_args() {{ :; }}
        parse_args --machine lab1 --non-interactive {" ".join(q(o) for o in options)}
        echo "$OPT_SKIP_TAGS|$OPT_TAGS|$OPT_REPLACE_PLATFORM|$OPT_RESTORE|$OPT_MOK_PASSWORD_STDIN"
        """
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "images|base,images|refplat|true|true"


def test_requires_root() -> None:
    res = run_unprivileged(["bash", str(BOOTSTRAP / "bootstrap.sh"), "--machine", "lab1"])
    assert res.returncode == 77
    assert "must run as root" in res.stderr
    assert "sudo" in res.stderr


def test_interactive_and_tui_decisions() -> None:
    script = """
    OPT_NON_INTERACTIVE=true; is_interactive && echo interactive || echo plain
    OPT_NON_INTERACTIVE=false; OPT_TUI=on; use_tui && echo tui-on
    OPT_TUI=off; use_tui || echo tui-off
    OPT_TUI=auto; use_tui || echo tui-auto-no-tty
    """
    res = bash(script)
    assert res.stdout.split() == ["plain", "tui-on", "tui-off", "tui-auto-no-tty"]


# --- logging and events ------------------------------------------------------------


def test_json_escape_and_events(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    text = 'quote " backslash \\ tab \t newline \n bell \a end'
    res = bash(
        f"""
        emit_event bootstrap.stage git started
        emit_event bootstrap.signal ansible signaled 75 {q(text)}
        """,
        env={"PINKA_EVENTS_FILE": str(events)},
    )
    assert res.returncode == 0, res.stderr
    lines = [json.loads(line) for line in events.read_text().splitlines()]
    assert lines[0]["type"] == "bootstrap.stage"
    assert lines[0]["status"] == "started"
    assert "exit_code" not in lines[0]
    assert lines[1]["exit_code"] == 75
    assert lines[1]["message"] == text
    assert lines[1]["ts"].endswith("Z")


def test_no_events_without_events_file() -> None:
    res = bash("emit_event bootstrap.stage git started; echo done", env={"PINKA_EVENTS_FILE": ""})
    assert res.stdout.strip() == "done"


# --- preflight gate ------------------------------------------------------------------


def gate(
    tmp_path: Path,
    fixture: str,
    *,
    flags: str = "",
    interactive: bool = False,
    answer: str = "",
    outcome: str | None = None,
    needs_action: str | None = None,
) -> tuple[int, str, str]:
    """Run gate_check on a fixture profile; returns (code, granted overrides, stderr)."""
    path = profile(tmp_path, fixture)
    data = json.loads(path.read_text())
    actions = needs_action if needs_action is not None else json.dumps(data["needs_action"])
    script = f"""
    {flags}
    INTERACTIVE={"true" if interactive else "false"}
    rc=0
    gate_check {q(outcome or data["outcome"])} {q(data["tier"])} {q(actions)} {q(path)} || rc=$?
    echo "$rc ${{GRANTED_OVERRIDES[*]}}"
    """
    res = bash(script, stdin=answer)
    code, _, granted = res.stdout.strip().partition(" ")
    return int(code), granted, res.stderr


def test_gate_supported(tmp_path: Path) -> None:
    assert gate(tmp_path, "ubuntu2404-baremetal-nvidia-driver-loaded")[:2] == (0, "")


def test_gate_degraded_needs_consent(tmp_path: Path) -> None:
    code, granted, err = gate(tmp_path, "ubuntu2404-wsl2-gpu-nokvm")
    assert (code, granted) == (10, "")
    assert "vm_targets" in err  # the disabled features are listed
    assert "--accept-degraded" in err


def test_gate_degraded_with_flag(tmp_path: Path) -> None:
    flags = "OPT_ACCEPT_DEGRADED=true"
    assert gate(tmp_path, "ubuntu2404-wsl2-gpu-nokvm", flags=flags)[:2] == (0, "")


def test_gate_degraded_interactive(tmp_path: Path) -> None:
    yes = gate(tmp_path, "ubuntu2404-wsl2-gpu-nokvm", interactive=True, answer="yes\n")
    assert yes[:2] == (0, "accept_degraded")
    assert "Continue with these features disabled? [y/N]" in yes[2]
    no = gate(tmp_path, "ubuntu2404-wsl2-gpu-nokvm", interactive=True, answer="\n")
    assert no[:2] == (10, "")


def test_gate_unsupported(tmp_path: Path) -> None:
    assert gate(tmp_path, "docker-container")[0] == 20
    forced = gate(tmp_path, "docker-container", flags="OPT_FORCE_UNSUPPORTED=true")
    assert forced[0] == 0
    assert "--force-unsupported" in forced[2]


def test_gate_force_does_not_skip_needed_actions(tmp_path: Path) -> None:
    code, _, err = gate(
        tmp_path,
        "docker-container",
        flags="OPT_FORCE_UNSUPPORTED=true",
        needs_action='[{"id": "x"}]',
    )
    assert code == 30
    assert "does not skip it" in err


def test_gate_needs_action(tmp_path: Path) -> None:
    assert gate(tmp_path, "ubuntu2404-wsl2-systemd-off")[0] == 30
    forced = gate(tmp_path, "ubuntu2404-wsl2-systemd-off", flags="OPT_FORCE_UNSUPPORTED=true")
    assert forced[0] == 30


def test_gate_experimental(tmp_path: Path) -> None:
    fixture = "linuxmint22-baremetal"  # experimental tier, degraded outcome
    assert gate(tmp_path, fixture, flags="OPT_ACCEPT_DEGRADED=true")[0] == 11
    both = "OPT_ACCEPT_DEGRADED=true; OPT_ACCEPT_EXPERIMENTAL=true"
    assert gate(tmp_path, fixture, flags=both)[:2] == (0, "")
    asked = gate(tmp_path, fixture, interactive=True, answer="y\ny\n")
    assert asked[:2] == (0, "accept_degraded accept_experimental")
    assert "experimental tier" in asked[2]


def test_gate_unknown_outcome(tmp_path: Path) -> None:
    assert gate(tmp_path, "ubuntu2404-baremetal-no-gpu", outcome="maybe")[0] == 40


# --- Ansible signals and the profile change rule -------------------------------------


def signal_result(tmp_path: Path, rc: int, content: str | None) -> tuple[int, str]:
    signal = tmp_path / "signal.json"
    if content is not None:
        signal.write_text(content)
    res = bash(
        f"""
        code=0
        playbook_result {rc} {q(signal)} || code=$?
        printf '%s|%s|%s' "$code" "$SIGNAL_CODE" "$SIGNAL_MESSAGE"
        """
    )
    code, signal_code, message = res.stdout.split("|", 2)
    return int(code), f"{signal_code}|{message}"


@pytest.mark.parametrize("code", [65, 75, 76, 77])
def test_playbook_signal(tmp_path: Path, code: int) -> None:
    message = "Run on Windows: wsl --terminate <distro>\nthen re-run bootstrap"
    content = json.dumps({"code": code, "message": message})
    assert signal_result(tmp_path, 2, content) == (code, f"{code}|{message}")


@pytest.mark.parametrize(
    ("code", "allow", "check", "rebooted"),
    [
        (76, "true", "false", True),
        (76, "false", "false", False),
        (76, "true", "true", False),
        (75, "true", "false", False),
        (77, "true", "false", False),
    ],
)
def test_reboot_only_with_allow_reboot(
    tmp_path: Path, code: int, allow: str, check: str, rebooted: bool
) -> None:
    stubs = tmp_path / "bin"
    stubs.mkdir()
    calls = tmp_path / "shutdown.calls"
    shutdown = stubs / "shutdown"
    shutdown.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >>{q(calls)}\n')
    shutdown.chmod(0o755)
    signal = tmp_path / "bootstrap-signal.json"
    signal.write_text(json.dumps({"code": code, "message": "A reboot is required."}))
    res = bash(
        f"""
        OPT_ALLOW_REBOOT={allow} OPT_CHECK={check} PATH={q(stubs)}:$PATH
        code=0
        playbook_result 2 {q(signal)} || code=$?
        printf '\n%s' "$code"
        """
    )
    assert res.stdout.splitlines()[-1] == str(code), res.stderr
    assert calls.exists() is rebooted
    if rebooted:
        assert calls.read_text().startswith("-r +1 ")
        assert "reboots in one minute" in res.stderr


# --- Secure Boot: MOK password and import ---------------------


def mok_run(
    tmp_path: Path, setup: str, *, mokutil_rc: int = 0, stdin: str = ""
) -> tuple[int, str, str, str]:
    """playbook_result on a reboot signal that names a MOK key.

    Returns (exit code, mokutil calls, mokutil's standard input, output).
    """
    stubs = tmp_path / "bin"
    stubs.mkdir(parents=True)
    calls, given = tmp_path / "mokutil.calls", tmp_path / "mokutil.stdin"
    mokutil = stubs / "mokutil"
    mokutil.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >>{q(calls)}\ncat >>{q(given)}\nexit {mokutil_rc}\n'
    )
    mokutil.chmod(0o755)
    signal = tmp_path / "bootstrap-signal.json"
    key = "/var/lib/shim-signed/mok/MOK.der"
    signal.write_text(json.dumps({"code": 76, "message": "Reboot.", "mok_key": key}))
    res = bash(
        f"""
        PATH={q(stubs)}:$PATH
        {setup}
        code=0
        playbook_result 2 {q(signal)} || code=$?
        printf '\n%s|%s|%s' "$code" "$SIGNAL_CODE" "${{#MOK_PASSWORD}}"
        """,
        stdin=stdin,
    )
    last = res.stdout.splitlines()[-1]
    code, signal_code, left = last.split("|")
    assert code == signal_code  # the state file records what bootstrap returns
    assert left == "0"  # the password is gone once mokutil had it (or failed)
    return int(code), read_if_any(calls), read_if_any(given), res.stdout + res.stderr


def read_if_any(path: Path) -> str:
    """A file's text, or an empty string if it was never written."""
    return path.read_text() if path.exists() else ""


def test_mok_import_with_the_password_on_stdin(tmp_path: Path) -> None:
    code, calls, given, err = mok_run(tmp_path, "MOK_PASSWORD='one time'")
    assert code == 76
    assert calls == "--import /var/lib/shim-signed/mok/MOK.der\n"
    assert given == "one time\none time\n"
    assert "Enroll MOK" in err
    assert "one time" not in err


def test_mok_import_asks_on_a_terminal(tmp_path: Path) -> None:
    code, _, given, err = mok_run(tmp_path, "INTERACTIVE=true", stdin="pw1\npw1\n")
    assert (code, given) == (76, "pw1\npw1\n")
    assert "One-time MOK password" in err
    code, calls, _, err = mok_run(tmp_path / "x", "INTERACTIVE=true", stdin="pw1\npw2\n")
    assert (code, calls) == (77, "")
    assert "differ" in err


def test_mok_import_without_a_password(tmp_path: Path) -> None:
    code, calls, _, err = mok_run(tmp_path, "")
    assert (code, calls) == (77, "")
    assert "sudo mokutil --import /var/lib/shim-signed/mok/MOK.der" in err


def test_mok_import_failure_is_an_operator_action(tmp_path: Path) -> None:
    code, calls, _, err = mok_run(tmp_path, "MOK_PASSWORD=pw", mokutil_rc=1)
    assert code == 77
    assert calls
    assert "mokutil --import /var/lib/shim-signed/mok/MOK.der failed" in err


def test_no_mok_import_in_check_mode(tmp_path: Path) -> None:
    code, calls, _, _ = mok_run(tmp_path, "OPT_CHECK=true MOK_PASSWORD=pw")
    assert (code, calls) == (76, "")


def test_reboot_signal_without_a_key_imports_nothing(tmp_path: Path) -> None:
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "mokutil").write_text("#!/bin/sh\nexit 99\n")
    (stubs / "mokutil").chmod(0o755)
    signal = tmp_path / "signal.json"
    signal.write_text(json.dumps({"code": 76, "message": "A MOK is waiting for enrollment."}))
    res = bash(
        f"""
        PATH={q(stubs)}:$PATH MOK_PASSWORD=pw
        code=0
        playbook_result 2 {q(signal)} || code=$?
        printf '\n%s|%s' "$code" "$MOK_PASSWORD"
        """
    )
    assert res.stdout.splitlines()[-1] == "76|pw"


def test_planned_mok_enrollment_needs_the_password_first(tmp_path: Path) -> None:
    consent = profile(tmp_path, "ubuntu2404-baremetal-nvidia-no-driver-secureboot-consent")
    other = profile(tmp_path, "ubuntu2404-baremetal-no-gpu", "other.json")
    script = """
    profile_tool() {
      PYTHONPATH="$INFRA_DIR/preflight" pinka_python -m pinka_preflight.profile_tool "$@"
    }
    rc=0; require_mok_password "$1" || rc=$?; printf '\n%s|%s' "$rc" "${#MOK_PASSWORD}"
    """
    cases = [
        (other, "", "", "0|0"),
        (consent, "", "", "77|0"),
        (consent, "OPT_CHECK=true", "", "0|0"),
        (consent, "MOK_PASSWORD=pw", "", "0|2"),
        (consent, "INTERACTIVE=true", "abc\nabc\n", "0|3"),
    ]
    for path, setup, stdin, expected in cases:
        res = bash(f"set -- {q(path)}\n{setup}\n{script}", stdin=stdin)
        assert res.stdout.splitlines()[-1] == expected, (path.name, setup, res.stderr)
    res = bash(f"set -- {q(consent)}\n{script}")
    assert "--mok-password-stdin" in res.stderr


@pytest.mark.parametrize(
    ("stdin", "code", "length"),
    [("one time\nrest\n", 0, "8"), ("\n", 64, ""), ("", 64, "")],
)
def test_mok_password_from_stdin(stdin: str, code: int, length: str) -> None:
    res = bash(
        """
        OPT_MOK_PASSWORD_STDIN=true
        read_mok_password_stdin || exit "$?"
        printf '%s' "${#MOK_PASSWORD}"
        """,
        stdin=stdin,
    )
    assert (res.returncode, res.stdout) == (code, length)
    if code:
        assert "no password" in res.stderr


def test_nvidia_driver_mode_comes_from_the_machine(tmp_path: Path) -> None:
    host_vars = tmp_path / "ansible" / "inventory" / "host_vars"
    group_vars = tmp_path / "ansible" / "group_vars" / "all"
    host_vars.mkdir(parents=True)
    group_vars.mkdir(parents=True)
    (group_vars / "main.yml").write_text("# defaults\ninstall_nvidia_driver: skip  # comment\n")
    cases = {
        "manual": "install_nvidia_driver: manual # we install it\n",
        "auto": "x: 1\ninstall_nvidia_driver: 'auto'\n",
        "skip": "machine_note: none\n",  # not set: the group default
    }
    for expected, text in cases.items():
        (host_vars / "lab1.yml").write_text(text)
        res = bash(f"INFRA_DIR={q(tmp_path)} OPT_MACHINE=lab1; nvidia_driver_mode")
        assert res.stdout == expected, res.stderr
    (host_vars / "lab1.yml").write_text("install_nvidia_driver: sometimes\n")
    res = bash(f"INFRA_DIR={q(tmp_path)} OPT_MACHINE=lab1; nvidia_driver_mode")
    assert res.returncode == 77
    assert "must be auto, manual or skip" in res.stderr
    (group_vars / "main.yml").unlink()
    (host_vars / "lab1.yml").unlink()
    res = bash(f"INFRA_DIR={q(tmp_path)} OPT_MACHINE=lab1; nvidia_driver_mode")
    assert res.stdout == "auto"


def test_the_repository_default_driver_mode_is_auto() -> None:
    res = bash("OPT_MACHINE=example-machine; nvidia_driver_mode")
    assert res.stdout == "auto", res.stderr


@pytest.mark.parametrize(
    ("rc", "content", "expected"),
    [
        (0, None, 0),
        (0, '{"code": 75, "message": "stale"}', 0),
        (2, None, 60),
        (4, "not json", 60),
        (2, '{"code": 99, "message": "unknown"}', 60),
        (2, '{"message": "no code"}', 60),
        (2, '{"code": 76, "message": "x", "mok_key": "a\\nb"}', 60),
    ],
)
def test_playbook_results_without_signal(
    tmp_path: Path, rc: int, content: str | None, expected: int
) -> None:
    assert signal_result(tmp_path, rc, content) == (expected, "|")


@pytest.mark.parametrize(
    ("state", "accepted"),
    [
        (None, False),
        ({"result": "success"}, False),
        ({"result": "signal"}, True),
        ("garbage", False),
    ],
)
def test_profile_change_accepted(tmp_path: Path, state: object, accepted: bool) -> None:
    path = tmp_path / "bootstrap-state.json"
    if isinstance(state, dict):
        path.write_text(json.dumps(state))
    elif state is not None:
        path.write_text(str(state))
    res = bash(f"profile_change_accepted {q(path)} && echo yes || echo no")
    assert res.stdout.strip() == ("yes" if accepted else "no")


# --- state file and Ansible variables --------------------------------------------------


STATE_SETUP = """
OPT_MACHINE=lab1 OPT_TAGS=base,ssh OPT_SKIP_TAGS='' OPT_ACCEPT_DEGRADED=false
OPT_FORCE_UNSUPPORTED=true OPT_ALLOW_DIRTY=true OPT_RESTORE=true
GIT_COMMIT=0123456789abcdef0123456789abcdef01234567
GIT_INFRA_TREE=fedcba9876543210fedcba9876543210fedcba98
GIT_INFRA_DIRTY=true STARTED_AT=2026-10-05T09:00:00Z LOG_FILE='/var/log/pinka-bootstrap/x "y".log'
LAST_STAGE=doctor GRANTED_OVERRIDES=(accept_degraded)
"""


def test_state_json(tmp_path: Path) -> None:
    res = bash(STATE_SETUP + "state_json 1 2026-10-05T10:00:00Z")
    state = json.loads(res.stdout)
    assert state["schema_version"] == 1
    assert state["machine"] == "lab1"
    assert state["repo_commit"].startswith("0123")
    assert state["infra_dirty"] is True
    assert state["ref"] == "HEAD"
    # pinka uninstall runs bootstrap from this checkout.
    assert state["infra_dir"] == str(INFRA)
    assert state["tags"] == ["base", "ssh"]
    assert state["skip_tags"] == []
    assert state["overrides"]["accept_degraded"] is True  # granted interactively
    assert state["overrides"]["force_unsupported"] is True
    assert state["overrides"]["accept_experimental"] is False
    assert state["overrides"]["accept_mok_enrollment"] is False
    assert state["overrides"]["replace_platform"] == ""
    assert state["result"] == "doctor_warnings"
    assert state["exit_code"] == 1
    # Doctor's lists are empty until doctor_outcome sets them.
    assert state["doctor"] == {"warnings": [], "failures": []}
    assert state["signal"] is None
    assert state["log_file"] == '/var/log/pinka-bootstrap/x "y".log'
    assert (state["started_at"], state["finished_at"]) == (
        "2026-10-05T09:00:00Z",
        "2026-10-05T10:00:00Z",
    )


@pytest.mark.parametrize(
    ("rc", "signal", "result"),
    [(0, "", "success"), (2, "", "doctor_failures"), (60, "", "failed"), (76, "76", "signal")],
)
def test_state_result_names(rc: int, signal: str, result: str) -> None:
    script = (
        STATE_SETUP + f"SIGNAL_CODE={q(signal)} SIGNAL_MESSAGE='reboot now'\nstate_json {rc} now"
    )
    state = json.loads(bash(script).stdout)
    assert state["result"] == result
    if signal:
        assert state["signal"] == {"code": 76, "message": "reboot now"}


def test_write_state_is_atomic_and_world_readable(tmp_path: Path) -> None:
    target = tmp_path / "etc" / "bootstrap-state.json"
    res = bash(STATE_SETUP + f"write_state 0 {q(target)}")
    assert res.returncode == 0, res.stderr
    assert json.loads(target.read_text())["result"] == "success"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert [p.name for p in target.parent.iterdir()] == ["bootstrap-state.json"]


def doctor_report(path: Path, findings: Sequence[tuple[str, str, str]]) -> int:
    """Write doctor's JSON report with pinka's own writer; return its exit code."""
    rows = [Finding(i, f"{i} holds.", sev, result, "", "") for i, sev, result in findings]
    path.write_text(render_json(rows, "lab1", "2026-10-05T10:00:00Z"), encoding="utf-8")
    return doctor_exit_code(rows)


DOCTOR_RUNS = {
    "passed": [("lab.root", "error", "pass"), ("time.sync", "warning", "skip")],
    "warnings": [
        ("time.sync", "warning", "fail"),
        ("backup.recent", "warning", "fail"),
        ("lab.root", "error", "pass"),
    ],
    "failures": [
        ("lab.root", "error", "fail"),
        ("time.sync", "warning", "fail"),
        ("incus.pool", "error", "fail"),
        ("backup.recent", "warning", "pass"),
    ],
}


@pytest.mark.parametrize(
    ("run", "code", "warnings", "failures"),
    [
        ("passed", 0, [], []),
        ("warnings", 1, ["backup.recent", "time.sync"], []),
        ("failures", 2, ["time.sync"], ["incus.pool", "lab.root"]),
    ],
)
def test_doctor_outcome_keeps_the_failed_checks_sorted(
    tmp_path: Path, run: str, code: int, warnings: list[str], failures: list[str]
) -> None:
    report = tmp_path / "doctor-report.json"
    assert doctor_report(report, DOCTOR_RUNS[run]) == code
    res = bash(STATE_SETUP + f"doctor_outcome {code} {q(report)}\nstate_json $FINAL_RC now")
    assert res.returncode == 0, res.stderr
    state = json.loads(res.stdout)
    assert (state["exit_code"], state["doctor"]) == (
        code,
        {"warnings": warnings, "failures": failures},
    )
    assert res.stderr == ""


def mutated(run: str, change: Callable[[dict[str, Any]], object]) -> Callable[[Path], None]:
    """A report of doctor's own writer for RUN, changed by CHANGE."""

    def write(path: Path) -> None:
        doctor_report(path, DOCTOR_RUNS[run])
        data = json.loads(path.read_text(encoding="utf-8"))
        change(data)
        path.write_text(json.dumps(data), encoding="utf-8")

    return write


def check_field(index: int, key: str, value: object) -> Callable[[dict[str, Any]], object]:
    """Set KEY of the INDEXth check to VALUE."""
    return lambda data: data["checks"][index].__setitem__(key, value)


DISAGREEING_REPORTS: dict[str, tuple[int, Callable[[Path], object] | None]] = {
    # doctor ended without writing its report
    "missing, status 1": (1, None),
    "missing, status 0": (0, None),
    "malformed": (1, lambda path: path.write_text("{", encoding="utf-8")),
    "unreadable": (1, lambda path: path.mkdir()),
    "exit code differs": (1, mutated("failures", lambda _data: None)),
    "no exit code": (1, mutated("warnings", lambda data: data.pop("exit_code"))),
    "boolean exit code": (1, mutated("warnings", lambda data: data.__setitem__("exit_code", True))),
    # a failed check, but doctor said 0
    "lists differ": (0, mutated("warnings", lambda data: data.__setitem__("exit_code", 0))),
    # only warnings failed, but doctor said 2
    "status 2, warnings only": (
        2,
        mutated("warnings", lambda data: data.__setitem__("exit_code", 2)),
    ),
    # a failed check in neither list
    "unknown severity": (1, mutated("warnings", check_field(0, "severity", "info"))),
    "duplicate": (2, mutated("failures", lambda data: data["checks"].append(data["checks"][0]))),
    "ID not a string": (1, mutated("warnings", check_field(0, "id", 7))),
    "empty ID": (1, mutated("warnings", check_field(0, "id", ""))),
    "ID with a newline": (1, mutated("warnings", check_field(0, "id", "time.sync\n"))),
    # the state file's schema would refuse it
    "ID outside the pattern": (1, mutated("warnings", check_field(0, "id", "Time.Sync"))),
    # an empty mapping would read as no failed check, and status 0 agrees
    "checks not a list": (0, mutated("passed", lambda data: data.__setitem__("checks", {}))),
    "a check not an object": (1, mutated("warnings", lambda data: data["checks"].append("x"))),
}


@pytest.mark.parametrize("case", sorted(DISAGREEING_REPORTS))
def test_doctor_outcome_without_a_report_that_agrees_counts_as_failures(
    tmp_path: Path, case: str
) -> None:
    rc, write = DISAGREEING_REPORTS[case]
    report = tmp_path / "doctor-report.json"
    if write is not None:
        write(report)
    res = bash(STATE_SETUP + f"doctor_outcome {rc} {q(report)}\nstate_json $FINAL_RC now")
    assert res.returncode == 0, res.stderr
    state = json.loads(res.stdout)
    assert (state["exit_code"], state["result"]) == (2, "doctor_failures")
    assert state["doctor"] == {"warnings": [], "failures": []}
    (line,) = res.stderr.splitlines()
    assert line.endswith(
        f"[ERROR] doctor's report {report} is missing or does not agree with its exit status "
        f"{rc}; counted as failures"
    )


def test_doctor_outcome_of_an_unknown_exit_status(tmp_path: Path) -> None:
    res = bash(
        STATE_SETUP + f"doctor_outcome 70 {q(tmp_path / 'none.json')}\nstate_json $FINAL_RC now"
    )
    assert res.returncode == 0, res.stderr
    state = json.loads(res.stdout)
    assert (state["exit_code"], state["doctor"]) == (2, {"warnings": [], "failures": []})
    (line,) = res.stderr.splitlines()
    assert line.endswith("[ERROR] doctor ended with exit status 70; counted as failures")


def test_stage_doctor_reads_the_report_it_asked_doctor_for() -> None:
    # The stage itself runs /usr/local/bin/pinka; its text ties the report
    # doctor writes to the one doctor_outcome reads, in bootstrap's own
    # directory, removed first so a report of an earlier run is never read.
    body = bash("declare -f stage_doctor").stdout
    lines = [line.strip() for line in body.splitlines()]
    directory = lines.index('install -d -m 0700 "$RUN_DIR";')
    report = lines.index('rm -f -- "$DOCTOR_REPORT";')
    run = lines.index('"$PINKA_LAB" doctor --report "$DOCTOR_REPORT" || rc=$?;')
    outcome = lines.index('doctor_outcome "$rc" "$DOCTOR_REPORT";')
    assert directory < report < run < outcome
    assert bash('echo "$DOCTOR_REPORT"').stdout.strip() == "/run/pinka/bootstrap/doctor-report.json"
    # pinka's doctor takes the option.
    args = build_parser().parse_args(
        ["doctor", "--report", "/run/pinka/bootstrap/doctor-report.json"]
    )
    assert (args.command, args.report) == ("doctor", "/run/pinka/bootstrap/doctor-report.json")


BOOTSTRAP_STATE_SCHEMA = INFRA / "contract" / "records" / "bootstrap-state.schema.json"


@pytest.mark.parametrize(
    "script",
    [
        "state_json 0 2026-10-05T10:00:00Z",
        "DOCTOR_WARNINGS='[\"time.sync\"]' DOCTOR_FAILURES='[\"lab.root\"]'\n"
        "GIT_SOURCE=package RELEASE_TAG=v1.2.3 OPT_REF=v1.2.3\n"
        "state_json 2 2026-10-05T10:00:00Z",
        "SIGNAL_CODE=76 SIGNAL_MESSAGE='reboot now' OPT_TAGS=''\n"
        "OPT_REPLACE_PLATFORM=oldplat\nstate_json 76 2026-10-05T10:00:00Z",
        "LAST_STAGE=ansible\nstate_json 60 2026-10-05T10:00:00Z",
    ],
)
def test_the_state_file_follows_the_published_schema(script: str) -> None:
    schema = json.loads(BOOTSTRAP_STATE_SCHEMA.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    state = json.loads(bash(STATE_SETUP + script).stdout)
    jsonschema.Draft202012Validator(schema).validate(state)
    # Every field is required: the schema names exactly what bootstrap writes.
    assert schema["required"] == list(state)
    assert schema["properties"]["overrides"]["required"] == list(state["overrides"])


def test_every_doctor_check_id_fits_the_schema() -> None:
    schema = json.loads(BOOTSTRAP_STATE_SCHEMA.read_text(encoding="utf-8"))
    pattern = re.compile(schema["$defs"]["check_id"]["pattern"])
    # doctor_lists refuses a report with any other ID, with the same pattern.
    stages = (BOOTSTRAP / "lib" / "stages.sh").read_text(encoding="utf-8")
    assert f'CHECK_ID = re.compile(r"{pattern.pattern}")' in stages
    blueprints = [
        yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in sorted((INFRA / "images").glob("*/image.yaml"))
    ]
    ids = [c.id for c in CHECKS] + [c.id for c in smoke_checks(blueprints)]
    assert len(ids) > len(CHECKS) + 1
    assert [i for i in ids if not pattern.fullmatch(i)] == []


def test_extra_vars_json(tmp_path: Path) -> None:
    path = profile(tmp_path, "ubuntu2404-wsl2-gpu-nokvm")
    res = bash(STATE_SETUP + f"OPT_CHECK=true OPT_ALLOW_REBOOT=false\nextra_vars_json {q(path)}")
    data = json.loads(res.stdout)
    assert data["host_profile"] == json.loads(path.read_text())
    assert data["pinka_bootstrap"]["check"] is True
    assert data["pinka_bootstrap"]["allow_reboot"] is False
    assert data["pinka_bootstrap"]["machine"] == "lab1"
    assert data["pinka_bootstrap"]["signal_file"] == "/run/pinka/bootstrap-signal.json"
    assert data["pinka_bootstrap"]["inspect_platform"] is False
    assert data["pinka_bootstrap"]["replace_platform"] == ""
    res = bash(
        STATE_SETUP
        + "OPT_INSPECT_PLATFORM=true OPT_REPLACE_PLATFORM=refplat\n"
        + f"extra_vars_json {q(path)}"
    )
    data = json.loads(res.stdout)
    assert data["pinka_bootstrap"]["inspect_platform"] is True
    assert data["pinka_bootstrap"]["replace_platform"] == "refplat"


def test_vault_args(tmp_path: Path) -> None:
    pass_file = tmp_path / "pass"
    pass_file.write_text("x")
    res = bash(
        f"""
        OPT_VAULT_PASSWORD_FILE={q(pass_file)}; vault_args | paste -sd' '
        OPT_VAULT_PASSWORD_FILE=''; INTERACTIVE=true; vault_args
        INTERACTIVE=false; vault_args || echo no-password
        """
    )
    lines = res.stdout.splitlines()
    assert lines[0] == f"--vault-password-file {pass_file}"
    # /etc/pinka/secrets/vault-pass does not exist on a development machine
    assert lines[1:] == ["--ask-vault-pass", "no-password"]


# --- installer front-end -----------------------------------


FAKE_INSTALLER = """
installer() {
  echo "installer $*" >>"$CALLS"
  if [[ " $* " == *" describe "* ]]; then
    [[ -n ${DESCRIBE_FAIL:-} ]] && return 1
    printf 'machine=%s\nmode=%s\nsnapshot=%s\naccept_mok_enrollment=%s\n' \\
      "${ANSWERS_MACHINE:-lab1}" "${ANSWERS_MODE:-fresh}" "${ANSWERS_SNAPSHOT:-}" \\
      "${ANSWERS_MOK:-false}"
  fi
  if [[ " $* " == *" apply "* && -n ${APPLY_FAIL:-} ]]; then return 1; fi
  if [[ " $* " == *" plan "* && -n ${PLAN_FAIL:-} ]]; then return 1; fi
  return 0
}
"""


def frontend(tmp_path: Path, setup: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    calls = tmp_path / "calls"
    answers = tmp_path / "answers.yml"
    answers.write_text("schema_version: 1\n")
    password = tmp_path / "vault-pass"
    password.write_text("x\n")
    res = bash(
        FAKE_INSTALLER
        + f"""
        setup_venv() {{ echo "venv $*" >>"$CALLS"; }}
        enter_stage() {{ :; }}
        leave_stage() {{ :; }}
        OPT_ANSWERS={q(answers)}
        OPT_VAULT_PASSWORD_FILE={q(password)}
        {setup}
        stage_frontend
        echo "machine=$OPT_MACHINE restore=$OPT_RESTORE mok=$OPT_ACCEPT_MOK_ENROLLMENT"
        """,
        env={"CALLS": str(calls), **(env or {})},
    )
    return res.returncode, res.stdout + res.stderr, calls.read_text() if calls.exists() else ""


def test_answers_are_applied_before_preflight(tmp_path: Path) -> None:
    code, out, calls = frontend(tmp_path, "")
    assert code == 0, out
    assert "machine=lab1 restore=false" in out
    assert "venv /opt/pinka/installer-venv" in calls
    assert "installer apply --answers" in calls and "--machine lab1" in calls


def test_the_installer_is_set_up_without_answers_or_tui(tmp_path: Path) -> None:
    # It writes the requirements plan of every run.
    code, out, calls = frontend(tmp_path, "OPT_ANSWERS=''; OPT_MACHINE=lab1")
    assert code == 0, out
    assert "venv /opt/pinka/installer-venv" in calls
    assert "installer apply" not in calls


def test_the_plan_comes_from_the_installer(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    script = FAKE_INSTALLER + f"OPT_MACHINE=lab1; write_plan {q(tmp_path / 'plan.json')}"
    res = bash(script, env={"CALLS": str(calls)})
    assert res.returncode == 0, res.stderr
    assert calls.read_text() == f"installer plan --machine lab1 --output {tmp_path}/plan.json\n"
    res = bash(script, env={"CALLS": str(calls), "PLAN_FAIL": "1"})
    assert res.returncode == 77
    assert "the requirements plan of lab1 cannot be written" in res.stderr


def test_the_play_gets_the_plan(tmp_path: Path) -> None:
    profile = tmp_path / "profile.json"
    profile.write_text("{}")
    res = bash(f"OPT_MACHINE=lab1; extra_vars_json {q(profile)}")
    assert res.returncode == 0, res.stderr
    variables = json.loads(res.stdout)
    assert variables["pinka_bootstrap"]["plan_path"] == "/run/pinka/bootstrap/plan.json"


def test_answers_get_the_replace_option(tmp_path: Path) -> None:
    code, out, calls = frontend(tmp_path, "OPT_REPLACE_PLATFORM=refplat")
    assert code == 0, out
    assert "--replace-platform refplat" in calls
    (tmp_path / "x").mkdir()
    code, out, calls = frontend(tmp_path / "x", "")
    assert code == 0, out
    assert "--replace-platform" not in calls


def test_answers_carry_the_mok_consent(tmp_path: Path) -> None:
    code, out, _ = frontend(tmp_path, "", {"ANSWERS_MOK": "true"})
    assert code == 0, out
    assert "mok=true" in out
    (tmp_path / "x").mkdir()
    code, out, _ = frontend(tmp_path / "x", "")
    assert "mok=false" in out


def test_restore_answers_turn_on_the_restore_stage(tmp_path: Path) -> None:
    code, out, _ = frontend(tmp_path, "", {"ANSWERS_MODE": "restore", "ANSWERS_SNAPSHOT": "latest"})
    assert code == 0, out
    assert "restore=true" in out


@pytest.mark.parametrize(
    ("setup", "env", "code", "message"),
    [
        ("OPT_MACHINE=lab2", {}, 64, "does not match the answers file"),
        ("OPT_VAULT_PASSWORD_FILE=''", {}, 77, "--answers needs --vault-password-file"),
        ("", {"DESCRIBE_FAIL": "1"}, 77, "cannot be used"),
        ("", {"APPLY_FAIL": "1"}, 77, "could not be applied"),
        ("OPT_ANSWERS=''", {}, 64, "--machine is required"),
    ],
)
def test_frontend_refusals(
    tmp_path: Path, setup: str, env: dict[str, str], code: int, message: str
) -> None:
    rc, out, _ = frontend(tmp_path, setup, env)
    assert rc == code, out
    assert message in out


def test_tui_gets_the_operator_overrides() -> None:
    res = bash(
        """
        OPT_ACCEPT_DEGRADED=true; OPT_ALLOW_DIRTY=true; OPT_SKIP_TAGS=images,models
        OPT_ACCEPT_MOK_ENROLLMENT=true; OPT_REPLACE_PLATFORM=refplat
        tui_bootstrap_args
        """
    )
    assert res.stdout.split() == [
        "--accept-degraded",
        "--allow-dirty",
        "--accept-mok-enrollment",
        "--skip-tags=images,models",
        "--replace-platform=refplat",
    ]


def test_unsuitable_terminals_are_refused() -> None:
    res = bash("terminal_problem", env={"TERM": "dumb"})
    assert res.stdout == "TERM is dumb"
    res = bash("terminal_problem", env={"TERM": "xterm-256color"})
    # no terminal in the tests: stty cannot read a size
    assert res.stdout == "no terminal size"


# --- tooling helpers -------------------------------------------------------------------


def test_verify_sha256(tmp_path: Path) -> None:
    target = tmp_path / "file"
    target.write_text("pinka\n")
    wrong = "0" * 64
    digest = subprocess.run(
        ["sha256sum", str(target)], capture_output=True, text=True, check=True
    ).stdout.split()[0]
    assert digest != wrong
    res = bash(
        f"""
        verify_sha256 {q(target)} {digest} && echo ok
        verify_sha256 {q(target)} {wrong} || echo mismatch
        verify_sha256 {q(target)} 'TODO(verify)' || echo unverified
        """
    )
    assert res.stdout.split() == ["ok", "mismatch", "unverified"]
    assert "checksum mismatch" in res.stderr
    assert "no verified sha256" in res.stderr


def test_uv_assets_match_the_lock() -> None:
    res = bash("uv_asset x86_64; uv_asset aarch64; uv_asset riscv64 || echo none")
    lines = res.stdout.splitlines()
    assert lines[0].startswith("https://github.com/astral-sh/uv/releases/download/")
    assert "x86_64-unknown-linux-gnu.tar.gz" in lines[0]
    assert "aarch64-unknown-linux-gnu.tar.gz" in lines[1]
    assert lines[2] == "none"


def fake_uv_archive(tmp_path: Path, version: str) -> tuple[Path, str]:
    """A tar.gz like uv's release: uv and uvx below a directory."""
    tree = tmp_path / "tree" / "uv-x86_64-unknown-linux-gnu"
    tree.mkdir(parents=True)
    for name in ("uv", "uvx"):
        (tree / name).write_text(f"#!/bin/sh\necho {name} {version}\n")
        (tree / name).chmod(0o755)
    archive = tmp_path / "uv.tar.gz"
    subprocess.run(
        ["tar", "-czf", str(archive), "-C", str(tmp_path / "tree"), tree.name], check=True
    )
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


def test_install_uv_into_a_directory(tmp_path: Path) -> None:
    # make setup's uv bootstrap: the pinned uv into build/tools/, only after the
    # archive's sha256 matched (the network and the pin are stubbed here).
    version = bash("echo $PINKA_UV_VERSION").stdout.strip()
    archive, digest = fake_uv_archive(tmp_path, version)
    tools = tmp_path / "build" / "tools"
    stubs = f"""
uname() {{ echo x86_64; }}
download() {{ cp {q(archive)} "$2"; }}
"""
    good = bash(
        stubs + f"uv_asset() {{ echo https://example.com/uv.tar.gz {digest}; }}\n"
        f"install_uv {q(tools)}"
    )
    assert good.returncode == 0, good.stderr
    assert sorted(p.name for p in tools.iterdir()) == ["uv", "uvx"]
    assert subprocess.run(
        [tools / "uv"], capture_output=True, text=True, check=True
    ).stdout.strip() == (f"uv {version}")
    # A matching install is kept: no download.
    again = bash("download() { exit 9; }\n" + f"install_uv {q(tools)} && echo kept")
    assert again.stdout.strip().endswith("kept")
    # A wrong checksum installs nothing.
    other = tmp_path / "other"
    bad = bash(
        stubs + f"uv_asset() {{ echo https://example.com/uv.tar.gz {'0' * 64}; }}\n"
        f"install_uv {q(other)} || echo refused"
    )
    assert bad.stdout.strip() == "refused"
    assert "checksum mismatch" in bad.stderr
    assert not other.exists()


ARTIFACT_SCRIPT = INFRA / "tools" / "lockcheck" / "pinka_lockcheck" / "artifact.py"


def collection_setup(
    tmp_path: Path, *, verified: bool = False, links: dict[str, str] | None = None
) -> tuple[str, Path, Path]:
    """A repository with two pinned collection artifacts, and a fake ansible-galaxy.

    The artifacts are checked by the real artifact.py (with this interpreter
    instead of the Ansible environment's).
    """
    store = tmp_path / "repository" / "third_party" / "collections"
    store.mkdir(parents=True)
    pins = []
    for name, version in (("ansible.posix", "2.2.2"), ("community.library_x", "1.1.5")):
        artifact = store / f"{name.replace('.', '-')}-{version}.tar.gz"
        files = {"COPYING": b"gpl", "tests/utils/shippable/remote.sh": b"#!/bin/sh\n"}
        artifact.write_bytes(collection_testlib.artifact(name, version, files, links=links))
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        pins.append(f"{name} {version} {digest}")
    calls = tmp_path / "galaxy-calls"
    installed = tmp_path / "installed"
    if verified:
        installed.write_text("yes")
    stubs = f"""
INFRA_DIR={q(tmp_path / "repository")}
collection_pins() {{ printf '%s\\n' {" ".join(q(p) for p in pins)}; }}
check_collection_artifact() {{ {q(sys.executable)} -I {q(ARTIFACT_SCRIPT)} "$@" </dev/null; }}
download() {{ echo "no collection is downloaded" >&2; return 1; }}
ansible_galaxy() {{
  printf '%s\\n' "$*" >>{q(calls)}
  case "$2" in
    verify) test -e {q(installed)} ;;
    install) echo yes >{q(installed)} ;;
  esac
}}
"""
    return stubs, calls, installed


def test_install_collections_installs_the_pinned_artifacts_offline(tmp_path: Path) -> None:
    stubs, calls, _ = collection_setup(tmp_path)
    dest = tmp_path / "collections"
    res = bash(stubs + f"install_collections {q(dest)} && echo ok")
    assert res.stdout.strip().endswith("ok"), res.stderr
    lines = calls.read_text().splitlines()
    assert (
        lines[0]
        == f"collection verify --offline -p {dest} ansible.posix:2.2.2 community.library_x:1.1.5"
    )
    install = lines[1].split()
    assert install[:6] == ["collection", "install", "--offline", "--no-deps", "--force", "-p"]
    store = tmp_path / "repository" / "third_party" / "collections"
    assert install[7:] == [
        str(store / "ansible-posix-2.2.2.tar.gz"),
        str(store / "community-library_x-1.1.5.tar.gz"),
    ]
    assert lines[2] == lines[0]  # verified again after the install


def test_an_artifact_with_an_internal_link_is_installed(tmp_path: Path) -> None:
    stubs, _, installed = collection_setup(
        tmp_path, links={"tests/utils/shippable/aix.sh": "remote.sh"}
    )
    res = bash(stubs + f"install_collections {q(tmp_path / 'c')} && echo ok")
    assert res.stdout.strip().endswith("ok"), res.stderr
    assert installed.exists()


@pytest.mark.parametrize(
    ("linkname", "message"),
    [("/etc/passwd", "absolute path /etc/passwd"), ("../../x", "outside the collection")],
)
def test_an_artifact_with_an_absolute_or_escaping_link_installs_nothing(
    tmp_path: Path, linkname: str, message: str
) -> None:
    stubs, calls, installed = collection_setup(tmp_path, links={"tests/aix.sh": linkname})
    res = bash(stubs + f"install_collections {q(tmp_path / 'c')} || echo refused $?")
    assert res.stdout.strip().endswith("refused 50"), res.stdout + res.stderr
    assert message in res.stderr
    assert "is refused (reason above); nothing is installed" in res.stderr
    assert not installed.exists()
    assert not any(" install " in f" {line} " for line in calls.read_text().splitlines())


def test_bootstrap_checks_artifacts_with_the_shared_script() -> None:
    # The same rule as make lock-collections and make setup, with the Ansible
    # environment's Python, isolated (the script uses the standard library only).
    res = bash("declare -f check_collection_artifact")
    assert res.returncode == 0, res.stderr
    assert (
        '"$ANSIBLE_VENV/bin/python" -I "$INFRA_DIR/tools/lockcheck/pinka_lockcheck/artifact.py"'
        in res.stdout
    )
    assert ARTIFACT_SCRIPT.is_file()


def test_installed_collections_that_verify_are_kept(tmp_path: Path) -> None:
    stubs, calls, _ = collection_setup(tmp_path, verified=True)
    res = bash(stubs + f"install_collections {q(tmp_path / 'c')} && echo kept")
    assert res.stdout.strip().endswith("kept")
    assert len(calls.read_text().splitlines()) == 1  # one verify, no install


def test_no_ansible_command_writes_bytecode_into_the_collections() -> None:
    # collection verify reports a __pycache__ directory as modified content;
    # bytecode from the play would reinstall every collection on each run.
    res = bash("declare -f ansible_galaxy run_playbook")
    assert res.returncode == 0, res.stderr
    galaxy, playbook = res.stdout.split("\nrun_playbook ()", 1)
    assert 'PYTHONDONTWRITEBYTECODE=1 "$ANSIBLE_VENV/bin/ansible-galaxy" "$@"' in galaxy
    assert 'PYTHONDONTWRITEBYTECODE=1 "${cmd[@]}"' in playbook


@pytest.mark.parametrize(
    ("pin", "message"),
    [
        ("ansible.posix 2.2.2 " + "0" * 64, "checksum mismatch"),
        ("ansible.posix 1.0.0 " + "0" * 64, "ansible.posix 1.0.0 is missing"),
        ("ansible.posix 2.2.2 TODO(verify)", "no verified sha256"),
    ],
)
def test_an_unverified_artifact_installs_nothing(tmp_path: Path, pin: str, message: str) -> None:
    stubs, calls, installed = collection_setup(tmp_path)
    stubs += f"collection_pins() {{ printf '%s\\n' {q(pin)}; }}\n"
    res = bash(stubs + f"install_collections {q(tmp_path / 'c')} || echo refused $?")
    assert res.stdout.strip().endswith("refused 50"), res.stdout + res.stderr
    assert message in res.stderr
    assert not installed.exists()
    assert not any(" install " in f" {line} " for line in calls.read_text().splitlines())


DOWNLOAD_URL = "https://galaxy.example.com/download/ansible-posix-2.2.2.tar.gz"


def download_stubs(tmp_path: Path, tool: str, plan: Sequence[str]) -> str:
    """Bash stubs: ``tool`` (curl or wget) follows ``plan``, one entry per call.

    An entry is ``ok`` (writes the content), ``exit:N`` (fails with exit status
    N) or, for curl, ``http:CODE`` (answers with status CODE), for wget
    ``exit:8:CODE`` (an error response with status CODE). ``sleep`` only
    records its delay.
    """
    (tmp_path / "plan").write_text("".join(f"{entry}\n" for entry in plan))
    (tmp_path / "count").write_text("0")
    calls, sleeps = q(tmp_path / "count"), q(tmp_path / "sleeps")
    return f"""
download_tool() {{ echo {tool}; }}
sleep() {{ echo "$1" >>{sleeps}; }}
next_entry() {{
  local n
  n=$(($(cat {calls}) + 1))
  echo "$n" >{calls}
  sed -n "${{n}}p" {q(tmp_path / "plan")}
}}
out_file() {{
  while (($#)); do
    [[ $1 == -o || $1 == -O ]] && {{ echo "$2"; return; }}
    shift
  done
}}
curl() {{
  local entry
  entry=$(next_entry)
  case $entry in
    ok) echo content >"$(out_file "$@")"; printf 200 ;;
    http:*) echo error >"$(out_file "$@")"; printf '%s' "${{entry#http:}}" ;;
    exit:*) return "${{entry#exit:}}" ;;
  esac
}}
wget() {{
  local entry
  entry=$(next_entry)
  case $entry in
    ok) echo content >"$(out_file "$@")" ;;
    exit:8:*) echo "  HTTP/1.1 ${{entry#exit:8:}} Error" >&2; return 8 ;;
    exit:*) return "${{entry#exit:}}" ;;
  esac
}}
"""


def run_download(tmp_path: Path, tool: str, plan: Sequence[str]) -> tuple[int, str, int, str]:
    """``download`` with a scripted tool: (status, output, calls, delays)."""
    stubs = download_stubs(tmp_path, tool, plan)
    res = bash(stubs + f"download {q(DOWNLOAD_URL)} {q(tmp_path / 'file')} || exit $?")
    sleeps = tmp_path / "sleeps"
    delays = sleeps.read_text().split() if sleeps.exists() else []
    calls = int((tmp_path / "count").read_text())
    return res.returncode, res.stdout + res.stderr, calls, " ".join(delays)


@pytest.mark.parametrize(
    ("tool", "plan"),
    [
        ("curl", ["exit:7", "http:503", "ok"]),  # no connection, then a server error
        ("curl", ["exit:28", "http:429", "ok"]),  # a timeout, then too many requests
        ("wget", ["exit:4", "exit:8:502", "ok"]),  # a network failure, then a bad gateway
    ],
)
def test_a_download_is_tried_again_after_a_transport_error(
    tmp_path: Path, tool: str, plan: list[str]
) -> None:
    status, output, calls, delays = run_download(tmp_path, tool, plan)
    assert status == 0, output
    assert calls == 3
    assert delays == "5 15"  # increasing
    for attempt in (1, 2, 3):
        assert f"downloading {DOWNLOAD_URL} (attempt {attempt} of 3)" in output
    assert "(attempt 1 of 3); next attempt in 5 s" in output
    assert "(attempt 2 of 3); next attempt in 15 s" in output
    assert (tmp_path / "file").read_text() == "content\n"


def test_a_download_stops_after_three_attempts(tmp_path: Path) -> None:
    status, output, calls, delays = run_download(tmp_path, "curl", ["exit:56"] * 4)
    assert status == 1
    assert calls == 3
    assert delays == "5 15"
    assert f"cannot download {DOWNLOAD_URL}: curl exit 56 (attempt 3 of 3; none left)" in output


@pytest.mark.parametrize(
    ("tool", "plan", "why"),
    [
        ("curl", ["http:404"], "HTTP 404"),
        ("curl", ["http:403"], "HTTP 403"),
        ("curl", ["exit:60"], "curl exit 60"),  # a refused certificate
        ("wget", ["exit:8:404"], "wget exit 8, HTTP 404"),
        ("wget", ["exit:5"], "wget exit 5"),  # a refused certificate
    ],
)
def test_any_other_download_error_stops_at_once(
    tmp_path: Path, tool: str, plan: list[str], why: str
) -> None:
    status, output, calls, delays = run_download(tmp_path, tool, plan)
    assert status == 1
    assert calls == 1
    assert delays == ""
    assert f"cannot download {DOWNLOAD_URL}: {why} (attempt 1 of 3; not retried)" in output


def test_a_changed_artifact_installs_nothing(tmp_path: Path) -> None:
    stubs, calls, installed = collection_setup(tmp_path)
    store = tmp_path / "repository" / "third_party" / "collections"
    (store / "ansible-posix-2.2.2.tar.gz").write_bytes(b"content\n")
    res = bash(stubs + f"install_collections {q(tmp_path / 'c')} || echo refused $?")
    assert res.stdout.strip().endswith("refused 50"), res.stdout + res.stderr
    actual = hashlib.sha256(b"content\n").hexdigest()
    assert "checksum mismatch for ansible-posix-2.2.2.tar.gz: expected " in res.stderr
    assert f", got {actual}" in res.stderr
    assert not installed.exists()
    assert not any(" install " in f" {line} " for line in calls.read_text().splitlines())


def test_the_download_tool_answers_curl_or_wget() -> None:
    res = bash("download_tool")
    assert res.stdout.strip() in ("curl", "wget")


def test_the_pins_are_generated_from_the_lock() -> None:
    res = bash("collection_pins")
    lock = yaml.safe_load((INFRA / "versions.lock.yml").read_text())
    section = lock["ansible_collections"]
    artifacts = section["artifacts"]
    assert res.stdout.splitlines() == [
        f"{name} {version} {artifacts[name]['sha256']}"
        for name, version in sorted(section["collections"].items())
    ]
    assert "community.library_inventory_filtering_v1" in res.stdout


def test_check_versions_sync(tmp_path: Path) -> None:
    lock = INFRA / "versions.lock.yml"
    versions = INFRA / "ansible" / "group_vars" / "all" / "versions.yml"
    assert bash(f"check_versions_sync {q(lock)} {q(versions)} && echo ok").stdout.strip() == "ok"
    changed = tmp_path / "versions.lock.yml"
    changed.write_text(lock.read_text() + "\n# changed\n")
    res = bash(f"check_versions_sync {q(changed)} {q(versions)} || echo drift")
    assert res.stdout.strip() == "drift"
    assert "make generate" in res.stderr


# --- git provenance ----------------------------------------------------------------------


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "bootstrap").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "bootstrap" / "x.sh").write_text("echo\n")
    (root / "docs" / "y.txt").write_text("y\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    git(root, "add", ".")
    git(root, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "init")
    return root


# Bootstrap runs under sudo: the checkout belongs to root or to the invoking
# user (SUDO_UID). Tests run as either, so they name the current user.
AS_SUDO_USER = {"SUDO_UID": str(os.getuid())}


def git_state_of(infra: Path, env: dict[str, str] | None = None) -> dict[str, str]:
    env = AS_SUDO_USER if env is None else env
    res = bash(
        f"""
        rc=0
        git_state {q(infra)} || rc=$?
        printf 'rc=%s\\ncommit=%s\\ntree=%s\\ndirty=%s\\n' \
          "$rc" "$GIT_COMMIT" "$GIT_INFRA_TREE" "$GIT_INFRA_DIRTY"
        """,
        env=env,
    )
    return dict(line.split("=", 1) for line in res.stdout.splitlines())


def test_git_state_records_commit_tree_and_dirty_flag(repo: Path) -> None:
    state = git_state_of(repo)
    assert state["rc"] == "0"
    assert state["commit"] == git(repo, "rev-parse", "HEAD")
    assert state["tree"] == git(repo, "rev-parse", "HEAD^{tree}")
    assert state["dirty"] == "false"
    # A change anywhere in the repository makes it dirty.
    (repo / "docs" / "y.txt").write_text("changed\n")
    assert git_state_of(repo)["dirty"] == "true"
    git(repo, "checkout", "--", "docs/y.txt")
    assert git_state_of(repo)["dirty"] == "false"
    (repo / "new-file").write_text("untracked\n")
    assert git_state_of(repo)["dirty"] == "true"


def test_git_state_outside_a_checkout(tmp_path: Path) -> None:
    plain = tmp_path / "plain" / "infra"
    plain.mkdir(parents=True)
    assert git_state_of(plain)["rc"] == "1"


def test_git_state_below_the_root_of_a_checkout_is_no_checkout(repo: Path) -> None:
    # Bootstrap runs from the root of its own checkout, never from inside another one.
    assert git_state_of(repo / "bootstrap")["rc"] == "1"


def chown(path: Path, uid: int, gid: int) -> None:
    """Change a file's owner as root: directly, or with sudo -n (CI); skip otherwise."""
    if os.geteuid() == 0:
        os.chown(path, uid, gid)
        return
    sudo = shutil.which("sudo")
    if sudo is None or subprocess.run([sudo, "-n", "true"], check=False).returncode != 0:
        if os.environ.get("CI") == "true":
            pytest.fail("changing a file owner needs root or sudo -n in CI")
        pytest.skip("changing a file owner needs root or sudo -n; allowed to skip only outside CI")
    subprocess.run([sudo, "-n", "chown", f"{uid}:{gid}", str(path)], check=True)


def test_git_state_refuses_a_foreign_checkout(repo: Path) -> None:
    owner = repo.stat()
    chown(repo, 4242, 4242)
    try:
        assert git_state_of(repo, env={"SUDO_UID": "1000"})["rc"] == "2"
        assert git_state_of(repo, env={"SUDO_UID": "4242"})["rc"] == "0"
    finally:
        chown(repo, owner.st_uid, owner.st_gid)  # so the test's directory can be removed


def test_ref_matches_head(repo: Path) -> None:
    git(repo, "tag", "v0.1.0")
    res = bash(
        f"""
        git_state {q(repo)}
        ref_matches_head v0.1.0 && echo tag
        ref_matches_head HEAD && echo head
        ref_matches_head no-such-ref || echo missing
        """,
        env=AS_SUDO_USER,
    )
    assert res.stdout.split() == ["tag", "head", "missing"]


# --- running from a release package ------------------------------


def release_package(tmp_path: Path, repo: Path, tag: str | None = "v1.0.0") -> Path:
    """The repository's tree at HEAD, unpacked like a release package."""
    (repo / ".gitignore").write_text("/ansible/inventory/host_vars/*\n/release/\n")
    (repo / "README.md").write_text("infra\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "pkg")
    root = tmp_path / "unpacked" / "package-1.0.0"
    root.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", "HEAD"],
        capture_output=True,
        check=True,
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(root)], input=archive, check=True)
    (root / "release").mkdir()
    record: dict[str, object] = {
        "format": 1,
        "tag": tag,
        "version": "1.0.0",
        "commit": git(repo, "rev-parse", "HEAD"),
        "infra_tree": git(repo, "rev-parse", "HEAD^{tree}"),
    }
    (root / "release" / "RELEASE.json").write_text(json.dumps(record, indent=2) + "\n")
    return root


def package_state_of(root: Path) -> dict[str, str]:
    res = bash(
        f"""
        rc=0
        package_state {q(root)} || rc=$?
        printf 'rc=%s\\ncommit=%s\\ntree=%s\\ndirty=%s\\nsource=%s\\ntag=%s\\nfiles=%s\\n' \
          "$rc" "$GIT_COMMIT" "$GIT_INFRA_TREE" "$GIT_INFRA_DIRTY" "$GIT_SOURCE" \
          "$RELEASE_TAG" "$PACKAGE_TREE"
        """,
        env=AS_SUDO_USER,
    )
    return dict(line.split("=", 1) for line in res.stdout.splitlines())


def test_a_release_package_records_its_release(tmp_path: Path, repo: Path) -> None:
    from pinka_lockcheck import bundle  # noqa: PLC0415 - the package builder's computation

    root = release_package(tmp_path, repo)
    state = package_state_of(root)
    assert state["rc"] == "0"
    assert state["source"] == "package"
    assert state["tag"] == "v1.0.0"
    assert state["commit"] == git(repo, "rev-parse", "HEAD")
    assert state["tree"] == git(repo, "rev-parse", "HEAD^{tree}")
    assert state["dirty"] == "false"
    # Bootstrap's tree hash is the package builder's and check's.
    assert state["files"] == bundle.tree_hash(root) == state["tree"]


def test_a_changed_package_is_dirty_but_operator_files_are_not(tmp_path: Path, repo: Path) -> None:
    root = release_package(tmp_path, repo)
    host_vars = root / "ansible" / "inventory" / "host_vars"
    host_vars.mkdir(parents=True)
    (host_vars / "lab1.yml").write_text("machine: lab1\n")  # ignored, as in a checkout
    (root / "release" / "x").write_bytes(b"x")  # release/ is left out
    assert package_state_of(root)["dirty"] == "false"
    (root / "new-file").write_text("not ignored\n")
    assert package_state_of(root)["dirty"] == "true"
    (root / "new-file").unlink()
    (root / "README.md").write_text("edited\n")
    state = package_state_of(root)
    assert state["dirty"] == "true"
    assert state["tree"] == git(repo, "rev-parse", "HEAD^{tree}")  # the release is recorded
    assert state["files"] != state["tree"]


def test_a_directory_without_a_release_record_is_no_package(tmp_path: Path, repo: Path) -> None:
    root = release_package(tmp_path, repo)
    record = root / "release" / "RELEASE.json"
    record.write_text('{\n  "format": 1,\n  "commit": "abc"\n}\n')
    assert package_state_of(root)["rc"] == "3"
    record.unlink()
    assert package_state_of(root)["rc"] == "1"


def test_a_ref_must_name_the_package_s_release(tmp_path: Path, repo: Path) -> None:
    root = release_package(tmp_path, repo)
    commit = git(repo, "rev-parse", "HEAD")
    res = bash(
        f"""
        package_state {q(root)}
        ref_matches_package v1.0.0 && echo tag
        ref_matches_package {commit} && echo commit
        ref_matches_package v9.9.9 || echo other
        ref_matches_package '' || echo empty
        """,
        env=AS_SUDO_USER,
    )
    assert res.stdout.split() == ["tag", "commit", "other", "empty"]


def stage_git_in(root: Path, options: str) -> subprocess.CompletedProcess[str]:
    return bash(
        f"""
        INFRA_DIR={q(root)}
        OPT_REF='' OPT_ALLOW_DIRTY=false OPT_CHECK=true
        {options}
        stage_git
        echo "source=$GIT_SOURCE dirty=$GIT_INFRA_DIRTY"
        """,
        env=AS_SUDO_USER,
    )


def test_a_changed_checkout_is_refused_by_name(repo: Path) -> None:
    (repo / "docs" / "y.txt").write_text("changed\n")
    (repo / "new\x1b[31m").write_text("")
    res = stage_git_in(repo, "")
    assert res.returncode == 77  # EXIT_OPERATOR
    assert r'uncommitted changes (docs/y.txt, "new\033[31m"); commit them' in res.stderr
    for number in range(6):
        (repo / f"z{number}").write_text("")
    res = stage_git_in(repo, "OPT_ALLOW_DIRTY=true")
    assert res.returncode == 0, res.stderr
    assert "z0, z1, z2 and 3 more; --allow-dirty); this is recorded" in res.stdout + res.stderr


def test_bootstrap_runs_from_an_unpacked_package(tmp_path: Path, repo: Path) -> None:
    root = release_package(tmp_path, repo)
    res = stage_git_in(root, "")
    assert res.returncode == 0, res.stderr
    assert "release package v1.0.0: repository commit" in res.stdout + res.stderr
    assert res.stdout.strip().endswith("source=package dirty=false")
    res = stage_git_in(root, "OPT_REF=v0.9.0")
    assert res.returncode == 77  # EXIT_OPERATOR
    assert "--ref v0.9.0 is not this package's release (v1.0.0" in res.stderr
    (root / "README.md").write_text("edited\n")
    res = stage_git_in(root, "")
    assert res.returncode == 77  # EXIT_OPERATOR
    assert "the package's files differ from its release" in res.stderr
    res = stage_git_in(root, "OPT_ALLOW_DIRTY=true")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().endswith("source=package dirty=true")


def test_without_a_checkout_or_a_package_bootstrap_stops(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    res = stage_git_in(plain, "")
    assert res.returncode == 77  # EXIT_OPERATOR
    assert "a git checkout of the pokus-infrastructure repository or from an unpacked" in res.stderr


# --- orchestration with stubbed stages ----------------------------------------------------


def main_with_stubs(tmp_path: Path, args: str, overrides: str = "") -> tuple[int, list[str], str]:
    """Run main() of bootstrap.sh with every stage replaced by a recording stub."""
    calls = tmp_path / "calls"
    script = f"""
    source {q(BOOTSTRAP / "bootstrap.sh")}
    for stage in $(compgen -A function stage_); do
      eval "$stage() {{ echo $stage >>{q(calls)}; }}"
    done
    stage_doctor() {{ echo stage_doctor >>{q(calls)}; FINAL_RC=1; }}
    {overrides}
    main {args}
    """
    res = bash(script, load=False)
    lines = calls.read_text().split() if calls.exists() else []
    return res.returncode, lines, res.stderr


def test_main_runs_the_stages_in_order(tmp_path: Path) -> None:
    code, calls, err = main_with_stubs(tmp_path, "--machine lab1 --restore")
    assert code == 1  # doctor's exit code
    assert calls == [
        "stage_root",
        "stage_logging",
        "stage_git",
        "stage_prepreflight",
        "stage_tooling",
        "stage_frontend",
        "stage_preflight",
        "stage_ansible_env",
        "stage_ansible",
        "stage_restore",
        "stage_doctor",
    ]
    assert "doctor warnings" in err


def test_inspect_platform_runs_no_play_and_no_doctor(tmp_path: Path) -> None:
    code, calls, _ = main_with_stubs(tmp_path, "--machine lab1 --inspect-platform")
    assert code == 0
    assert calls[-2:] == ["stage_ansible_env", "stage_inspect_platform"]
    assert "stage_ansible" not in calls
    assert "stage_doctor" not in calls


def test_main_skips_restore_by_default(tmp_path: Path) -> None:
    _, calls, _ = main_with_stubs(tmp_path, "--machine lab1")
    assert "stage_restore" not in calls


def test_deliberate_exit_codes_pass_through(tmp_path: Path) -> None:
    code, calls, err = main_with_stubs(tmp_path, "--machine lab1", "stage_tooling() { return 50; }")
    assert code == 50
    assert calls[-1] == "stage_prepreflight"
    assert "tooling failed" in err


def test_unexpected_failures_are_internal_errors(tmp_path: Path) -> None:
    code, _, err = main_with_stubs(tmp_path, "--machine lab1", "stage_tooling() { false; }")
    assert code == 70
    assert "internal error: 'false' failed with exit status 1" in err


def test_fail_ends_with_its_code_and_message(tmp_path: Path) -> None:
    code, _, err = main_with_stubs(
        tmp_path,
        "--machine lab1",
        'stage_git() { fail "$EXIT_OPERATOR" "commit the changes first"; }',
    )
    assert code == 77
    assert "commit the changes first" in err
    assert "operator action required" in err


def test_help_does_not_run_any_stage(tmp_path: Path) -> None:
    code, calls, _ = main_with_stubs(tmp_path, "--help")
    assert (code, calls) == (0, [])


def test_bootstrap_sh_is_executable() -> None:
    for script in ("bootstrap.sh", "lib/prepreflight.sh"):
        assert os.access(BOOTSTRAP / script, os.X_OK), script
    assert shutil.which("bash")


def test_a_plan_preflight_refuses_is_named_as_such(tmp_path: Path) -> None:
    # Preflight ends with exit code 2 for a plan it cannot use; bootstrap says
    # so, not that a traceback is above.
    fake = tmp_path / "preflight" / "pinka-preflight"
    fake.parent.mkdir()
    fake.write_text(
        "#!/bin/sh\necho 'pinka-preflight: error: plan (plan.json): refused' >&2\nexit 2\n"
    )
    fake.chmod(0o755)
    script = (
        f"INFRA_DIR={q(tmp_path)} OPT_MACHINE=lab1 GIT_COMMIT=0; install() {{ :; }}; "
        "write_plan() { :; }; nvidia_driver_mode() { printf auto; }; lab_preflight_args() { :; }; "
        "enter_stage() { :; }; stage_preflight"
    )
    res = bash(script)
    assert res.returncode == 40, res.stderr
    assert "pinka-preflight: error: plan (plan.json): refused" in res.stderr
    assert (
        "preflight refused its options or the requirements plan (exit status 2); the reason is "
        "above and in the log"
    ) in res.stderr
    assert "traceback" not in res.stderr
    # The uninstall run's preflight call says the same of its options.
    uninstall = bash(
        f"INFRA_DIR={q(tmp_path)} GIT_COMMIT=0; install() {{ :; }}; enter_stage() {{ :; }}; "
        "stage_uninstall_profile"
    )
    assert uninstall.returncode == 40, uninstall.stderr
    assert (
        "preflight refused its options (exit status 2); the reason is above and in the log"
    ) in uninstall.stderr


@pytest.mark.parametrize("code", [0, 10, 20, 30])
def test_the_uninstall_takes_any_preflight_outcome_and_stores_no_profile(
    tmp_path: Path, code: int
) -> None:
    # Supported, degraded, unsupported or an action: the uninstall goes on, with no
    # override, and its preflight run stores no host profile (only its own copy).
    fake = tmp_path / "preflight" / "pinka-preflight"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {q(str(tmp_path / "args"))}\nexit {code}\n')
    fake.chmod(0o755)
    res = bash(
        f"INFRA_DIR={q(tmp_path)} GIT_COMMIT=0; "
        "install() { :; }; enter_stage() { :; }; leave_stage() { :; }; "
        "stage_uninstall_profile && echo went-on"
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "went-on"
    args = (tmp_path / "args").read_text().splitlines()
    assert args[:3] == ["--no-write", "--quiet", "--offline"]
    # Its own copy below /run/pinka-uninstall, never /etc/pinka/host-profile.json.
    assert args[args.index("--output") + 1] == "/run/pinka-uninstall/host-profile.json"
    assert not [a for a in args if a.startswith(("--force", "--accept", "--refresh"))]


def test_preflight_gets_the_configured_researchers(tmp_path: Path) -> None:
    # A host is dedicated when its login accounts are all
    # researchers; bootstrap passes their names from group_vars, or from
    # host_vars when the machine lists its own.
    group_vars = tmp_path / "ansible" / "group_vars" / "all"
    host_vars = tmp_path / "ansible" / "inventory" / "host_vars"
    group_vars.mkdir(parents=True)
    host_vars.mkdir(parents=True)
    (group_vars / "main.yml").write_text(
        "other: 1\n"
        "researchers:\n"
        "  - {name: researcher1, admin: true, shell: /bin/bash}\n"
        "  - {display_name: Two, name: 'researcher2'}  # a comment\n"
        "  - name: researcher3\n"
        "    display_name: name-not-this\n"
        "  # - {name: commented}\n"
        "researchers_removed: [old1]\n"
        "after:\n"
        "  - {name: not-a-researcher}\n"
    )
    script = f"INFRA_DIR={q(tmp_path)} OPT_MACHINE=lab1; lab_preflight_args"
    res = bash(script)
    assert (res.returncode, res.stdout) == (
        0,
        "--researcher=researcher1\n--researcher=researcher2\n--researcher=researcher3\n",
    ), res.stderr
    (host_vars / "lab1.yml").write_text('researchers:\n  - {name: "own1"}\n')
    assert bash(script).stdout == "--researcher=own1\n"
    (host_vars / "lab1.yml").write_text("researchers: []\n")
    assert bash(script).stdout == ""


def test_lab_preflight_args_come_from_the_machine(tmp_path: Path) -> None:
    # Preflight checks the ports and the VM collector
    # address the machine configures, not only the defaults.
    host_vars = tmp_path / "ansible" / "inventory" / "host_vars"
    host_vars.mkdir(parents=True)
    script = f"INFRA_DIR={q(tmp_path)} OPT_MACHINE=lab1; lab_preflight_args"
    cases = {
        "x: 1\n": "",
        "ports: {}\n": "",
        "ports: {grafana: 18750, loki : 18752}  # moved\n": (
            "--port=grafana=18750\n--port=loki=18752\n"
        ),
        "ports:\n  grafana: 18750  # moved\n\n  # a comment\n  loki: 18752\nother: 1\n  x: 2\n": (
            "--port=grafana=18750\n--port=loki=18752\n"
        ),
        "vm_collector_address: 198.19.0.1\nports: {}\n": "--vm-collector-address=198.19.0.1\n",
        # The pool device is checked against LXD's storage, a loop file is not.
        "incus_pool_source: device\nincus_pool_device: /dev/disk/by-id/nvme-example\n": (
            "--pool-device=/dev/disk/by-id/nvme-example\n"
        ),
        "incus_pool_source: loop\nincus_pool_device: /dev/disk/by-id/nvme-example\n": "",
        'incus_pool_source: device\nincus_pool_device: ""\n': "",
    }
    for text, expected in cases.items():
        (host_vars / "lab1.yml").write_text(text)
        res = bash(script)
        assert (res.returncode, res.stdout) == (0, expected), (text, res.stderr)
    for text in ("ports: {grafana: '18750'}\n", "ports:\n  grafana: high\n", "ports: [18750]\n"):
        (host_vars / "lab1.yml").write_text(text)
        res = bash(script)
        assert res.returncode == 77, text
        assert "must map port names to numbers" in res.stderr
    (host_vars / "lab1.yml").unlink()
    assert bash(script).stdout == ""


# --- uninstall ----------------------------------------------


def test_help_lists_the_uninstall_options() -> None:
    res = run_unprivileged(["bash", str(BOOTSTRAP / "bootstrap.sh"), "--help"])
    for option in (
        "--uninstall",
        "--dry-run",
        "--purge-data",
        "--confirm-machine",
        "--skip-backup",
        "--remove-component",
        "--json",
    ):
        assert option in res.stdout
    assert "80 uninstall refused or not confirmed" in res.stdout


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--machine", "lab1", "--dry-run"], "--dry-run applies only with --uninstall"),
        (["--machine", "lab1", "--json"], "--json applies only with --uninstall"),
        (["--machine", "lab1", "--confirm-machine", "lab1"], "apply only with --uninstall"),
        (["--uninstall", "--restore"], "--uninstall excludes --restore"),
        (["--uninstall", "--check"], "--uninstall excludes --check"),
        (["--uninstall", "--tags", "base"], "--uninstall excludes --tags"),
        (["--uninstall", "--answers", "/etc/hostname"], "--uninstall excludes --answers"),
        (["--uninstall", "--tui"], "--uninstall excludes --tui"),
        # No override for an uninstall: it takes any preflight outcome and records none.
        (["--uninstall", "--force-unsupported"], "--uninstall excludes --force-unsupported"),
        (["--uninstall", "--accept-degraded"], "--uninstall excludes --accept-degraded"),
        (["--uninstall", "--accept-experimental"], "--uninstall excludes --accept-experimental"),
        (
            ["--uninstall", "--accept-mok-enrollment"],
            "--uninstall excludes --accept-mok-enrollment",
        ),
        (["--uninstall", "--refresh-profile"], "--uninstall excludes --refresh-profile"),
        (
            ["--uninstall", "--remove-component", "podman"],
            "takes docker, incus, tailscale or nvidia",
        ),
        (["--uninstall", "--confirm-machine", "Bad_Name"], "invalid machine name"),
        (["--uninstall", "--confirm-machine"], "needs a value"),
    ],
)
def test_uninstall_usage_errors_exit_64(args: list[str], message: str) -> None:
    res = run_unprivileged(["bash", str(BOOTSTRAP / "bootstrap.sh"), *args])
    assert res.returncode == 64, res.stderr
    assert message in res.stderr


def test_uninstall_needs_no_machine_and_never_the_tui() -> None:
    res = bash(
        """
        parse_args --uninstall --remove-component docker --remove-component=nvidia --dry-run --json
        use_tui && echo tui || echo no-tui
        echo "$OPT_UNINSTALL|$OPT_REMOVE_COMPONENTS|$OPT_DRY_RUN|$OPT_JSON|$OPT_MACHINE"
        """
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.split() == ["no-tui", "true|docker,nvidia|true|true|"]


def test_uninstall_runs_its_own_stages_and_writes_no_state(tmp_path: Path) -> None:
    code, calls, _ = main_with_stubs(tmp_path, "--uninstall")
    assert code == 0
    assert calls == [
        "stage_root",
        "stage_logging",
        "stage_git",
        "stage_prepreflight",
        "stage_tooling",
        "stage_uninstall_profile",
        "stage_ansible_env",
        "stage_uninstall",
    ]


def write_state(path: Path, machine: str) -> Path:
    path.write_text(json.dumps({"machine": machine, "stage": "doctor"}))
    return path


@pytest.mark.parametrize(
    ("recorded", "given", "machine", "code"),
    [
        ("lab1", "", "lab1", 0),
        ("lab1", "lab1", "lab1", 0),
        ("lab1", "lab2", "", 80),
        ("", "lab2", "lab2", 0),
    ],
)
def test_the_uninstalled_machine_is_the_recorded_one(
    tmp_path: Path, recorded: str, given: str, machine: str, code: int
) -> None:
    state = tmp_path / "state.json"
    if recorded:
        write_state(state, recorded)
    res = bash(
        f"""
        OPT_MACHINE={q(given)}
        rc=0
        uninstall_machine {q(state)} || rc=$?
        echo "$rc|$UNINSTALL_MACHINE"
        """
    )
    assert res.stdout.strip() == f"{code}|{machine}", res.stderr


@pytest.mark.parametrize(
    ("setup", "stdin", "confirmed"),
    [
        ("OPT_CONFIRM_MACHINE=lab1", "", True),
        ("OPT_CONFIRM_MACHINE=lab2", "", False),
        ("", "", False),
        ("INTERACTIVE=true", "lab1\n", True),
        ("INTERACTIVE=true", "lab2\n", False),
        ("INTERACTIVE=true; OPT_PURGE_DATA=true", "lab1\nlab1\n", True),
        ("INTERACTIVE=true; OPT_PURGE_DATA=true", "lab1\nlab\n", False),
    ],
)
def test_uninstall_is_confirmed_with_the_typed_machine_name(
    setup: str, stdin: str, confirmed: bool
) -> None:
    res = bash(
        f"""
        UNINSTALL_MACHINE=lab1
        {setup}
        if uninstall_confirmed; then echo yes; else echo no; fi
        """,
        stdin=stdin,
    )
    assert res.stdout.strip().splitlines()[-1] == ("yes" if confirmed else "no"), res.stderr


def plan_file(tmp_path: Path, backup: bool) -> Path:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"backup": backup, "refusal": "", "to_remove": 3}))
    return path


@pytest.mark.parametrize(
    ("setup", "stdin", "backup", "rc", "called"),
    [
        ("", "", True, 0, True),
        ("OPT_SKIP_BACKUP=true", "", True, 0, False),
        ("", "", False, 0, False),
        ("INTERACTIVE=true", "n\n", True, 0, False),
        ("INTERACTIVE=true", "\n", True, 0, True),
        ("export BACKUP_RC=1", "", True, 80, True),
    ],
)
def test_a_backup_is_offered_before_anything_is_removed(
    tmp_path: Path, *, setup: str, stdin: str, backup: bool, rc: int, called: bool
) -> None:
    calls = tmp_path / "calls"
    lab = tmp_path / "pinka"
    lab.write_text(f'#!/bin/sh\necho "$@" >>{q(calls)}\nexit ${{BACKUP_RC:-0}}\n')
    lab.chmod(0o755)
    res = bash(
        f"""
        {setup}
        rc=0
        offer_backup {q(plan_file(tmp_path, backup))} {q(lab)} || rc=$?
        echo "rc=$rc"
        """,
        stdin=stdin,
    )
    assert f"rc={rc}" in res.stdout, res.stderr
    assert (calls.exists() and calls.read_text().strip() == "backup now") is called


def test_the_play_gets_the_uninstall_options(tmp_path: Path) -> None:
    (tmp_path / "host-profile.json").write_text('{"family": "debian"}')
    res = bash(
        f"""
        UNINSTALL_MACHINE=lab1 OPT_PURGE_DATA=true OPT_REMOVE_COMPONENTS=docker,nvidia
        OPT_EXISTED=true STARTED_AT=2026-10-22T10:00:00Z LOG_FILE=/var/log/x.log
        UNINSTALL_REPORT=/var/log/pinka-uninstall/x.json GIT_COMMIT=abc
        uninstall_vars_json apply {q(tmp_path)}
        """
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    options = data["pinka_uninstall"]
    assert data["host_profile"] == {"family": "debian"}
    assert options["mode"] == "apply"
    assert options["machine"] == "lab1"
    assert options["purge_data"] is True
    assert options["remove_components"] == ["docker", "nvidia"]
    assert options["opt_existed"] is True
    assert options["report_file"] == "/var/log/pinka-uninstall/x.json"
    assert options["plan_file"] == f"{tmp_path}/plan.json"
    assert options["repo_commit"] == "abc"
    # Only what the play reads (ansible/roles/uninstall/meta/argument_specs.yml).
    spec = yaml.safe_load((INFRA / "ansible/roles/uninstall/meta/argument_specs.yml").read_text())
    described = spec["argument_specs"]["main"]["options"]["pinka_uninstall"]["description"]
    assert all(key in described for key in options)


@pytest.mark.parametrize(
    ("removed", "result", "reason"),
    [(True, "removed", "removed last, after the play"), (False, "failed", "could not be removed")],
)
def test_the_tooling_goes_last_and_closes_the_report(
    tmp_path: Path, removed: bool, result: str, reason: str
) -> None:
    report = tmp_path / "report.json"
    items = [
        {
            "phase": "paths",
            "kind": "path",
            "name": "/etc/pinka",
            "action": "remove",
            "result": "removed",
            "reason": "pinka's path",
        },
        {
            "phase": "paths",
            "kind": "tooling",
            "name": "/opt/pinka",
            "action": "remove",
            "result": "pending",
            "reason": "bootstrap removes it after the play",
        },
    ]
    report.write_text(json.dumps({"items": items}, indent=2))
    opt = tmp_path / "opt"
    (opt / "bin").mkdir(parents=True)
    stub = "" if removed else "rm() { return 1; }"
    res = bash(
        f"""
        OPT_EXISTED=true UNINSTALL_REPORT={q(report)}
        {stub}
        remove_tooling {q(opt)}
        """
    )
    assert res.returncode == 0, res.stderr
    tooling = json.loads(report.read_text())["items"][1]
    assert tooling["result"] == result
    assert reason in tooling["reason"]
    assert opt.exists() is not removed


def test_the_tooling_stays_when_uninstall_kept_it(tmp_path: Path) -> None:
    # It existed before this run, and uninstall's deletion rule kept it at apply
    # time: bootstrap leaves it.
    report = tmp_path / "report.json"
    kept = {
        "phase": "paths",
        "kind": "tooling",
        "name": "/opt/pinka",
        "action": "remove",
        "result": "kept",
        "reason": "stays: a mount point lies at it or below it (/opt/pinka)",
    }
    report.write_text(json.dumps({"items": [kept]}, indent=2))
    opt = tmp_path / "opt"
    (opt / "bin").mkdir(parents=True)
    res = bash(
        f"""
        OPT_EXISTED=true UNINSTALL_REPORT={q(report)}
        remove_tooling {q(opt)}
        """
    )
    assert res.returncode == 0, res.stderr
    assert opt.exists()
    assert f"{opt} stays: the uninstall report says why" in res.stderr + res.stdout
    assert json.loads(report.read_text())["items"][0] == kept
    # Without a report, it stays too.
    res = bash(
        f"""
        OPT_EXISTED=true UNINSTALL_REPORT={q(tmp_path / "missing.json")}
        remove_tooling {q(opt)}
        """
    )
    assert res.returncode == 0, res.stderr
    assert opt.exists()
    assert "there is no uninstall report that lets it go" in res.stderr + res.stdout


def test_tooling_this_run_created_is_bootstraps_own_and_goes_on_one_file_system(
    tmp_path: Path,
) -> None:
    # Created by this run (it did not exist before): bootstrap's own working
    # directory, removed without the rule, never across a mount point.
    opt = tmp_path / "opt"
    (opt / "bin").mkdir(parents=True)
    calls = tmp_path / "calls"
    res = bash(
        f"""
        OPT_EXISTED=false UNINSTALL_REPORT={q(tmp_path / "missing.json")}
        rm() {{ printf '%s\\n' "$*" >>{q(calls)}; command rm "$@"; }}
        remove_tooling {q(opt)}
        """
    )
    assert res.returncode == 0, res.stderr
    assert not opt.exists()
    assert calls.read_text().splitlines() == [f"-rf --one-file-system -- {opt}"]


def test_tooling_with_a_mount_at_or_below_it_stays(tmp_path: Path) -> None:
    # rm --one-file-system does not skip a bind mount from the same file
    # system: the mount table is read first, and /opt/pinka stays.
    report = tmp_path / "report.json"
    pending = {
        "phase": "paths",
        "kind": "tooling",
        "name": "/opt/pinka",
        "action": "remove",
        "result": "pending",
        "reason": "bootstrap removes it after the play",
    }
    opt = tmp_path / "opt pinka"
    (opt / "bin").mkdir(parents=True)
    mounts = tmp_path / "mountinfo"
    escaped = str(opt).replace(" ", "\\040")
    for existed in ("true", "false"):
        report.write_text(json.dumps({"items": [pending]}, indent=2))
        mounts.write_text(
            "22 1 0:22 / / rw - ext4 /dev/vda1 rw\n"
            f"23 22 0:22 /x {escaped}/bin rw - ext4 /dev/vda1 rw\n"
        )
        res = bash(
            f"""
            OPT_EXISTED={existed} UNINSTALL_REPORT={q(report)} MOUNTINFO_FILE={q(mounts)}
            remove_tooling {q(opt)}
            """
        )
        assert res.returncode == 0, res.stderr
        assert opt.exists(), existed
        item = json.loads(report.read_text())["items"][0]
        assert item["result"] == "kept"
        assert item["reason"] == (
            f"stays: a mount point lies at it or below it ({opt}/bin): "
            "uninstall never deletes across one"
        )
    # A mount table that cannot be read keeps it too; one above it does not.
    report.write_text(json.dumps({"items": [pending]}, indent=2))
    res = bash(
        f"""
        OPT_EXISTED=false UNINSTALL_REPORT={q(report)} MOUNTINFO_FILE={q(tmp_path / "none")}
        remove_tooling {q(opt)}
        """
    )
    assert opt.exists()
    assert "cannot be read" in json.loads(report.read_text())["items"][0]["reason"]
    mounts.write_text(f"22 1 0:22 / {tmp_path} rw - ext4 /dev/vda1 rw\n")
    res = bash(
        f"""
        OPT_EXISTED=false UNINSTALL_REPORT={q(report)} MOUNTINFO_FILE={q(mounts)}
        remove_tooling {q(opt)}
        """
    )
    assert res.returncode == 0, res.stderr
    assert not opt.exists()


def test_tooling_below_a_linked_parent_with_a_mount_stays(tmp_path: Path) -> None:
    # /opt can be a link (/opt -> var/opt): the mount table lists the real path.
    real = tmp_path / "var" / "opt"
    (real / "pinka" / "cache").mkdir(parents=True)
    (tmp_path / "opt").symlink_to(real)
    opt = tmp_path / "opt" / "pinka"
    mounts = tmp_path / "mountinfo"
    mounts.write_text(f"23 22 0:22 /x {real}/pinka/cache rw - ext4 /dev/vda1 rw\n")
    res = bash(
        f"""
        OPT_EXISTED=false UNINSTALL_REPORT={q(tmp_path / "none.json")} MOUNTINFO_FILE={q(mounts)}
        remove_tooling {q(opt)}
        """
    )
    assert res.returncode == 0, res.stderr
    assert (real / "pinka" / "cache").is_dir()
    assert f"a mount point lies at it or below it ({real}/pinka/cache)" in res.stdout + res.stderr


def test_a_dry_run_keeps_its_own_tooling_with_a_mount_below_it(tmp_path: Path) -> None:
    mounts = tmp_path / "mountinfo"
    mounts.write_text("23 22 0:22 /x /opt/pinka/cache rw - ext4 /dev/vda1 rw\n")
    calls_file = q(tmp_path / "calls")
    record = (
        f"""rm() {{ [[ $* == */opt/pinka ]] && echo "rm $*" >>{calls_file} || command rm "$@"; }}"""
    )
    setup = f"OPT_DRY_RUN=true OPT_EXISTED=false MOUNTINFO_FILE={q(mounts)}\n{record}"
    code, out, calls = uninstall_flow(tmp_path, setup, PLAN)
    assert code == 0, out
    assert calls == ["play plan"]
    assert "/opt/pinka stays: a mount point lies at it or below it (/opt/pinka/cache)" in out


def uninstall_flow(
    tmp_path: Path,
    setup: str,
    plan: dict[str, Any],
    failed: int = 0,
    notes: dict[str, Any] | None = None,
    *,
    now: dict[str, Any] | None = None,
) -> tuple[int, str, list[str]]:
    """Run uninstall_flow with the play stubbed: plan mode writes PLAN, apply mode a report.

    The plan computed again right before the removal is NOW, or PLAN again.
    """
    work, reports, calls = tmp_path / "work", tmp_path / "reports", tmp_path / "calls"
    work.mkdir()
    reports.mkdir()
    (work / "host-profile.json").write_text("{}")
    state = write_state(tmp_path / "state.json", "lab1")
    items = [{"result": "failed"}] * failed + [{"result": "removed"}, {"result": "pending"}]
    report = json.dumps({**(notes or {}), "items": items}, indent=2)
    res = bash(
        f"""
        OPT_EXISTED=true
        {setup}
        run_uninstall_play() {{
          [[ -f $2/host-profile.json ]] || return 70
          if [[ $2 == */now ]]; then
            echo "play plan again" >>{q(calls)}
            [[ -z ${{AGAIN_FAILS:-}} ]] || return 50
            printf '%s' {q(json.dumps(now or plan))} >"$2/plan.json"
            return 0
          fi
          echo "play $1" >>{q(calls)}
          if [[ $1 == plan ]]; then
            printf '%s' {q(json.dumps(plan))} >"$2/plan.json"
            echo "the plan" >"$2/plan.txt"
          else
            printf '%s\\n' {q(report)} >"$UNINSTALL_REPORT"
          fi
        }}
        remove_tooling() {{ echo "tooling $1" >>{q(calls)}; }}
        uninstall_flow {q(work)} {q(reports)} {q(state)}
        echo "final=$FINAL_RC"
        """
    )
    return (
        res.returncode,
        res.stdout + res.stderr,
        calls.read_text().splitlines() if calls.exists() else [],
    )


PLAN = {"refusal": "", "to_remove": 4, "backup": False}


def test_a_dry_run_shows_the_plan_and_removes_nothing(tmp_path: Path) -> None:
    code, out, calls = uninstall_flow(tmp_path, "OPT_DRY_RUN=true", PLAN)
    assert code == 0
    assert "the plan" in out
    assert "final=0" in out
    assert calls == ["play plan"]


def test_a_dry_run_removes_only_the_tooling_this_run_created(tmp_path: Path) -> None:
    # Created by this run: bootstrap's own, removed on one file system. There
    # before the run: no deletion rule ran in a dry run, so it stays.
    calls_file = q(tmp_path / "calls")
    record = (
        f"""rm() {{ [[ $* == */opt/pinka ]] && echo "rm $*" >>{calls_file} || command rm "$@"; }}"""
    )
    code, out, calls = uninstall_flow(
        tmp_path, f"OPT_DRY_RUN=true OPT_EXISTED=false\n{record}", PLAN
    )
    assert code == 0, out
    assert calls == ["play plan", "rm -rf --one-file-system -- /opt/pinka"]
    shutil.rmtree(tmp_path / "work")
    shutil.rmtree(tmp_path / "reports")
    (tmp_path / "calls").unlink()
    code, out, calls = uninstall_flow(tmp_path, f"OPT_DRY_RUN=true\n{record}", PLAN)
    assert code == 0, out
    assert calls == ["play plan"]


def test_a_refused_plan_ends_with_80_even_as_a_dry_run(tmp_path: Path) -> None:
    code, out, calls = uninstall_flow(tmp_path, "OPT_DRY_RUN=true", {**PLAN, "refusal": "no"})
    assert code == 80
    assert "uninstall refused: no" in out
    assert calls == ["play plan"]


def test_nothing_to_remove_needs_no_confirmation(tmp_path: Path) -> None:
    code, out, calls = uninstall_flow(tmp_path, "", {**PLAN, "to_remove": 0})
    assert code == 0
    assert "nothing of pinka's is left to remove or lock on this host" in out
    assert calls == ["play plan"]


def test_without_the_typed_name_nothing_is_removed(tmp_path: Path) -> None:
    code, out, calls = uninstall_flow(tmp_path, "", PLAN)
    assert code == 80
    assert "--confirm-machine NAME" in out
    assert calls == ["play plan"]


@pytest.mark.parametrize(("failed", "final"), [(0, 0), (2, 81)])
def test_a_confirmed_uninstall_removes_and_reports(tmp_path: Path, failed: int, final: int) -> None:
    code, out, calls = uninstall_flow(tmp_path, "OPT_CONFIRM_MACHINE=lab1", PLAN, failed)
    assert code == 0, out
    assert f"final={final}" in out
    assert calls == ["play plan", "play plan again", "play apply", "tooling /opt/pinka"]
    if failed:
        assert "2 item(s) could not be removed" in out


def test_what_came_since_the_plan_and_must_stay_stops_the_uninstall(tmp_path: Path) -> None:
    web: dict[str, Any] = {"docker": "it holds the container web"}
    srv = [{"name": "/srv", "action": "remove"}, {"name": "x.service", "action": "remove"}]
    shown: dict[str, Any] = {**PLAN, "keep_for_data": {"incus": "it holds the project webshop"}}
    for number, (plan, now, why) in enumerate(
        (
            (PLAN, {**PLAN, "keep_for_data": web}, "docker: it holds the container web"),
            (shown, {**shown, "keep_for_data": {**web, **shown["keep_for_data"]}}, "docker: it"),
            (PLAN, {**PLAN, "refusal": "the lab root changed"}, "the lab root changed"),
            (
                {**shown, "kept_data": [["Incus's data", "/var/lib/incus"]], "items": srv},
                {**shown, "kept_data": [["Incus's data", "/var/lib/incus"], ["a pool", "/srv/x"]]},
                "/srv/x is a pool",
            ),
        )
    ):
        where = tmp_path / str(number)
        where.mkdir()
        code, out, calls = uninstall_flow(where, "OPT_CONFIRM_MACHINE=lab1", plan, now=now)
        assert code == 80, out
        assert f"the host changed since the plan was shown, and nothing was removed: {why}" in out
        assert calls == ["play plan", "play plan again"]
        # What --json prints then.
        assert json.loads((where / "work" / "plan.json").read_text()) == now


def test_a_second_plan_that_fails_stops_the_uninstall(tmp_path: Path) -> None:
    code, _, calls = uninstall_flow(tmp_path, "OPT_CONFIRM_MACHINE=lab1\nAGAIN_FAILS=true", PLAN)
    assert code == 50
    assert calls == ["play plan", "play plan again"]


def test_what_the_confirmed_plan_kept_or_what_left_since_stops_nothing(tmp_path: Path) -> None:
    shown: dict[str, Any] = {**PLAN, "keep_for_data": {"incus": "it holds the project webshop"}}
    elsewhere = {**shown, "kept_data": [["a pool", "/data/x"]]}  # no path of the plan's
    for number, now in enumerate(
        ({**shown, "keep_for_data": {"incus": "other words"}}, PLAN, elsewhere)
    ):
        where = tmp_path / str(number)
        where.mkdir()
        code, out, calls = uninstall_flow(where, "OPT_CONFIRM_MACHINE=lab1", shown, now=now)
        assert code == 0, out
        assert calls[-2:] == ["play apply", "tooling /opt/pinka"]


def test_the_summary_says_where_the_backup_key_is_why_to_reboot_and_what_is_left(
    tmp_path: Path,
) -> None:
    notes = {
        "backup_access": "/var/lib/pinka-kept/backup/secrets",
        "kept_dir": "/var/lib/pinka-kept",
        "reboot_reasons": ["the initramfs was rebuilt without pinka's nouveau blacklist"],
        "follow_ups": [
            "/var/lib/pinka-kept holds the vault password: they grant access to the backups.",
            "Delete the node lab1 in the Tailscale admin console (Machines).",
        ],
    }
    code, out, _ = uninstall_flow(tmp_path, "OPT_CONFIRM_MACHINE=lab1", PLAN, notes=notes)
    assert code == 0, out
    assert (
        "kept backups: their key and settings are in /var/lib/pinka-kept/backup/secrets "
        "(root only; /var/lib/pinka-kept/README.txt says how)"
    ) in out
    assert "reboot needed: the initramfs was rebuilt" in out
    assert "afterwards: /var/lib/pinka-kept holds the vault password" in out
    assert out.index("afterwards: /var/lib/pinka-kept") < out.index("afterwards: Delete the node")
    # Without them, no such line.
    (tmp_path / "plain").mkdir()
    code, out, _ = uninstall_flow(tmp_path / "plain", "OPT_CONFIRM_MACHINE=lab1", PLAN)
    assert "reboot needed" not in out and "kept backups" not in out


def test_without_a_state_file_the_machine_must_be_named(tmp_path: Path) -> None:
    code, out, _ = uninstall_flow(
        tmp_path, "OPT_CONFIRM_MACHINE=lab1; uninstall_machine() { UNINSTALL_MACHINE=''; }", PLAN
    )
    assert code == 80
    assert "pass --machine NAME" in out


def test_an_uninstall_from_the_tui_leaves_the_tooling_to_the_bootstrap_that_started_it(
    tmp_path: Path,
) -> None:
    report = tmp_path / "report.json"
    items = [
        {
            "kind": "tooling",
            "name": "/opt/pinka",
            "result": "pending",
            "reason": "bootstrap removes it after the play",
        }
    ]
    report.write_text(json.dumps({"items": items}, indent=2))
    opt, handoff = tmp_path / "opt", tmp_path / "handoff"
    opt.mkdir()
    handoff.write_text(f"{report}\n")
    res = bash(f"finish_tooling_handoff {q(handoff)} {q(opt)} && echo done")
    assert res.stdout.strip() == "done", res.stderr
    assert not opt.exists()
    assert not handoff.exists()
    assert json.loads(report.read_text())["items"][0]["result"] == "removed"
    # Without a handoff (an installation, not an uninstall) nothing goes.
    opt.mkdir()
    res = bash(f"finish_tooling_handoff {q(handoff)} {q(opt)} && echo kept")
    assert res.stdout.strip() == "kept"
    assert opt.exists()


def test_events_that_cannot_be_written_never_stop_bootstrap(tmp_path: Path) -> None:
    gone = tmp_path / "removed" / "events.jsonl"
    res = bash(
        "emit_event bootstrap.stage uninstall started; echo still-here",
        env={"PINKA_EVENTS_FILE": str(gone)},
    )
    assert res.returncode == 0
    assert res.stdout.strip() == "still-here"
