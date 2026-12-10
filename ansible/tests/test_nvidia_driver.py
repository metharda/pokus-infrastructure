"""The NVIDIA driver's transaction: the running kernel, its development package, kept packages.

The values are taken from provider_baremetal's ``nvidia.yml`` and the pkg
role and evaluated with Ansible's templating, so the tests follow the code.
"""

from __future__ import annotations

import fnmatch
from typing import Any

import pytest

import pinka
from ansible_testlib import ANSIBLE, ROLES, evaluate, load_yaml, template_value
from pinka_lockcheck import rpmindex

DRIVERS = load_yaml(ANSIBLE / "component-sources.yml")["components"]["nvidia_driver"]
EL = DRIVERS["rhel_like"]
LEAP = DRIVERS["opensuse"]
LOCK = {
    "nvidia_driver": {
        "el-9": {
            "kmod-nvidia-open-dkms": "3:580.196.07-1.el9",
            "dkms": "3.4.4-1.el9",
        }
    }
}


def task(name: str, file: str = "nvidia.yml", role: str = "provider_baremetal") -> dict[str, Any]:
    """The task called ``name`` in a role's task file (blocks included)."""
    pending = list(load_yaml(ROLES / role / "tasks" / file))
    while pending:
        item = pending.pop(0)
        if item.get("name") == name:
            found: dict[str, Any] = item
            return found
        pending.extend(item.get("block", []))
    raise AssertionError(f"{role}/{file}: no task {name!r}")


@pytest.mark.parametrize(
    ("kernel", "architecture", "expected"),
    [
        (
            "5.14.0-570.12.1.el9_6.x86_64",
            "x86_64",
            {"name": "kernel-devel-matched", "version": "5.14.0-570.12.1.el9_6"},
        ),
        (
            "6.12.0-55.9.1.el10_0.aarch64+64k",
            "aarch64",
            {"name": "kernel-64k-devel-matched", "version": "6.12.0-55.9.1.el10_0"},
        ),
        (
            "5.14.0-570.12.1.el9_6.x86_64+debug",
            "x86_64",
            {"name": "kernel-debug-devel-matched", "version": "5.14.0-570.12.1.el9_6"},
        ),
        (
            "5.14.0-570.12.1.el9_6.x86_64+rt",
            "x86_64",
            {"name": "kernel-rt-devel", "version": "5.14.0-570.12.1.el9_6"},
        ),
        (
            "5.14.0-570.12.1.el9_6.x86_64+rt-debug",
            "x86_64",
            {"name": "kernel-rt-debug-devel", "version": "5.14.0-570.12.1.el9_6"},
        ),
        # A variant without a listed package, a release without the
        # architecture, and the architecture alone: nothing, so the play stops.
        ("6.12.0-55.9.1.el10_0.aarch64+64k-debug", "aarch64", {}),
        ("5.14.0-570.12.1.el9_6.x86_64", "aarch64", {}),
        ("5.14.0-570.12.1.el9_6", "x86_64", {}),
        (".x86_64", "x86_64", {}),
    ],
)
def test_the_running_kernels_development_package(
    kernel: str, architecture: str, expected: dict[str, str]
) -> None:
    assert pinka.kernel_devel(EL["kernel_devel"], kernel, architecture) == expected


def test_the_excludes_hold_back_every_kernel_and_no_development_package() -> None:
    # Every variant the data names (and 64k-debug, which it stops for): its
    # meta package and the -core package that holds the bootable kernel, and
    # the unified kernel image; dnf matches the patterns as globs.
    variants = [v.lstrip("+") for v in EL["kernel_devel"] if v] + ["64k-debug"]
    kernels = ["kernel", "kernel-core", "kernel-uki-virt", "kernel-uki-virt-addons"]
    kernels += [f"kernel-{v}-uki-virt" for v in variants]
    kernels += [f"kernel-{v}{core}" for v in variants for core in ("", "-core")]
    patterns = EL["kernel_exclude"]
    for name in kernels:
        assert any(fnmatch.fnmatchcase(name, x) for x in patterns), name
    for name in EL["kernel_devel"].values():
        assert not any(fnmatch.fnmatchcase(name, x) for x in patterns), name


