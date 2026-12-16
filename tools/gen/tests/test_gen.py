"""Tests for the pokus-infrastructure generators."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from pinka_lab.cli import build_parser
from pinka_test_distros.harness import STAGES as TEST_STAGES

from pinka_gen import bootstrap, cli, contract, lab, pages, sources

ROOT = Path(__file__).resolve().parents[3]


def test_resolve_lock_refs() -> None:
    lock = {"a": {"b": ["1", "2"]}}
    doc = {"x": "@versions.lock:a.b", "y": ["@versions.lock:a.b", "plain"], "z": {"k": 1}}
    assert sources.resolve_lock_refs(doc, lock) == {
        "x": ["1", "2"],
        "y": [["1", "2"], "plain"],
        "z": {"k": 1},
    }
    with pytest.raises(KeyError):
        sources.resolve_lock_refs("@versions.lock:missing", lock)


def test_infras_incus_profiles_are_reserved_by_their_name_lines(tmp_path: Path) -> None:
    assert contract.profile_names(ROOT / "incus" / "profiles") == {
        "target-container",
        "target-vm",
        "probe-client",
        "build",
        "build-offline",
    }
    assert contract.profile_names(ROOT / "incus" / "profiles") <= contract._collected(ROOT)["incus"]
    (tmp_path / "a.yaml.j2").write_text("# name: not this\nname: a-profile\nproject: bench\n")
    (tmp_path / "b.yaml.j2").write_text('name: default\nproject: "user-{{ uid }}"\n')
    (tmp_path / "c.yaml").write_text("name: not-a-template\n")
    assert contract.profile_names(tmp_path) == {"a-profile"}  # Incus's own default is not infra's
    (tmp_path / "d.yaml.j2").write_text("description: no name\n")
    with pytest.raises(ValueError, match=re.escape("d.yaml.j2: 0 name lines, not one")):
        contract.profile_names(tmp_path)
    (tmp_path / "d.yaml.j2").write_text("name: one\nname: two\n")
    with pytest.raises(ValueError, match=re.escape("d.yaml.j2: 2 name lines, not one")):
        contract.profile_names(tmp_path)


def test_committed_files_are_current() -> None:
    assert cli.check(ROOT) == 0


def test_no_generated_file_names_this_checkouts_path() -> None:
    # The drift check runs in other checkouts (CI): a default inside the
    # checkout is shown relative to it, for subcommands too.
    here = str(ROOT.resolve())
    for rel, produce in cli.targets(ROOT).items():
        assert here not in produce(), rel


def test_check_and_generate_detect_drift(tmp_path: Path) -> None:
    for rel in (
        "preflight",
        "docs",
        "bootstrap",
        "ansible",
        "versions.lock.yml",
        "README.md",
        "tests/distros",
        "tests/real-machine",
        "tests/reference-platform/platform-manifest.yaml",
        "installer/requirements.in",
        "installer/requirements.lock",
        "installer/schema",
        "installer/tests/__snapshots__",
        "contract",
        "compose",
        "vllm/profiles",
        "models.catalog.yml",
    ):
        src = ROOT / rel
        if src.is_dir():
            shutil.copytree(src, tmp_path / rel)
        else:
            (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, tmp_path / rel)
    stale = tmp_path / "docs/support-matrix.md"
    stale.write_text("edited by hand\n", encoding="utf-8")
    assert cli.check(tmp_path) == 1
    assert cli.generate(tmp_path) == 0
    assert cli.check(tmp_path) == 0


def test_coverage_is_complete_and_detects_gaps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.coverage(ROOT) == 0
    for rel in (
        "preflight",
        "docs",
        "bootstrap",
        "ansible",
        "tests/distros",
        "tests/real-machine",
        "installer/schema",
        "contract",
        "compose",
    ):
        shutil.copytree(ROOT / rel, tmp_path / rel)
    ref = tmp_path / "docs/reference/cli/pinka-preflight.md"
    ref.write_text(
        ref.read_text(encoding="utf-8").replace("`--offline`", "offline"), encoding="utf-8"
    )
    fix = tmp_path / "docs/how-to/fix-doctor-checks.md"
    fix.write_text(
        fix.read_text(encoding="utf-8").replace("{#check-time-sync}", ""), encoding="utf-8"
    )
    manifest_page = tmp_path / "docs/reference/platform-manifest.md"
    manifest_page.write_text(
        manifest_page.read_text(encoding="utf-8").replace("`cli.run`", "cli run"), encoding="utf-8"
    )
    codes = tmp_path / "docs/reference/exit-codes.md"
    codes.write_text(
        codes.read_text(encoding="utf-8").replace("| 2 | `usage_error` |", "| 2 | usage |"),
        encoding="utf-8",
    )
    assert cli.coverage(tmp_path) == 1
    out = capsys.readouterr().out
    assert "manifest field `cli.run`" in out
    assert "pinka-preflight option --offline" in out
    assert "troubleshooting section for doctor check time.sync" in out
    # Every exit code of pinka-preflight, the outcomes' and the usage error's.
    assert "pinka-preflight exit code 2 (usage_error)" in out


def test_lab_pages_cover_every_command() -> None:
    page = lab.cli_page()
    for name, _, _ in lab.commands(build_parser()):
        assert f"### pinka {name}\n" in page
    assert "`pinka images build`" in page
    assert lab.anchor("lab.health_gate") == "check-lab-health_gate"
    assert "| 2 | `pinka doctor` |" in "".join(f"| {' | '.join(r)} |" for r in lab.exit_code_rows())


def test_table_escapes_pipes() -> None:
    assert pages.table(["a"], [["x|y"]]).splitlines()[2] == "| x\\|y |"


def test_table_escapes_angle_brackets_outside_code_spans() -> None:
    # Markdown shows an entity inside a code span literally.
    text = pages.table(["a"], [["`<sha256>  <path>` per <file>"], ["one ` <b>"]])
    assert "| `<sha256>  <path>` per &lt;file&gt; |" in text
    assert "| one ` &lt;b&gt; |" in text


def test_generated_json_carries_provenance() -> None:
    text = sources.support_matrix_json(ROOT)
    assert '"_generated_from": "preflight/support-matrix.yml' in text
    assert '"@versions.lock' not in text


def test_preflight_gets_the_gpu_lists_of_the_lock() -> None:
    lock = sources.load_yaml(ROOT / "versions.lock.yml")
    data = json.loads(sources.nvidia_gpus_json(ROOT))
    assert data["_generated_from"].startswith("versions.lock.yml")
    releases = lock["nvidia_driver_gpus"]["releases"]
    assert data["drivers"] == {
        str(v): {"open_module": e["open_module"], "proprietary_only": e["proprietary_only"]}
        for v, e in releases.items()
    }
    # The Turing control and the Ada card of the fixtures have the open module; the
    # Pascal card only the proprietary one; the Kepler card neither (legacy branch).
    (lists,) = data["drivers"].values()
    assert {"1E04", "2786"} <= set(lists["open_module"])
    assert "1D01" in lists["proprietary_only"]
    assert "1287" not in lists["open_module"] + lists["proprietary_only"]


def test_bootstrap_pins_come_from_the_lock() -> None:
    lock = sources.jsonable(sources.load_yaml(ROOT / "versions.lock.yml"))
    digest = hashlib.sha256((ROOT / "versions.lock.yml").read_bytes()).hexdigest()
    pins = bootstrap.pins_sh(ROOT)
    assert f"readonly PINKA_LOCK_SHA256={digest}\n" in pins
    assert f"readonly PINKA_UV_VERSION={lock['binaries']['uv']['version']}\n" in pins
    sha = lock["binaries"]["uv"]["assets"]["aarch64"]["sha256"]
    assert f"readonly PINKA_UV_SHA256_AARCH64={sha}\n" in pins
    assert f"readonly PINKA_PYTHON_VERSION={lock['python']['python_version']}\n" in pins
    requirements = [
        line for line in bootstrap.requirements_in(ROOT).splitlines() if not line.startswith("#")
    ]
    packages = lock["python"]["packages"]
    assert requirements == [f"{name}=={packages[name]}" for name in sorted(packages)]
    versions = yaml.safe_load(bootstrap.versions_yml(ROOT))
    assert versions == {"pinka_versions_lock_sha256": digest, "pinka_versions": lock}


def test_versions_yml_indents_sequences() -> None:
    text = bootstrap.versions_yml(ROOT)
    assert "    releases:\n      - '43'\n" in text


def test_bootstrap_usage_and_exit_codes_are_parsed() -> None:
    options = {o.names: o.value for o in bootstrap.options(ROOT)}
    assert options[("--machine",)] == "NAME"
    assert options[("--tags",)] == "T1,T2"
    assert options[("--tui", "--no-tui")] == ""
    assert options[("-h", "--help")] == ""
    codes = bootstrap.exit_codes(ROOT)
    assert len({c.code for c in codes}) == len(codes)
    by_name = {c.name: c for c in codes}
    assert by_name["EXIT_WSL_RESTART"].code == 75
    assert by_name["EXIT_REBOOT"].title == "reboot required"


def test_requirements_lock_must_match_requirements_in(tmp_path: Path) -> None:
    assert bootstrap.requirements_lock_problems(ROOT) == []
    shutil.copy2(ROOT / "versions.lock.yml", tmp_path / "versions.lock.yml")
    (tmp_path / "bootstrap").mkdir()
    lock = (ROOT / "bootstrap/requirements.lock").read_text(encoding="utf-8")
    (tmp_path / "bootstrap/requirements.lock").write_text(
        lock.replace("jmespath==", "jmespath==0.0.0-"), encoding="utf-8"
    )
    problems = bootstrap.requirements_lock_problems(tmp_path)
    assert len(problems) == 1
    assert "jmespath" in problems[0]
    assert "make bootstrap-lock" in problems[0]


def test_serving_data_comes_from_the_profiles_and_the_catalog() -> None:
    data = sources.serving_data(ROOT)
    assert data["profiles"]["ada-12g"] == {
        "min_vram_gib": 11500 / 1024,
        "compute_capability": "8.9",
    }
    # Both lists of models.catalog.yml, each model's estimate per profile.
    assert data["models"]["qwen3-8b-awq"] == {"ada-12g": 10.5}
    assert "llama-3.1-8b-instruct-awq" in data["models"]
    assert sources.plan_defaults(ROOT)["vllm_profile"] == "ada-12g"


@pytest.mark.parametrize(
    ("profile", "known", "message"),
    [
        (
            "name: a",
            "models:\n  - id: m\n    profiles: {b: {expected_vram_gib: 1}}\n",
            r"m names unknown profiles \['b'\]",
        ),
        ("name: other", "models: []\n", "its name 'other' must be 'a'"),
        (
            "name: a",
            "models:\n  - {id: m, profiles: {a: {expected_vram_gib: 1}}}\n"
            "restricted:\n  - {id: m, profiles: {a: {expected_vram_gib: 2}}}\n",
            "m appears twice",
        ),
    ],
)
def test_inconsistent_serving_data_is_refused(
    tmp_path: Path, profile: str, known: str, message: str
) -> None:
    (tmp_path / "vllm" / "profiles").mkdir(parents=True)
    (tmp_path / "vllm" / "profiles" / "a.yml").write_text(
        f"{profile}\ngpu: {{min_memory_mib: 1024, compute_capability: '8.9'}}\n", encoding="utf-8"
    )
    (tmp_path / "models.catalog.yml").write_text(known, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        sources.serving_data(tmp_path)


def test_preflight_knows_where_bootstrap_installs_the_nvidia_driver() -> None:
    """Each OS rule carries what the play does for its source group's driver."""
    data = json.loads(sources.support_matrix_json(ROOT))
    installs = {
        (r["source_group"], json.dumps(r["match"], sort_keys=True)): r[
            "bootstrap_installs_nvidia_driver"
        ]
        for r in data["os"]
        if "source_group" in r
    }
    by_group: dict[str, set[bool]] = {}
    for (group, _), value in installs.items():
        by_group.setdefault(group, set()).add(value)
    # Ubuntu's, Arch's and the RHEL-compatible releases' methods are verified and
    # the lock pins the driver on each of their fixed releases; Debian's and
    # Fedora's are not verified. A derivative mapped by its version (an EL or
    # Fedora derivative) may map to a release the lock does not pin.
    assert by_group == {
        "ubuntu": {True},
        "debian": {False},
        "fedora": {False},
        "rhel_like": {True, False},
        "opensuse": {True, False},
        "arch": {True},
    }
    # openSUSE: Leap 16.0 is pinned, Leap 15.6 is not, Tumbleweed's kmp and NVIDIA's
    # userspace come from two repositories that move apart; SLES's own repositories
    # are not read, and the derivatives may map to a release the lock does not pin.
    opensuse = {match: value for (group, match), value in installs.items() if group == "opensuse"}
    assert opensuse == {
        '{"id": "opensuse-leap", "version_id": "15.6"}': False,
        '{"id": "opensuse-leap", "version_id": "16.0"}': True,
        '{"id": "opensuse-tumbleweed"}': False,
        '{"id": "sles", "version_major_in": ["15", "16"]}': False,
        '{"id_like_contains": "suse"}': False,
    }
    # RHEL and its rebuilds are pinned; Oracle Linux and the other derivatives
    # of the group are not covered (their kernels differ).
    el = {match: value for (group, match), value in installs.items() if group == "rhel_like"}
    assert el == {
        '{"id_in": ["rhel", "almalinux", "rocky", "centos"], "version_major_in": ["9", "10"]}': (
            True
        ),
        '{"id_like_contains_any": ["rhel", "fedora", "centos"]}': False,
    }
    others = [r for r in data["os"] if "source_group" not in r]
    assert others and all("bootstrap_installs_nvidia_driver" not in r for r in others)


