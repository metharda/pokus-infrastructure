"""The component source matrix agrees with versions.lock.yml and the support matrix.

Every ``vendor_repo`` entry references a repository
definition whose key URL and fingerprint are in versions.lock.yml, and the lock
pins packages per release for every fixed release the support matrix accepts.
"""

from __future__ import annotations

import fnmatch
import json
import string
from typing import Any

import pytest

import pinka
from ansible_testlib import ANSIBLE, INFRA, debian_codenames, load_yaml

SOURCES = load_yaml(ANSIBLE / "component-sources.yml")
LOCK = load_yaml(INFRA / "versions.lock.yml")
MATRIX = json.loads((INFRA / "preflight" / "support-matrix.json").read_text(encoding="utf-8"))
GROUPS = {"default", *pinka.SOURCE_GROUPS.values()}
PLACEHOLDERS = {"distro", "codename", "major", "deb_arch", "opensuse_release", "cuda_arch"}
LOCKED_COMPONENTS = ("docker", "nvidia_container_toolkit", "incus", "tailscale")


def entries() -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (component, group, entry)
        for component, groups in SOURCES["components"].items()
        for group, entry in groups.items()
    ]


def test_every_component_has_a_default_and_known_groups() -> None:
    for component, groups in SOURCES["components"].items():
        assert "default" in groups, component
        assert set(groups) <= GROUPS, component


@pytest.mark.parametrize(("component", "group", "entry"), entries())
def test_entry_shape(component: str, group: str, entry: dict[str, Any]) -> None:
    assert set(entry) <= {
        "source",
        "repo",
        "extra_repos",
        "packages",
        "distro_packages",
        "channel",
        "method",
        "tier",
        "verify",
        "distros",
        "other_distros",
        "kernel_devel",
        "kernel_exclude",
        "keep_installed",
        "kernel_symbols",
    }
    # The kmp built for one kernel, from the distribution beside the vendor's.
    if "kernel_symbols" in entry:
        assert (component, group) == ("nvidia_driver", "opensuse"), (component, group)
        assert set(entry["kernel_symbols"]) == {"module", "kernel"}, group
        assert entry["kernel_symbols"]["module"] in entry.get("distro_packages", []), group
    # Verified only on the distributions listed; any other of the group stops.
    if "distros" in entry or "other_distros" in entry:
        assert entry["distros"] and all(isinstance(d, str) for d in entry["distros"]), group
        assert entry["other_distros"].startswith("TODO(verify): "), (component, group)
    # The running kernel's development package and the packages kept at a
    # version that existed before: the driver's, on dnf's releases only.
    if {"kernel_devel", "kernel_exclude", "keep_installed"} & set(entry):
        assert (component, group) == ("nvidia_driver", "rhel_like"), (component, group)
        assert set(entry["keep_installed"]) <= set(entry["packages"]), group
        assert entry["kernel_exclude"] and entry["kernel_devel"][""], group
        assert all(v == "" or v.startswith("+") for v in entry["kernel_devel"]), group
        # dnf matches the patterns as globs: never the development packages.
        for package in entry["kernel_devel"].values():
            assert not [x for x in entry["kernel_exclude"] if fnmatch.fnmatchcase(package, x)]
    assert entry["source"] in ("vendor_repo", "distro", "community"), (component, group)
    assert isinstance(entry["packages"], list), (component, group)
    if "repo" in entry:
        assert entry["repo"] in SOURCES["repositories"], (component, group)
    # Further repositories and the distribution's packages beside a vendor's.
    for name in entry.get("extra_repos", []):
        assert name in SOURCES["repositories"], (component, group, name)
    if "extra_repos" in entry or "distro_packages" in entry:
        assert entry["source"] == "vendor_repo" and "repo" in entry, (component, group)
    assert set(entry.get("distro_packages", [])) <= set(entry["packages"]), (component, group)
    if entry["source"] == "vendor_repo":
        assert "repo" in entry, (component, group)
    if "verify" in entry:
        assert entry["verify"].startswith("TODO(verify): "), (component, group)
    if component == "incus":
        assert entry["channel"] in ("lts", "non_lts"), group
    if component == "nvidia_driver":
        assert entry["method"] in ("dkms", "akmods", "kmp", "prebuilt", "manual"), group


def repository_keys(name: str) -> set[str]:
    """The lock keys a repository names: its key, filled in for each release that uses it."""
    key = SOURCES["repositories"][name]["key"]
    if "{" not in key:
        return {key}
    groups = {
        group
        for _, group, entry in entries()
        if name == entry.get("repo") or name in entry.get("extra_repos", [])
    }
    assert groups <= {"rhel_like"}, (name, groups)  # {major}: the RHEL-compatible majors
    return {
        key.format(major=k.removeprefix("el-")) for k in fixed_release_keys() if k.startswith("el-")
    }