def picked(kernel: str, kept_results: list[dict[str, Any]]) -> dict[str, Any]:
    facts = task("Pick the running kernel's development package and the kept versions")
    variables = {
        "provider_baremetal_driver": EL,
        "ansible_facts": {"kernel": kernel, "architecture": "x86_64"},
        "provider_baremetal_kept": {"results": kept_results},
    }
    value = template_value(facts["ansible.builtin.set_fact"], variables)
    assert isinstance(value, dict)
    return value


def test_a_pre_existing_dkms_is_kept_at_its_version_and_not_held() -> None:
    # Only a package the record lists as pre-existing is looked up.
    loop = task("Find the versions of the pre-existing packages kept as they are")["loop"]
    for preexisting, expected in (
        ({"packages": {"dkms": "3.1.8-1.el9", "bash": "5.1"}}, ["dkms"]),
        ({"packages": {"bash": "5.1"}}, []),
        ({}, []),  # a legacy record decides nothing
    ):
        variables = {"provider_baremetal_driver": EL, "pinka_preexisting": preexisting}
        assert template_value(loop, variables) == expected, preexisting
    facts = picked(
        "5.14.0-570.12.1.el9_6.x86_64",
        [{"rc": 0, "stdout": "dkms 0:3.1.8-1.el9"}],
    )
    assert facts["provider_baremetal_kept_versions"] == {"dkms": "3.1.8-1.el9"}
    assert picked("5.14.0-570.12.1.el9_6.x86_64", [{"rc": 0, "stdout": "dkms 1:3.2-1.el9"}])[
        "provider_baremetal_kept_versions"
    ] == {"dkms": "1:3.2-1.el9"}
    install = task("Install the pinned NVIDIA driver packages")["vars"]
    hold = task("Hold the NVIDIA driver packages")["vars"]
    variables = {
        **facts,
        "provider_baremetal_driver": EL,
        "pinka_versions": {"packages": LOCK},
        "pinka_release_key": "el-9",
        "ansible_facts": {"architecture": "x86_64"},
    }
    packages = template_value(install["pkg_packages"], variables)
    versions = template_value(install["pkg_versions"], variables)
    assert packages == [*EL["packages"], "kernel-devel-matched"]
    assert versions == {
        "kmod-nvidia-open-dkms": "3:580.196.07-1.el9",
        "dkms": "3.1.8-1.el9",
        "kernel-devel-matched": "5.14.0-570.12.1.el9_6",
    }
    assert template_value(install["pkg_exclude"], variables) == EL["kernel_exclude"]
    held = template_value(hold["pkg_hold_packages"], variables)
    assert "dkms" not in held and set(held) == set(EL["packages"]) - {"dkms"}
    assert "kernel-devel-matched" not in held


def test_dkms_pinka_installs_is_pinned_and_held() -> None:
    facts = picked("5.14.0-570.12.1.el9_6.x86_64", [])
    variables = {
        **facts,
        "provider_baremetal_driver": EL,
        "pinka_versions": {"packages": LOCK},
        "pinka_release_key": "el-9",
        "ansible_facts": {"architecture": "x86_64"},
    }
    install = task("Install the pinned NVIDIA driver packages")["vars"]
    hold = task("Hold the NVIDIA driver packages")["vars"]
    assert template_value(install["pkg_versions"], variables)["dkms"] == "3.4.4-1.el9"
    assert set(template_value(hold["pkg_hold_packages"], variables)) == set(EL["packages"])