def test_the_release_keys_of_an_os_rule() -> None:
    known = ["el-9", "el-10", "opensuse-leap-15.6", "opensuse-leap-16.0", "ubuntu-24.04"]

    def keys(rule: dict[str, Any]) -> list[str] | None:
        return sources.rule_release_keys(rule, known)

    leap = {"id": "opensuse-leap", "version_id_in": ["15.6", "16.0"]}
    assert keys({"source_group": "opensuse", "match": leap}) == [
        "opensuse-leap-15.6",
        "opensuse-leap-16.0",
    ]
    rhel = {"id_in": ["rhel"], "version_major_in": ["9", "10"]}
    assert keys({"source_group": "rhel_like", "match": rhel}) == ["el-9", "el-10"]
    # SLES's majors are not Leap's versions, and a derivative may map to another
    # release's key (a Fedora derivative to el-<its version>): none.
    sles = {"id": "sles", "version_major_in": ["15", "16"]}
    assert keys({"source_group": "opensuse", "match": sles}) == []
    derivative = {"id_like_contains_any": ["rhel", "fedora"]}
    assert (
        keys({"source_group": "rhel_like", "match": derivative, "parent_from": "VERSION_ID"}) == []
    )
    mint = {"id_like_contains": "ubuntu"}
    assert keys({"source_group": "ubuntu", "match": mint, "parent_from": "UBUNTU_CODENAME"}) == [
        "ubuntu-24.04"
    ]
    rolling = {"source_group": "opensuse", "match": {"id": "opensuse-tumbleweed"}}
    assert keys({**rolling, "release_model": "rolling"}) is None
    assert keys({"source_group": "arch", "match": {"id": "x"}}) == []
    # A rule whose release keys the lock does not pin installs nothing by itself.
    drivers = {"default": {"source": "distro", "packages": ["d"]}}
    assert not sources.bootstrap_installs_nvidia_driver(drivers, "x", [], {})
    assert sources.bootstrap_installs_nvidia_driver(drivers, "x", None, {})