@pytest.mark.parametrize("name", sorted(SOURCES["repositories"]))
def test_repository_definitions(name: str) -> None:
    repo = SOURCES["repositories"][name]
    assert repository_keys(name) <= set(LOCK["repository_keys"]["keys"]), name
    fields = {f for _, f, _, _ in string.Formatter().parse(repo["key"]) if f}
    assert fields <= {"major"}, name
    assert set(repo) <= {
        "type",
        "key",
        "uri",
        "suite",
        "components",
        "baseurl",
        "metalink",
        "repo_gpgcheck",
        "module_hotfixes",
        "includepkgs",
        "verify",
    }
    if "includepkgs" in repo:
        # dnf only (the pkg role refuses it for zypper).
        assert repo["type"] == "rpm", name
        assert repo["includepkgs"] and all(isinstance(p, str) for p in repo["includepkgs"]), name
        # Plain names, as the lock tools match them (dnf would also take globs).
        assert not [p for p in repo["includepkgs"] if set(p) & set("*?[]")], name
    if "verify" in repo:
        assert repo["verify"].startswith("TODO(verify): "), name
    if repo["type"] == "apt":
        templates = [repo["uri"], repo["suite"]]
        assert isinstance(repo["components"], list), name
    else:
        assert repo["type"] == "rpm", name
        # One of a baseurl and a metalink (dnf only: the pkg role refuses it for zypper).
        assert ("baseurl" in repo) != ("metalink" in repo), name
        templates = [repo.get("baseurl") or repo["metalink"]]
    for template in templates:
        fields = {f for _, f, _, _ in string.Formatter().parse(template) if f}
        assert fields <= PLACEHOLDERS, (name, template)
        assert template.startswith(("https://", "{", "/")), (name, template)


def test_a_repository_limited_to_a_package_list_lists_what_its_entries_take() -> None:
    # dnf takes from such a repository only the packages it lists; an entry
    # whose repositories all list theirs installs nothing else from them.
    repos = SOURCES["repositories"]
    for component, group, entry in entries():
        if entry.get("source") != "vendor_repo":
            continue
        names = [entry["repo"], *entry.get("extra_repos", [])]
        lists = [repos[n].get("includepkgs") for n in names]
        if any(lists):
            assert all(lists), (component, group)
            listed = {p for each in lists for p in each}
            own = set(entry.get("distro_packages", []))
            assert set(entry["packages"]) - own == listed, (component, group)


def test_repositories_are_used() -> None:
    used = {entry["repo"] for _, _, entry in entries() if "repo" in entry}
    used |= {name for _, _, entry in entries() for name in entry.get("extra_repos", [])}
    assert used == set(SOURCES["repositories"])


def fixed_release_keys() -> list[str]:
    """Release keys of every supported or tested non-rolling release in the matrix."""
    codenames = debian_codenames()
    by_release = {(e["distro"], e["version"]): name for name, e in codenames.items()}
    keys = set()
    for row in MATRIX["os"]:
        if row["tier"] not in ("supported", "tested") or row["release_model"] == "rolling":
            continue
        match = row["match"]
        for distro in match.get("id_in") or [match["id"]]:
            for version in (
                match.get("version_id_in") or match.get("version_major_in") or [match["version_id"]]
            ):
                os_info = {
                    "id": distro,
                    "version_id": version,
                    "codename": by_release.get((distro, version)),
                }
                profile = {
                    "family": row["family"],
                    "release_model": row["release_model"],
                    "os": os_info,
                }
                keys.add(pinka.release_identity(profile, codenames)["release_key"])
    return sorted(keys)


def test_matrix_release_keys() -> None:
    assert fixed_release_keys() == sorted(
        [
            "debian-13",
            "el-10",
            "el-9",
            "fedora-43",
            "fedora-44",
            "opensuse-leap-15.6",
            "opensuse-leap-16.0",
            "ubuntu-22.04",
            "ubuntu-24.04",
            "ubuntu-26.04",
        ]
    )


@pytest.mark.parametrize("component", LOCKED_COMPONENTS)
def test_lock_covers_every_fixed_release(component: str) -> None:
    # A value may still be the unverified marker (make lock-check fails on
    # it); the release key itself must exist so nothing is forgotten.
    assert set(fixed_release_keys()) <= set(LOCK["packages"][component]), component


@pytest.mark.parametrize("component", [*LOCKED_COMPONENTS, "nvidia_driver"])
def test_locked_packages_belong_to_the_component(component: str) -> None:
    names = {p for entry in SOURCES["components"][component].values() for p in entry["packages"]}
    for release, pins in LOCK["packages"][component].items():
        if isinstance(pins, dict):
            assert set(pins) <= names, (component, release)


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
@pytest.mark.parametrize("release", ["ubuntu-24.04", "ubuntu-26.04", "ubuntu-22.04", "debian-13"])
def test_apt_installs_and_holds_the_whole_incus_build(release: str, arch: str) -> None:
    # apt takes the newest build of a package without a version, whatever the
    # pinned incus requires: every package of the build carries the same version.
    build = {"incus", "incus-base", "incus-client"}
    entry = pinka.component_source(
        SOURCES["components"], "incus", release.partition("-")[0], release.partition("-")[0]
    )
    versions = pinka.lock_packages(LOCK["packages"], "incus", release, arch)
    specs = dict(s.split("=") for s in pinka.package_specs(entry["packages"], versions, "apt"))
    assert set(specs) == build
    assert len(set(specs.values())) == 1, specs
    held = pinka.apt_pin_block({p: v for p, v in versions.items() if p in entry["packages"]})
    assert {
        line.removeprefix("Package: ") for line in held.splitlines() if line.startswith("Package: ")
    } == build


def test_the_incus_role_installs_and_holds_every_package_of_its_source() -> None:
    path = ANSIBLE / "roles/incus/tasks/install.yml"
    tasks = {t["name"]: t.get("vars") or {} for t in load_yaml(path)}
    install, hold = tasks["Install Incus"], tasks["Hold the Incus packages"]
    assert install["pkg_packages"] == hold["pkg_hold_packages"] == "{{ incus_source.packages }}"
    assert install["pkg_versions"] == hold["pkg_versions"] == "{{ incus_versions }}"