def test_an_unknown_kernel_variant_stops_before_anything_is_installed() -> None:
    stop = task("Stop when the running kernel has no known development package")
    assert stop["vars"]["bootstrap_signal_code"] == 77
    tasks = [t["name"] for t in load_yaml(ROLES / "provider_baremetal/tasks/nvidia.yml")]
    assert tasks.index("Look up the running kernel's development package and the kept packages") < (
        tasks.index("Install the NVIDIA driver")
    )
    for kernel, stops in (
        ("5.14.0-570.12.1.el9_6.x86_64+64k-debug", True),
        ("5.14.0-570.12.1.el9_6.x86_64", False),
    ):
        variables = {"provider_baremetal_driver": EL, **picked(kernel, [])}
        assert all(evaluate(str(c), variables) for c in stop["when"]) is stops, kernel
    # A source without kernel_devel (zypper, apt, pacman) looks nothing up.
    ubuntu = {"source": "distro", "packages": ["nvidia-driver-580-open"]}
    facts = template_value(
        task("Pick the running kernel's development package and the kept versions")[
            "ansible.builtin.set_fact"
        ],
        {
            "provider_baremetal_driver": ubuntu,
            "ansible_facts": {"kernel": "6.8.0-40-generic", "architecture": "x86_64"},
            "provider_baremetal_kept": {"results": []},
        },
    )
    assert facts == {
        "provider_baremetal_kernel_devel": {},
        "provider_baremetal_kept_versions": {},
        "provider_baremetal_kernel_package": [],
        "provider_baremetal_kernel_floor": "",
    }
    variables = {"provider_baremetal_driver": ubuntu, **facts}
    assert not all(evaluate(str(c), variables) for c in stop["when"])
    install = task("Install the pinned NVIDIA driver packages")["vars"]
    assert template_value(install["pkg_exclude"], variables) == []


def test_the_pkg_role_excludes_only_with_dnf() -> None:
    refuse = task(
        "Refuse excluded packages for another package manager than dnf", "main.yml", "pkg"
    )
    for manager, exclude, passes in (
        ("dnf", ["kernel"], True),
        ("zypper", ["kernel"], False),
        ("apt", [], True),
    ):
        variables = {"pinka_pkg_manager": manager, "pkg_exclude": exclude}
        assert evaluate(refuse["ansible.builtin.assert"]["that"], variables) is passes, manager
    dnf = task("Install packages with dnf", "install_dnf.yml", "pkg")["ansible.builtin.dnf"]
    assert dnf["exclude"] == "{{ pkg_exclude }}"


def test_every_optional_option_of_the_pkg_role_has_its_default_in_the_role() -> None:
    # Ansible takes a role variable's default from defaults/main.yml, never
    # from argument_specs: an option without one is undefined in every call
    # that does not pass it.
    defaults = load_yaml(ROLES / "pkg/defaults/main.yml")
    for entry, spec in load_yaml(ROLES / "pkg/meta/argument_specs.yml")["argument_specs"].items():
        for name, option in spec["options"].items():
            if not option.get("required"):
                assert name in defaults, (entry, name)
                assert defaults[name] == option["default"], (entry, name)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("6.12.0-160000.6.1", "6.12.0-160000.42.1"),
        ("6.12.0-160000.6.1", "6.12.0-160000.6.1"),
        ("6.12.0-160000.6.2", "6.12.0-160000.6.10"),
        ("1:6.0-1", "6.12.0-160000.6.1"),
        ("6.12.0-160000.6.1", "6.12.0~rc1-160000.6.1"),
        ("6.12.0^git1-1", "6.12.0-1"),
        ("5.5p10-1", "5.5p1-1"),
        ("6.12.0-160000.41-default", "6.12.0-160000.41.1"),
    ],
)
def test_the_play_orders_rpm_versions_as_the_lock_tools_do(left: str, right: str) -> None:
    expected = rpmindex.compare_versions(left, right)
    assert pinka.rpm_version_compare(left, right) == expected
    assert pinka.rpm_version_compare(right, left) == -expected


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        # rpm's own order (rpmvercmp): numbers by value, a tilde sorts before
        # anything, a caret after the end but before more, digits after letters,
        # the epoch first.
        ("6.12.0-160000.6.1", "6.12.0-160000.42.1", -1),
        ("6.12.0-160000.06.1", "6.12.0-160000.6.1", 0),
        ("6.12.0~rc1-1", "6.12.0-1", -1),
        ("6.12.0^git1-1", "6.12.0-1", 1),
        ("6.12.0^git1-1", "6.12.0.1-1", -1),
        ("5.5p10-1", "5.5p1-1", 1),
        ("1.a-1", "1.1-1", -1),
        ("1:1.0-1", "2.0-1", 1),
    ],
)
def test_the_play_orders_rpm_versions_as_rpm_does(left: str, right: str, expected: int) -> None:
    assert pinka.rpm_version_compare(left, right) == expected
    assert pinka.rpm_version_compare(right, left) == -expected