def test_bootstrap_installs_nvidia_driver_on_hand_made_entries() -> None:
    """The rule on entries; ansible/tests/test_filters.py compares it with the play."""
    drivers = {
        "default": {"source": "distro", "packages": []},
        "listed": {"source": "distro", "packages": ["nvidia-driver"]},
        "unverified": {"source": "distro", "packages": ["nvidia-driver"], "verify": "x"},
        "community_unverified": {
            "source": "community",
            "packages": ["akmod-nvidia"],
            "verify": "x",
        },
        "community": {"source": "community", "packages": ["akmod-nvidia"]},
    }
    install = sources.bootstrap_installs_nvidia_driver
    assert install(drivers, "listed")
    assert not install(drivers, "unverified")
    assert not install(drivers, "community_unverified")
    assert not install(drivers, "unknown-group")  # the default entry, as the play's filter
    # A distribution of the group whose own repositories were not read.
    listed = {"distros": ["opensuse-tumbleweed"], "other_distros": "TODO(verify): no"}
    marked = {"x": {**drivers["listed"], **listed}}
    assert not install(marked, "x", None, {}, ["sles"])
    assert not install(marked, "x", None, {}, [])  # a rule matched by ID_LIKE
    assert install(marked, "x", None, {}, ["opensuse-tumbleweed"])
    assert sources.rule_distros({"match": {"id": "sles"}}) == ["sles"]
    assert sources.rule_distros({"match": {"id_in": ["rhel", "ol"]}}) == ["rhel", "ol"]
    assert sources.rule_distros({"match": {"id_like_contains": "suse"}}) == []
    # A rolling release: only where every package comes from one repository.
    split = {"source": "vendor_repo", "repo": "r", "packages": ["k", "u"], "distro_packages": ["k"]}
    assert not install({"x": split}, "x", None, {})
    assert install({"x": split}, "x", ["x-1"], {"x-1": {"k": "1"}})
    with pytest.raises(ValueError, match="community repository: preflight cannot tell"):
        install(drivers, "community")


def test_the_exit_codes_page_refuses_a_code_both_outcome_and_other() -> None:
    from pinka_gen import pages  # noqa: PLC0415 - only here

    with pytest.raises(ValueError, match=r"both outcomes and others: \[2\]"):
        pages.exit_codes_page(
            {"supported": ("m", "b")}, {"supported": 2}, {2: ("usage_error", "x: y", "z")}, [], []
        )


# --- pending verification -----------------------------------------------------------------------


def _targets(*ids_and_os: tuple[str, str, str | None]) -> Any:
    from pinka_test_distros import targets as test_targets  # noqa: PLC0415

    return test_targets.TargetFile(
        tuple(
            test_targets.Target(
                id=i,
                remote="images",
                image="x/y/cloud",
                os_id=os_id,
                version_id=version,
                firewall="nftables",
                selinux=None,
                cpus=8,
                memory="10GiB",
                disk="130GiB",
            )
            for i, os_id, version in ids_and_os
        ),
        None,
    )


RULE = {"match": {"id": "ubuntu", "version_id": "26.04"}, "pending_verification": True}
PASSED = {"stages": dict.fromkeys(TEST_STAGES, "passed")}
FAILED = {"stages": {**dict.fromkeys(TEST_STAGES, "passed"), "smoke": "failed"}}