LEAP_LOCK = {
    "releases": {"opensuse-leap-16.0": {"kernel-default": {"x86_64": "6.12.0-160000.6.1"}}}
}


def leap_stop(
    stdout: str, rc: int = 0, release_key: str = "opensuse-leap-16.0"
) -> tuple[bool, str]:
    """Whether the play stops for the running kernel, given rpm's answer, and its message."""
    facts = task("Pick the running kernel's development package and the kept versions")
    variables = {
        "provider_baremetal_driver": LEAP,
        "ansible_facts": {"kernel": "6.12.0-160000.41-default", "architecture": "x86_64"},
        "provider_baremetal_kept": {"results": []},
        "provider_baremetal_running_kernel": {
            "rc": rc,
            "stdout": stdout,
            "stdout_lines": stdout.splitlines(),
        },
        "pinka_versions": {"nvidia_driver_kernels": LEAP_LOCK},
        "pinka_release_key": release_key,
    }
    picked = template_value(facts["ansible.builtin.set_fact"], variables)
    stop = task("Stop when the running kernel is older than the driver's kernel module needs")
    variables = {**variables, **picked}
    message = template_value(stop["vars"]["bootstrap_signal_message"], variables)
    assert "kernel-default" in message
    return all(evaluate(str(c), variables) for c in stop["when"]), " ".join(message.split())


def leap_stops(stdout: str, rc: int = 0, release_key: str = "opensuse-leap-16.0") -> bool:
    return leap_stop(stdout, rc, release_key)[0]


def test_a_kmp_installs_only_on_a_running_kernel_at_the_locks_oldest_build_or_later() -> None:
    assert not leap_stops("kernel-default 0:6.12.0-160000.6.1")
    assert not leap_stops("kernel-default 0:6.12.0-160000.42.1")
    assert leap_stops("kernel-default 0:6.12.0-160000.5.1")
    # Another kernel package (the 64kb flavour), none, or an unknown release.
    assert leap_stops("kernel-64kb 0:6.12.0-160000.42.1")
    # rpm prints why it found none on stdout and exits 1.
    stops, message = leap_stop("no package provides kernel-uname-r = 6.12.0-160000.41-default", 1)
    assert stops
    assert "The running kernel 6.12.0-160000.41-default is of no installed package." in message
    stops, message = leap_stop("kernel-64kb 0:6.12.0-160000.42.1")
    assert "is kernel-64kb 6.12.0-160000.42.1. Boot a kernel-default kernel of that" in message
    # A release the lock names no oldest build for: install by hand.
    stops, message = leap_stop("kernel-default 0:6.12.0-160000.42.1", 0, "opensuse-leap-16.1")
    assert stops
    assert "(no build the lock names for this release)" in message
    assert "Install the driver following your distribution's documentation" in message
    assert "Boot a" not in message
    assert leap_stops("kernel-default 0:6.12.0-160000.42.1", release_key="opensuse-leap-16.1")
    # Two packages that claim the running kernel: not one answer.
    assert leap_stops("kernel-default 0:6.12.0-160000.42.1\nkernel-default 0:6.12.0-160000.43.1")


def test_the_running_kernel_is_asked_by_its_uname_and_only_for_a_kmp() -> None:
    find = task("Find the running kernel's package")
    argv = find["ansible.builtin.command"]["argv"]
    assert argv[-2:] == ["--whatprovides", "kernel-uname-r = {{ ansible_facts['kernel'] }}"]
    assert find["when"] == "provider_baremetal_driver.kernel_symbols is defined"
    stop = task("Stop when the running kernel is older than the driver's kernel module needs")
    assert stop["vars"]["bootstrap_signal_code"] == 77
    # The EL source has no kmp: nothing is asked and nothing stops.
    assert "kernel_symbols" not in EL
    assert not evaluate(str(stop["when"][0]), {"provider_baremetal_driver": EL})