def test_a_release_stays_pending_until_the_latest_run_of_its_target_passed() -> None:
    targets = _targets(("ubuntu-26.04", "ubuntu", "26.04"), ("ubuntu-24.04", "ubuntu", "24.04"))
    pending = sources.pending_verification
    assert pending(RULE, targets, {}) is True
    assert pending(RULE, targets, {"ubuntu-24.04": {**PASSED, "target": "ubuntu-24.04"}}) is True
    assert pending(RULE, targets, {"ubuntu-26.04": {**PASSED, "target": "ubuntu-26.04"}}) is False
    # The latest run decides: a failing run after a passing one brings it back.
    from pinka_test_distros import results as test_results  # noqa: PLC0415

    runs = [
        {**PASSED, "target": "ubuntu-26.04", "tested_on": "2026-11-01"},
        {**FAILED, "target": "ubuntu-26.04", "tested_on": "2026-11-02"},
    ]
    assert pending(RULE, targets, test_results.latest(runs)) is True
    # An older passing run written after it does not count; a newer one does.
    assert pending(RULE, targets, test_results.latest([*runs, runs[0]])) is True
    newer = {**PASSED, "target": "ubuntu-26.04", "tested_on": "2026-11-03"}
    assert pending(RULE, targets, test_results.latest([*runs, newer])) is False


def test_every_target_of_a_pending_release_must_have_passed() -> None:
    targets = _targets(("ubuntu-26.04", "ubuntu", "26.04"), ("ubuntu-26.04-ufw", "ubuntu", "26.04"))
    latest = {"ubuntu-26.04": {**PASSED, "target": "ubuntu-26.04"}}
    assert sources.pending_verification(RULE, targets, latest) is True
    latest["ubuntu-26.04-ufw"] = {**PASSED, "target": "ubuntu-26.04-ufw"}
    assert sources.pending_verification(RULE, targets, latest) is False


def test_only_a_run_that_passed_every_stage_clears_it() -> None:
    targets = _targets(("ubuntu-26.04", "ubuntu", "26.04"))
    for stages in (
        {},
        {"launch": "passed", "bootstrap": "passed"},
        {**dict.fromkeys(TEST_STAGES, "passed"), "uninstall": "skipped"},
    ):
        latest = {"ubuntu-26.04": {"target": "ubuntu-26.04", "stages": stages}}
        assert sources.pending_verification(RULE, targets, latest) is True, stages
    assert sources.pending_verification(RULE, targets, {"ubuntu-26.04": PASSED}) is False


def test_a_pending_release_without_a_target_is_refused() -> None:
    with pytest.raises(ValueError, match=r"no target of tests/distros/targets\.yml tests"):
        sources.pending_verification(RULE, _targets(("ubuntu-24.04", "ubuntu", "24.04")), {})


def test_only_a_rule_of_one_id_and_version_can_be_pending() -> None:
    targets = _targets(("ubuntu-26.04", "ubuntu", "26.04"))
    for match in (
        {"id": "ubuntu", "version_id_in": ["26.04"]},
        {"id_in": ["ubuntu"], "version_id": "26.04"},
        {"id": "ubuntu"},
        {"id": "ubuntu", "version_id": "26.04", "version_major_in": ["26"]},
    ):
        rule = {"match": match, "pending_verification": True}
        with pytest.raises(ValueError, match="only a rule that matches one id and one version_id"):
            sources.pending_verification(rule, targets, {})


def test_the_compiled_matrix_marks_ubuntu_2604_pending_from_the_results() -> None:
    data = json.loads(sources.support_matrix_json(ROOT))
    (rule,) = [r for r in data["os"] if r["match"] == {"id": "ubuntu", "version_id": "26.04"}]
    # No run of its target is recorded yet.
    assert rule["pending_verification"] is True
    assert rule["tier"] == "supported"
    assert rule["source_group"] == "ubuntu"
    assert all("pending_verification" not in r for r in data["os"] if r is not rule)
    # No run that counts for an environment is recorded yet either.
    pending = {n: e.get("pending_verification") for n, e in data["environment"].items()}
    assert pending == {
        "baremetal": True,
        "wsl2": True,
        "vm": True,
        "wsl1": None,
        "container": None,
        "unknown": None,
    }