# --- the driver's repositories through the pkg role ---------------------------------------------

SOURCES = load_yaml(ANSIBLE / "component-sources.yml")
PKG_DEFAULTS = load_yaml(ROLES / "pkg/defaults/main.yml")


def repo_values(name: str, identity: dict[str, str], arch: str) -> dict[str, Any]:
    """The pkg role's facts of a repository for a release and an architecture."""
    look = task("Look up repository {{ pkg_repo_name }}", "repo.yml", "pkg")
    variables = {
        **PKG_DEFAULTS,
        "pkg_repo_name": name,
        "pinka_repositories": SOURCES["repositories"],
        "ansible_facts": {"architecture": arch},
    }
    facts = template_value(look["ansible.builtin.set_fact"], variables)
    key = task("Look up the key of {{ pkg_repo_name }}", "repo.yml", "pkg")
    variables = {**variables, **facts, "pinka_release_identity": identity}
    found = template_value(key["ansible.builtin.set_fact"], variables)
    return {**variables, **found}


EL9 = {"distro": "rhel", "major": "9", "codename": "", "opensuse_release": ""}


def dnf_repo(name: str, identity: dict[str, str], arch: str) -> dict[str, Any]:
    add = task("Add dnf repository {{ pkg_repo_name }}", "repo_rpm.yml", "pkg")
    variables = {**repo_values(name, identity, arch), "omit": "__omit__"}
    value = template_value(add["ansible.builtin.yum_repository"], variables)
    assert isinstance(value, dict)
    return {k: v for k, v in value.items() if v != "__omit__"}


def test_the_cuda_repository_and_epel_take_the_release_and_architecture() -> None:
    assert repo_values("nvidia-cuda-rhel", EL9, "x86_64")["pkg_repo_key_name"] == (
        "nvidia-cuda-rhel9"
    )
    assert repo_values("epel", {**EL9, "major": "10"}, "x86_64")["pkg_repo_key_name"] == "epel-10"
    cuda = dnf_repo("nvidia-cuda-rhel", EL9, "aarch64")
    # NVIDIA calls aarch64 sbsa; dnf takes only the driver's packages from it.
    assert cuda["baseurl"].endswith("/compute/cuda/repos/rhel9/sbsa")
    assert cuda["includepkgs"] == [p for p in EL["packages"] if p != "dkms"]
    assert cuda["gpgcheck"] is True
    assert "metalink" not in cuda
    epel = dnf_repo("epel", EL9, "x86_64")
    assert epel["metalink"] == (
        "https://mirrors.fedoraproject.org/metalink?repo=epel-9&arch=$basearch"
    )
    assert epel["includepkgs"] == ["dkms"]
    assert "baseurl" not in epel
    # NVIDIA's openSUSE repository: the lock tools check its repomd.xml
    # signature; zypper gets gpgcheck on and no automatic key import (its
    # check of the metadata follows the host's zypp.conf).
    assert SOURCES["repositories"]["nvidia-opensuse"]["repo_gpgcheck"] is True
    zypper = task("Add zypper repository {{ pkg_repo_name }}", "repo_rpm.yml", "pkg")
    options = zypper["community.general.zypper_repository"]
    assert (options["disable_gpg_check"], options["auto_import_keys"]) == (False, False)


def test_zypper_gets_no_metalink_and_no_package_list() -> None:
    refuse = task("Refuse a metalink or a package list for zypper", "repo.yml", "pkg")
    for name, manager, passes in (
        ("epel", "dnf", True),
        ("nvidia-cuda-rhel", "dnf", True),
        ("epel", "zypper", False),
        ("nvidia-cuda-rhel", "zypper", False),
        ("nvidia-opensuse", "zypper", True),
    ):
        variables = {
            "pkg_repo": SOURCES["repositories"][name],
            "pinka_pkg_manager": manager,
        }
        holds = all(evaluate(str(c), variables) for c in refuse["ansible.builtin.assert"]["that"])
        assert holds is passes, (name, manager)