def test_the_compiled_matrix_follows_the_latest_run_in_the_results(tmp_path: Path) -> None:
    from pinka_test_distros import results as test_results  # noqa: PLC0415

    for rel in (
        "versions.lock.yml",
        "preflight/support-matrix.yml",
        "ansible/component-sources.yml",
        "tests/distros/targets.yml",
        "tests/real-machine/results.yml",
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, tmp_path / rel)
    results = tmp_path / "tests" / "distros" / "results.yml"

    def pending() -> bool:
        data = json.loads(sources.support_matrix_json(tmp_path))
        (rule,) = [r for r in data["os"] if r["match"] == {"id": "ubuntu", "version_id": "26.04"}]
        return bool(rule["pending_verification"])

    def run(stages: dict[str, Any], day: str) -> dict[str, Any]:
        return {**stages, "target": "ubuntu-26.04", "tested_on": day}

    assert pending() is True  # no run recorded
    test_results.update(results, [run(PASSED, "2026-11-01")])
    assert pending() is False
    test_results.update(results, [run(FAILED, "2026-11-02")])
    assert pending() is True
    # An older passing run written later does not count; a newer one does.
    test_results.update(results, [run(PASSED, "2026-10-30")])
    assert pending() is True
    test_results.update(results, [run(PASSED, "2026-11-03")])
    assert pending() is False
    assert len(test_results.load(results)) == 4  # every run kept


def test_the_versions_page_shows_a_version_per_architecture() -> None:
    from pinka_gen import versions  # noqa: PLC0415 - only here

    section = {
        "verified_on": "2026-11-13",
        "source": "test",
        "incus": {
            "ubuntu-24.04": {"incus": {"x86_64": "1:6.0.7-a", "aarch64": "1:6.0.7-b"}},
            "el-9": "TODO(verify)",
        },
        "docker": {"ubuntu-24.04": {"docker-ce": "5:29.8.2-1"}},
    }
    text = "".join(versions._packages({"packages": section}))
    assert "| ubuntu-24.04 | incus | `1:6.0.7-a` (x86_64), `1:6.0.7-b` (aarch64) |" in text
    assert "| ubuntu-24.04 | docker-ce | `5:29.8.2-1` |" in text
    assert "| el-9 | — | TODO(verify) |" in text


MATRIX = {
    "os": [
        {"match": {"id": "ubuntu"}, "tier": "supported"},
        {"match": {"id": "fedora"}, "tier": "tested"},
        {"match": {"any": True}, "tier": "unsupported"},
    ]
}
VM_TARGETS = (
    ("ubuntu-24.04", "ubuntu", "24.04"),
    ("ubuntu-26.04", "ubuntu", "26.04"),
    ("fedora-44", "fedora", "44"),
)


def _vm_pending(*runs: dict[str, Any]) -> bool:
    return sources.environment_pending(MATRIX, "vm", _targets(*VM_TARGETS), list(runs), [])


def _run(stages: dict[str, Any], target: str, day: str, **more: Any) -> dict[str, Any]:
    return {**stages, "target": target, "tested_on": day, **more}


def test_vm_follows_the_latest_run_of_any_supported_target() -> None:
    passed = _run(PASSED, "ubuntu-24.04", "2026-11-01")
    assert _vm_pending() is True
    assert _vm_pending(passed) is False
    # A later failing run of another supported target brings it back, a newer passing one clears it.
    failed = _run(FAILED, "ubuntu-26.04", "2026-11-02")
    assert _vm_pending(passed, failed) is True
    assert _vm_pending(failed, passed) is True
    assert _vm_pending(passed, failed, _run(PASSED, "ubuntu-24.04", "2026-11-03")) is False
    # Of runs on the same day, the one written last decides.
    assert _vm_pending(failed, _run(PASSED, "ubuntu-24.04", "2026-11-02")) is False
    assert _vm_pending(_run(PASSED, "ubuntu-24.04", "2026-11-02"), failed) is True


def test_runs_that_do_not_count_for_vm() -> None:
    passed = _run(PASSED, "ubuntu-24.04", "2026-11-01")
    for other in (
        _run(FAILED, "fedora-44", "2026-11-05"),  # a tested release
        _run(FAILED, "gone-1.0", "2026-11-05"),  # no target any more
        _run(FAILED, "ubuntu-24.04", "2026-11-05", arch="aarch64"),
    ):
        assert _vm_pending(passed, other) is False, other
        assert _vm_pending({**other, **PASSED}) is True, other
    unfinished = {"stages": {"launch": "passed", "bootstrap": "passed"}}
    assert _vm_pending(passed, _run(unfinished, "ubuntu-24.04", "2026-11-05")) is True


def _install(role: str, environment: str, day: str, result: str) -> dict[str, str]:
    return {
        "commit": "a" * 40,
        "tree": "b" * 40,
        "role": role,
        "environment": environment,
        "tested_on": day,
        "result": result,
    }


@pytest.mark.parametrize(
    ("environment", "role", "other_role", "other"),
    [
        ("baremetal", "bare-metal-host", "wsl2-host", "wsl2"),
        ("wsl2", "wsl2-host", "bare-metal-host", "baremetal"),
    ],
)
def test_a_real_machine_environment_follows_the_latest_install_of_its_role(
    environment: str, role: str, other_role: str, other: str
) -> None:
    def pending(*installs: dict[str, str]) -> bool:
        return sources.environment_pending(
            MATRIX,
            environment,
            _targets(*VM_TARGETS),
            # A passing VM run says nothing about a real machine.
            [_run(PASSED, "ubuntu-24.04", "2026-11-01")],
            list(installs),
        )

    passed = _install(role, environment, "2026-11-01", "passed")
    assert pending() is True
    assert pending(passed) is False
    for result in ("failed", "flaky"):
        later = _install(role, environment, "2026-11-02", result)
        assert pending(passed, later) is True
        assert pending(later, passed) is True
        assert pending(later) is True
    # Neither the other environment's results nor a GPU host's count.
    assert pending(_install(other_role, other, "2026-11-01", "passed")) is True
    assert pending(_install("gpu-host", environment, "2026-11-01", "passed")) is True
    assert pending(passed, _install(other_role, other, "2026-11-02", "failed")) is False
    assert pending(passed, _install("gpu-host", environment, "2026-11-02", "failed")) is False


def test_an_environment_no_test_verifies_cannot_be_pending() -> None:
    with pytest.raises(ValueError, match="the environment container pending_verification; no test"):
        sources.environment_pending(MATRIX, "container", _targets(*VM_TARGETS), [], [])


def test_the_compiled_matrix_and_the_pages_follow_both_results_files(tmp_path: Path) -> None:
    from pinka_test_distros import results as test_results  # noqa: PLC0415

    from pinka_gen import readme  # noqa: PLC0415

    for rel in (
        "versions.lock.yml",
        "preflight/support-matrix.yml",
        "ansible/component-sources.yml",
        "tests/distros/targets.yml",
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, tmp_path / rel)
    # No result yet, whatever the repository has recorded.
    for rel in ("tests/distros/results.yml", "tests/real-machine/results.yml"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("schema_version: 1\nresults: []\n", encoding="utf-8")

    def shown() -> dict[str, str]:
        page = pages.support_matrix_page(tmp_path)
        text = readme.environments(tmp_path)
        out = {}
        for name in ("baremetal", "wsl2", "vm"):
            (tier,) = re.findall(rf"^\| {name} \| ([^|]+) \|$", text, re.MULTILINE)
            assert f"| {name} | {tier} | {name} |" in page
            out[name] = tier
        return out

    pending = "supported (pending verification)"
    assert shown() == {"baremetal": pending, "wsl2": pending, "vm": pending}
    test_results.update(
        tmp_path / "tests/distros/results.yml",
        [_run(PASSED, "debian-13", "2026-11-01", commit="a" * 40)],
    )
    assert shown() == {"baremetal": pending, "wsl2": pending, "vm": "supported"}
    installs = tmp_path / "tests/real-machine/results.yml"
    installs.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "results": [_install("wsl2-host", "wsl2", "2026-11-01", "passed")],
            }
        ),
        encoding="utf-8",
    )
    assert shown() == {"baremetal": pending, "wsl2": "supported", "vm": "supported"}
