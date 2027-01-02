"""Tests for the filter plugin (ansible/filter_plugins/pinka.py)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest

import pinka
from ansible_testlib import (
    ANSIBLE,
    FIXTURES,
    ROLES,
    debian_codenames,
    evaluate,
    fixture_names,
    fixture_profile,
    load_yaml,
    template_value,
)
from pinka_gen import sources
from pinka_preflight import matrix
from pinka_preflight.detect.os_release import detect_os_release
from pinka_preflight.fs import FileSystem


def identity(name: str) -> dict[str, Any]:
    return pinka.release_identity(fixture_profile(name), debian_codenames())


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        (
            "ubuntu2404-baremetal-no-gpu",
            ("ubuntu", "24.04", "noble", "24", "ubuntu", "ubuntu-24.04", ""),
        ),
        ("debian13-baremetal", ("debian", "13", "trixie", "13", "debian", "debian-13", "")),
        # Derivatives use the parent's identity (UBUNTU_CODENAME), never their own codename.
        (
            "linuxmint22-baremetal",
            ("ubuntu", "24.04", "noble", "24", "ubuntu", "ubuntu-24.04", ""),
        ),
        (
            "fedora-selinux-enforcing-firewalld",
            ("fedora", "44", "", "44", "fedora", "fedora-44", ""),
        ),
        ("almalinux9-kvm-vm", ("almalinux", "9.6", "", "9", "rhel_like", "el-9", "")),
        ("oraclelinux9", ("ol", "9.6", "", "9", "rhel_like", "el-9", "")),
        # Rolling releases are not pinned: empty release key.
        (
            "opensuse-tumbleweed-baremetal",
            ("opensuse-tumbleweed", "20261001", "", "20261001", "opensuse", "", "tumbleweed"),
        ),
        ("arch-baremetal", ("arch", "", "", "", "arch", "", "")),
        ("manjaro-baremetal", ("manjaro", "", "", "", "arch", "", "")),
    ],
)
def test_release_identity_of_fixtures(fixture: str, expected: tuple[str, ...]) -> None:
    keys = (
        "distro",
        "release",
        "codename",
        "major",
        "source_group",
        "release_key",
        "opensuse_release",
    )
    assert identity(fixture) == dict(zip(keys, expected, strict=True))


def test_every_installable_fixture_has_an_identity() -> None:
    for name in fixture_names():
        profile = fixture_profile(name)
        if profile["outcome"] == "unsupported":
            continue  # bootstrap stops before Ansible (exit code 20)
        result = pinka.release_identity(profile, debian_codenames())
        assert result["source_group"] in set(pinka.SOURCE_GROUPS.values()), name


# os-release files of the support matrix's rules that no preflight fixture covers.
OS_RELEASES = {
    "ubuntu2204": 'ID=ubuntu\nID_LIKE=debian\nVERSION_ID="22.04"\nVERSION_CODENAME=jammy\n',
    "rocky10": 'ID=rocky\nID_LIKE="rhel centos fedora"\nVERSION_ID="10.0"\n',
    "rhel9": 'ID=rhel\nID_LIKE=fedora\nVERSION_ID="9.6"\n',
    "centos9": 'ID=centos\nID_LIKE="rhel fedora"\nVERSION_ID="9"\n',
    "leap156": 'ID=opensuse-leap\nID_LIKE="suse opensuse"\nVERSION_ID="15.6"\n',
    "leap16": 'ID=opensuse-leap\nID_LIKE="suse opensuse"\nVERSION_ID="16.0"\n',
    "sles15": 'ID=sles\nID_LIKE=suse\nVERSION_ID="15.7"\n',
    "debian-derivative": "ID=example\nID_LIKE=debian\nVERSION_ID=1\nDEBIAN_CODENAME=trixie\n",
    "suse-derivative": 'ID=example\nID_LIKE="suse opensuse"\nVERSION_ID=1\n',
}


def test_the_support_matrix_names_the_source_group_the_play_uses(tmp_path: Path) -> None:
    """Preflight judges whether bootstrap installs the NVIDIA driver by its OS rule's group."""
    compiled = matrix.load_matrix()
    roots = [FIXTURES / name for name in fixture_names()]
    for name, text in OS_RELEASES.items():
        (tmp_path / name / "etc").mkdir(parents=True)
        (tmp_path / name / "etc" / "os-release").write_text(text, encoding="utf-8")
        roots.append(tmp_path / name)
    covered = set()
    for root in roots:
        osr = detect_os_release(FileSystem(str(root)))
        rule = matrix.match_os(compiled, osr)
        if rule["tier"] == "unsupported":
            assert "source_group" not in rule, root.name
            continue
        _, parent = matrix.release_identity(rule, osr)
        assert osr is not None
        profile = {
            "family": rule["family"],
            "release_model": rule["release_model"],
            "os": {
                "id": osr.id,
                "version_id": osr.version_id,
                "codename": osr.version_codename,
                "parent_release": parent,
            },
        }
        try:
            play = pinka.release_identity(profile, debian_codenames())["source_group"]
        except pinka.PinkaFilterError:
            continue  # the play refuses the release (Devuan: no DEBIAN_CODENAME)
        assert rule["source_group"] == play, root.name
        covered.add(compiled["os"].index(rule))
    expected = {i for i, r in enumerate(compiled["os"]) if r["tier"] != "unsupported"}
    assert covered == expected  # a new rule needs a fixture or an os-release above


def _play_pinned(entry: dict[str, Any], release_key: str, lock: dict[str, Any]) -> bool:
    """The play's ``provider_baremetal_driver_pinned`` for a source entry and a release."""
    facts = {t["name"]: t for t in load_yaml(ROLES / "provider_baremetal/tasks/nvidia.yml")}[
        "Look up the NVIDIA driver source"
    ]["ansible.builtin.set_fact"]
    variables = {
        "pinka_release_key": release_key,
        "pinka_versions": {"packages": {"nvidia_driver": lock}},
        "provider_baremetal_driver": entry,
    }
    pinned = template_value(facts["provider_baremetal_driver_pinned"], variables)
    assert isinstance(pinned, bool), pinned
    return pinned


def _play_installs_the_driver(entry: dict[str, Any], pinned: bool | None = None) -> bool:
    """Whether provider_baremetal's nvidia.yml installs a driver of this source entry.

    For a GPU the pinned driver supports, without a driver, with
    ``install_nvidia_driver: auto`` and no consent to community repositories;
    ``pinned``: the lock has verified driver pins of the fixed release, None
    for a rolling release (the play's own fact decides).
    """
    if pinned is None:
        pinned = _play_pinned(entry, "", {})
    tasks = {t["name"]: t for t in load_yaml(ROLES / "provider_baremetal/tasks/nvidia.yml")}
    variables = {
        "host_profile": {"gpu": {"usable": False}},
        "provider_baremetal_driver_preexisting": False,
        "provider_baremetal_gpu_supported": True,
        "provider_baremetal_driver_pinned": pinned,
        "provider_baremetal_driver": entry,
        "install_nvidia_driver": "auto",
        "pinka_community_repos_allowed": False,
    }

    def holds(name: str) -> bool:
        return all(evaluate(str(c), variables) for c in tasks[name]["when"])

    stops = (
        "Stop when the driver must be installed by hand",
        "Stop when the driver source needs consent to a community repository",
    )
    return holds("Install the NVIDIA driver") and not any(holds(name) for name in stops)


def test_preflight_knows_where_the_play_installs_the_nvidia_driver() -> None:
    """The generator's rule equals nvidia.yml's own conditions, for every source group."""
    drivers = load_yaml(ANSIBLE / "component-sources.yml")["components"]["nvidia_driver"]
    for group in [*SOURCE_GROUP_NAMES, "default"]:
        entry = pinka.component_source({"nvidia_driver": drivers}, "nvidia_driver", group)
        assert sources.bootstrap_installs_nvidia_driver(drivers, group) == (
            _play_installs_the_driver(entry)
        ), group
    # Entries the data does not have today, each against the play, on a rolling
    # release: only where every package comes from one repository.
    split = {"source": "vendor_repo", "repo": "r", "packages": ["k", "u"], "distro_packages": ["k"]}
    for entry in (
        {"source": "distro", "packages": ["nvidia-driver"]},
        {"source": "distro", "packages": ["nvidia-driver"], "verify": "x"},
        {"source": "vendor_repo", "packages": []},
        {"source": "vendor_repo", "repo": "r", "packages": ["nvidia-driver"]},
        {"source": "community", "packages": ["akmod-nvidia"], "verify": "x"},
        split,
    ):
        assert sources.bootstrap_installs_nvidia_driver({"x": entry}, "x") == (
            _play_installs_the_driver(entry)
        ), entry
    assert not _play_installs_the_driver(split)
    assert _play_installs_the_driver(split, pinned=True)
    # On a fixed release, only where the lock has verified driver pins of each
    # release key the rule covers, as the play's provider_baremetal_driver_pinned.
    lock = {"x-1": {"nvidia-driver": "1-1"}, "x-2": "TODO(verify)", "x-3": {"d": "TODO(verify)"}}
    for entry in (
        {"source": "distro", "packages": ["nvidia-driver"]},
        {"source": "vendor_repo", "repo": "r", "packages": ["nvidia-driver"]},
        {"source": "distro", "packages": ["nvidia-driver"], "verify": "x"},
        {"source": "distro", "packages": []},
    ):
        for keys in (["x-1"], ["x-2"], ["x-3"], ["x-1", "x-2"], ["x-9"]):
            pinned = all(sources.driver_pinned(lock, k) for k in keys)
            assert sources.bootstrap_installs_nvidia_driver({"x": entry}, "x", keys, lock) == (
                _play_installs_the_driver(entry, pinned)
            ), (entry, keys)
    assert [sources.driver_pinned(lock, k) for k in ("x-1", "x-2", "x-3", "x-9")] == [
        True,
        False,
        False,
        False,
    ]
    # The play's fact: a rolling release (no release key) counts as pinned
    # unless the entry takes packages from the distribution beside a vendor's.
    one = {"source": "distro", "packages": ["nvidia-driver"]}
    for entry, release_key, expected in (
        (one, "", True),
        (split, "", False),
        (one, "x-1", True),
        (split, "x-1", True),
        (one, "x-2", False),
        (one, "x-9", False),
    ):
        assert _play_pinned(entry, release_key, lock) is expected, (entry, release_key)
    # A distribution the entry's list does not name (its own repositories were
    # not read) stops in the play and in preflight, on a release whose pins the
    # lock has; a rule matched by ID_LIKE names no distribution, so it stops too.
    listed = {"distros": ["leap", "tw"], "other_distros": "TODO(verify): not read"}
    marked = {"x": {**one, **listed}}
    for distros, expected in (
        (["sles"], False),
        (["derivative"], False),
        ([], False),
        (["leap", "sles"], False),
        (["leap"], True),
        (["leap", "tw"], True),
    ):
        for distro in distros or [""]:
            entry = pinka.component_source({"nvidia_driver": marked}, "nvidia_driver", "x", distro)
            assert _play_installs_the_driver(entry, pinned=True) is (distro in listed["distros"])
        assert (
            sources.bootstrap_installs_nvidia_driver(marked, "x", ["x-1"], lock, distros)
            is expected
        ), distros
    # A verified community source: the play installs it only with consent,
    # which preflight is not given, so the generator refuses it.
    community = {"source": "community", "packages": ["akmod-nvidia"]}
    assert not _play_installs_the_driver(community)
    with pytest.raises(ValueError, match="community repository"):
        sources.bootstrap_installs_nvidia_driver({"x": community}, "x")


SOURCE_GROUP_NAMES = sorted(set(pinka.SOURCE_GROUPS.values()))


def test_the_support_matrix_schema_knows_every_source_group() -> None:
    schema = json.loads((FIXTURES.parents[1] / "schema/support-matrix.schema.json").read_text())
    enum = schema["$defs"]["os_rule"]["properties"]["source_group"]["enum"]
    assert sorted(enum) == SOURCE_GROUP_NAMES


def test_release_identity_leap_and_rhel_keys() -> None:
    leap = {
        "family": "suse",
        "release_model": "fixed",
        "os": {"id": "opensuse-leap", "version_id": "15.6"},
    }
    rhel = {
        "family": "redhat",
        "release_model": "fixed",
        "os": {"id": "rhel", "version_id": "10.0"},
    }
    assert pinka.release_identity(leap, {})["release_key"] == "opensuse-leap-15.6"
    assert pinka.release_identity(rhel, {})["release_key"] == "el-10"


def test_release_identity_errors() -> None:
    with pytest.raises(pinka.PinkaFilterError, match="unsupported family"):
        pinka.release_identity({"family": "gentoo", "os": {"id": "gentoo"}}, {})
    unknown = {"family": "debian", "os": {"id": "debian", "codename": "sid"}}
    with pytest.raises(pinka.PinkaFilterError, match="unknown Debian-family release 'sid'"):
        pinka.release_identity(unknown, debian_codenames())


MATRIX = {
    "docker": {
        "default": {"source": "distro", "packages": ["docker"]},
        "ubuntu": {"source": "vendor_repo", "repo": "docker-deb", "packages": ["docker-ce"]},
    }
}


def test_component_source() -> None:
    assert pinka.component_source(MATRIX, "docker", "ubuntu")["repo"] == "docker-deb"
    assert pinka.component_source(MATRIX, "docker", "arch") == {
        "source": "distro",
        "packages": ["docker"],
    }
    with pytest.raises(pinka.PinkaFilterError, match="unknown component"):
        pinka.component_source(MATRIX, "podman", "arch")


def test_a_distribution_whose_repositories_were_not_read_takes_its_verify_text() -> None:
    entry = {
        "source": "distro",
        "packages": ["incus"],
        "distros": ["opensuse-leap", "opensuse-tumbleweed"],
        "other_distros": "TODO(verify): no",
    }
    matrix = {"incus": {"opensuse": entry}}
    for distro in ("sles", "a-derivative", ""):
        assert pinka.component_source(matrix, "incus", "opensuse", distro) == {
            "source": "distro",
            "packages": ["incus"],
            "verify": "TODO(verify): no",
        }, distro
    for distro in ("opensuse-leap", "opensuse-tumbleweed"):
        assert pinka.component_source(matrix, "incus", "opensuse", distro) == {
            "source": "distro",
            "packages": ["incus"],
        }
    # An entry's own verify stays.
    both = {"incus": {"opensuse": {**entry, "verify": "TODO(verify): all"}}}
    assert pinka.component_source(both, "incus", "opensuse", "sles")["verify"] == (
        "TODO(verify): all"
    )
    # The data: on SLES and any other derivative of the openSUSE group the
    # components from the distribution's repositories stop, the vendor
    # repositories keep Leap's pins; on the RHEL group the driver is verified
    # only on RHEL and its rebuilds (Oracle Linux's UEK is not covered).
    data = load_yaml(ANSIBLE / "component-sources.yml")["components"]

    def unverified(group: str, distro: str) -> set[str]:
        return {n for n in data if "verify" in pinka.component_source(data, n, group, distro)}

    leap = unverified("opensuse", "opensuse-leap")
    assert unverified("opensuse", "opensuse-tumbleweed") == leap
    for distro in ("sles", "a-suse-derivative"):
        assert unverified("opensuse", distro) - leap == {"docker", "incus", "nvidia_driver"}
    el = unverified("rhel_like", "rhel")
    for distro in ("almalinux", "rocky", "centos"):
        assert unverified("rhel_like", distro) == el
    for distro in ("ol", "a-rhel-derivative"):
        assert unverified("rhel_like", distro) - el == {"nvidia_driver"}


LOCK = {
    "docker": {"ubuntu-24.04": {"docker-ce": "5:29.0.0-1"}, "el-9": "TODO(verify)"},
    "tailscale": {"ubuntu-24.04": {"tailscale": "TODO(verify)"}},
    "incus": {
        "ubuntu-24.04": {
            "incus": {"x86_64": "1:6.0.7-u-1755", "aarch64": "1:6.0.7-u-1834"},
            "incus-client": "1:6.0.7-u",
        },
        "debian-13": {"incus": {"x86_64": "1:6.0.7-d-1800", "aarch64": "TODO(verify)"}},
        "ubuntu-22.04": {"incus": {"x86_64": "1:6.0.7-j-1755"}},
    },
}


def test_lock_packages() -> None:
    assert pinka.lock_packages(LOCK, "docker", "ubuntu-24.04", "x86_64") == {
        "docker-ce": "5:29.0.0-1"
    }
    # One version serves every architecture.
    assert pinka.lock_packages(LOCK, "docker", "ubuntu-24.04", "aarch64") == {
        "docker-ce": "5:29.0.0-1"
    }
    assert pinka.lock_packages(LOCK, "docker", "", "x86_64") == {}  # rolling


@pytest.mark.parametrize(
    ("arch", "incus"), [("x86_64", "1:6.0.7-u-1755"), ("aarch64", "1:6.0.7-u-1834")]
)
def test_lock_packages_picks_the_hosts_architecture(arch: str, incus: str) -> None:
    assert pinka.lock_packages(LOCK, "incus", "ubuntu-24.04", arch) == {
        "incus": incus,
        "incus-client": "1:6.0.7-u",
    }


def test_lock_packages_refuses_an_architecture_without_a_version() -> None:
    with pytest.raises(
        pinka.PinkaFilterError, match="for aarch64, x86_64 only, not for this host's riscv64"
    ):
        pinka.lock_packages(LOCK, "incus", "ubuntu-24.04", "riscv64")
    with pytest.raises(pinka.PinkaFilterError, match=r"incus of incus on ubuntu-22\.04 for x86_64"):
        pinka.lock_packages(LOCK, "incus", "ubuntu-22.04", "aarch64")
    # The architecture's version is what counts.
    assert pinka.lock_packages(LOCK, "incus", "debian-13", "x86_64") == {"incus": "1:6.0.7-d-1800"}
    with pytest.raises(pinka.PinkaFilterError, match="no verified pins for incus on debian-13"):
        pinka.lock_packages(LOCK, "incus", "debian-13", "aarch64")


def test_every_role_passes_the_hosts_architecture_to_lock_packages() -> None:
    calls = [
        (path.relative_to(ANSIBLE), call)
        for path in sorted((ANSIBLE / "roles").rglob("*"))
        if path.suffix in (".yml", ".md")
        for call in path.read_text(encoding="utf-8").split("pinka_lock_packages(")[1:]
    ]
    assert len(calls) >= 7  # docker, incus, tailscale, the toolkit, the driver (2), pkg's README
    for path, call in calls:
        arguments = call.split(")", 1)[0].split(", ")
        assert arguments[1:] == ["pinka_release_key", "ansible_facts['architecture']"], path


@pytest.mark.parametrize(
    ("component", "key"),
    [
        ("docker", "el-9"),
        ("docker", "debian-13"),
        ("tailscale", "ubuntu-24.04"),
        ("incus", "el-9"),
        ("nvidia_driver", "ubuntu-24.04"),  # a component the lock lacks
    ],
)
def test_lock_packages_refuses_unverified_pins(component: str, key: str) -> None:
    with pytest.raises(pinka.PinkaFilterError, match="no verified pins"):
        pinka.lock_packages(LOCK, component, key, "x86_64")


@pytest.mark.parametrize(
    ("manager", "expected"),
    [
        ("apt", ["docker-ce=5:29.0.0-1", "plain"]),
        ("dnf", ["docker-ce-5:29.0.0-1", "plain"]),
        ("zypper", ["docker-ce=29.0.0-1", "plain"]),
        ("pacman", ["docker-ce", "plain"]),
    ],
)
def test_package_specs(manager: str, expected: list[str]) -> None:
    versions = {"docker-ce": "5:29.0.0-1"}
    assert pinka.package_specs(["docker-ce", "plain"], versions, manager) == expected


def test_package_specs_unknown_manager() -> None:
    with pytest.raises(pinka.PinkaFilterError, match="unknown package manager"):
        pinka.package_specs(["x"], {}, "apk")


def test_repo_url() -> None:
    ident = {"distro": "ubuntu", "codename": "noble", "major": "24"}
    assert (
        pinka.repo_url("https://example.com/{distro}/{codename}", ident)
        == "https://example.com/ubuntu/noble"
    )
    assert pinka.repo_url("https://example.com/{deb_arch}", ident, {"deb_arch": "arm64"}).endswith(
        "/arm64"
    )
    assert (
        pinka.repo_url("https://example.com/{major}/$basearch", ident)
        == "https://example.com/24/$basearch"
    )
    with pytest.raises(pinka.PinkaFilterError, match="no value for placeholder"):
        pinka.repo_url("https://example.com/{deb_arch}", ident)


def test_a_suse_derivative_takes_the_leap_release_of_its_parent() -> None:
    profile = {
        "family": "suse",
        "release_model": "fixed",
        "os": {"id": "examplesuse", "version_id": "3.1", "parent_release": "15.6"},
    }
    ident = pinka.release_identity(profile, {})
    assert (ident["source_group"], ident["opensuse_release"]) == ("opensuse", "leap/15.6")
    # Outside the opensuse group the placeholder is empty.
    assert identity("almalinux9-kvm-vm")["opensuse_release"] == ""


@pytest.mark.parametrize(
    ("os_id", "version", "model", "expected"),
    [
        ("opensuse-leap", "15.6", "fixed", "leap/15.6"),
        ("opensuse-leap", "16.0", "fixed", "leap/16.0"),
        # SLES uses the Leap repository of its version, as Tailscale's installer does.
        ("sles", "15.6", "fixed", "leap/15.6"),
        ("opensuse-tumbleweed", "20261001", "rolling", "tumbleweed"),
    ],
)
def test_opensuse_release_fills_the_repository_url(
    os_id: str, version: str, model: str, expected: str
) -> None:
    profile = {"family": "suse", "release_model": model, "os": {"id": os_id, "version_id": version}}
    ident = pinka.release_identity(profile, {})
    assert ident["opensuse_release"] == expected
    assert (
        pinka.repo_url("https://example.com/opensuse/{opensuse_release}/$basearch", ident)
        == f"https://example.com/opensuse/{expected}/$basearch"
    )


def test_apt_pin_block() -> None:
    block = pinka.apt_pin_block({"b": "2", "a": "1:1.0"})
    assert block == (
        "Package: a\nPin: version 1:1.0\nPin-Priority: 1001\n\n"
        "Package: b\nPin: version 2\nPin-Priority: 1001"
    )
    assert pinka.apt_pin_block({}) == ""


PRIMARY = "0123456789ABCDEF0123456789ABCDEF01234567"
SUBKEY = "FEDCBA9876543210FEDCBA9876543210FEDCBA98"
COLONS = "\n".join(
    [
        "pub:-:255:22:89ABCDEF01234567:1700000000:::-:::scSC::::::23::0:",
        f"fpr:::::::::{PRIMARY.lower()}:",
        "uid:-::::1700000000::0000::Example Signing Key <signing@example.com>::::::::::0:",
        "sub:-:255:18:FEDCBA98FEDCBA98:1700000000::::::e::::::23:",
        f"fpr:::::::::{SUBKEY}:",
        "pub:-:4096:1:0000000000000000:1700000000:::-:::scSC::::::23::0:",
        f"fpr:::::::::{SUBKEY}:",
    ]
)


def test_fingerprints_returns_primary_keys_only() -> None:
    assert pinka.fingerprint_from_colons(COLONS) == [PRIMARY, SUBKEY]
    assert pinka.fingerprint_from_colons("") == []


def test_filters_are_registered_with_ansible() -> None:
    names = set(pinka.FilterModule().filters())
    assert names == {
        "pinka_release_identity",
        "pinka_component_source",
        "pinka_kernel_devel",
        "pinka_rpm_version_compare",
        "pinka_lock_packages",
        "pinka_driver_supports_gpu",
        "pinka_lock_pinned",
        "pinka_package_specs",
        "pinka_repo_url",
        "pinka_apt_pin_block",
        "pinka_fingerprints",
        "pinka_scram_verifier",
        "pinka_scram_matches",
        "pinka_config_hashes",
        "pinka_image_by_alias",
        "pinka_image_build_order",
        "pinka_golden_image_problems",
        "pinka_golden_record_problems",
        "pinka_golden_image_drift",
        "pinka_golden_image_drifts",
        "pinka_golden_drift_report",
        "pinka_dpkg_packages",
        "pinka_owed",
        "pinka_to_toml",
        "pinka_socket_specs",
        "pinka_unit_hardening",
        "pinka_cpuset_cpus",
        "pinka_size_mib",
        "pinka_size_bytes",
        "pinka_vault_keys",
        "pinka_researcher_memberships",
        "pinka_account_ids",
        "pinka_fresh_ids",
        "pinka_kept_root_ids",
        "pinka_removed_record_problems",
        "pinka_key_entries",
        "pinka_new_memberships",
        "pinka_component_packages",
        "pinka_component_repos",
        "pinka_settings_before",
        "pinka_incus_described",
        "pinka_incus_new_objects",
        "pinka_incus_preexisting_networks",
        "pinka_incus_config_before",
        "pinka_subnet",
        "pinka_listener_rules",
        "pinka_install_path",
        "pinka_tailnet_logins",
        "pinka_tailnet_peers",
        "pinka_parents",
        "pinka_unreached_handlers",
    }
    profile = fixture_profile("debian13-baremetal")
    result = evaluate("p | pinka_release_identity(c)", {"p": profile, "c": debian_codenames()})
    assert result["release_key"] == "debian-13"


def test_image_by_alias() -> None:
    images: list[dict[str, Any]] = [
        {"fingerprint": "a", "aliases": None},
        {"fingerprint": "b", "aliases": []},
        {"fingerprint": "c", "aliases": [{"name": "web/1.0.0"}, {"name": "base/1.0.0"}]},
    ]
    assert pinka.image_by_alias(images, "base/1.0.0")["fingerprint"] == "c"
    assert pinka.image_by_alias(images, "base/2.0.0") == {}
    assert pinka.image_by_alias(None, "base/1.0.0") == {}


# RFC 7677 section 3 exchange (user "user", password "pencil"); StoredKey and
# ServerKey as derived by the scramp project's test suite.
RFC7677_SALT = "W22ZaJ0SNY7soEsUEjb6gQ=="
RFC7677_SECRET = (
    "SCRAM-SHA-256$4096:W22ZaJ0SNY7soEsUEjb6gQ=="  # noqa: S105 - published test vector
    "$WG5d8oPm3OtcPnkdi4Uo7BkeZkBFzpcXkuLmtbsT4qY=:wfPLwcE6nTWhTAmQ7tl2KeoiWGPlZqQxSrmfPwDl2dU="
)
RFC7677_AUTH_MESSAGE = (
    b"n=user,r=rOprNGfwEbeRWgbNEkqO,"
    b"r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096,"
    b"c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0"
)
RFC7677_PROOF = "dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ="
RFC7677_SERVER_SIGNATURE = "6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="


def test_scram_verifier_matches_rfc7677() -> None:
    secret = pinka.scram_verifier("pencil", RFC7677_SALT)
    assert secret == RFC7677_SECRET
    stored, server = (base64.b64decode(k) for k in secret.rsplit("$", 1)[1].split(":"))
    # The client proof of the RFC's exchange verifies against StoredKey, and
    # ServerKey produces the RFC's server signature.
    signature = hmac.new(stored, RFC7677_AUTH_MESSAGE, "sha256").digest()
    client_key = bytes(
        a ^ b for a, b in zip(base64.b64decode(RFC7677_PROOF), signature, strict=True)
    )
    assert hashlib.sha256(client_key).digest() == stored
    server_signature = hmac.new(server, RFC7677_AUTH_MESSAGE, "sha256").digest()
    assert base64.b64encode(server_signature).decode() == RFC7677_SERVER_SIGNATURE


def test_scram_verifier_draws_a_salt() -> None:
    first, second = pinka.scram_verifier("pencil"), pinka.scram_verifier("pencil")
    assert first != second
    assert pinka.scram_matches("pencil", first)
    assert len(base64.b64decode(first.split(":")[1].split("$")[0])) == 16


@pytest.mark.parametrize(
    ("password", "secret", "expected"),
    [
        ("pencil", RFC7677_SECRET, True),
        ("pencil2", RFC7677_SECRET, False),
        ("pencil", None, False),
        ("pencil", "", False),
        ("pencil", "md5" + "0" * 32, False),
        ("pencil", RFC7677_SECRET.replace("4096", "4097"), False),
        ("pencil", "SCRAM-SHA-256$4096:%%%$a:b", False),
    ],
)
def test_scram_matches(password: str, secret: str | None, expected: bool) -> None:
    assert pinka.scram_matches(password, secret) is expected


@pytest.mark.parametrize("password", ["", "pässword", "tab\there"])
def test_scram_rejects_passwords_postgres_would_normalize(password: str) -> None:
    with pytest.raises(pinka.PinkaFilterError, match="printable ASCII"):
        pinka.scram_verifier(password, RFC7677_SALT)
    with pytest.raises(pinka.PinkaFilterError, match="printable ASCII"):
        pinka.scram_matches(password, None)


def test_scram_rejects_a_bad_salt() -> None:
    with pytest.raises(pinka.PinkaFilterError, match="not base64"):
        pinka.scram_verifier("pencil", "not base64!")


def test_config_hashes_per_directory() -> None:
    root = "/srv/pinka/services/core/config"
    files = [
        {"path": f"{root}/postgres/postgresql.conf", "checksum": "a"},
        {"path": f"{root}/postgres/pg_hba.conf", "checksum": "b"},
        {"path": f"{root}/opa/authz.rego", "checksum": "c"},
        {"path": f"{root}/otel-agent/x/y.yaml", "checksum": "d"},
    ]
    hashes = pinka.config_hashes(files, root + "/")
    assert sorted(hashes) == ["OPA_CONFIG_HASH", "OTEL_AGENT_CONFIG_HASH", "POSTGRES_CONFIG_HASH"]
    assert hashes == pinka.config_hashes(list(reversed(files)), root)  # order does not matter
    changed = pinka.config_hashes([{**files[0], "checksum": "z"}, *files[1:]], root)
    assert changed["POSTGRES_CONFIG_HASH"] != hashes["POSTGRES_CONFIG_HASH"]
    assert changed["OPA_CONFIG_HASH"] == hashes["OPA_CONFIG_HASH"]
    assert pinka.config_hashes([], root) == {}


@pytest.mark.parametrize("path", ["/srv/pinka/services/core/config/top.conf", "/elsewhere/a/b"])
def test_config_hashes_rejects_files_outside_directories(path: str) -> None:
    with pytest.raises(pinka.PinkaFilterError, match="not in a directory"):
        pinka.config_hashes([{"path": path, "checksum": "a"}], "/srv/pinka/services/core/config")


def test_cpuset_cpus() -> None:
    assert pinka.cpuset_cpus("") == []
    assert pinka.cpuset_cpus(None) == []
    assert pinka.cpuset_cpus("0-5") == [0, 1, 2, 3, 4, 5]
    assert pinka.cpuset_cpus("6-7,3,6") == [3, 6, 7]
    assert pinka.cpuset_cpus(" 1 , 2 ") == [1, 2]
    for bad in ("a-b", "5-3", "1,,2", "-1", "1-"):
        with pytest.raises(pinka.PinkaFilterError):
            pinka.cpuset_cpus(bad)


def test_size_bytes() -> None:
    # Exactly as Incus reads them, rounded down: never more than Incus enforces.
    assert pinka.size_bytes("1GiB") == 2**30
    assert pinka.size_bytes("50GB") == 50 * 10**9
    assert pinka.size_bytes("3500MB") == 3500 * 10**6
    assert pinka.size_bytes("1.5GiB") == 3 * 2**29
    assert pinka.size_bytes("0.0000000001KB") == 0
    assert pinka.size_bytes("40000000001B") == 40000000001
    assert pinka.size_bytes(12345) == 12345
    for bad in ("", "1 GiB", "GiB", "1XB", "-1GiB"):
        with pytest.raises(pinka.PinkaFilterError):
            pinka.size_bytes(bad)


def test_size_mib() -> None:
    # Incus sizes (KB-TB decimal, KiB-TiB binary) and Docker's (k-t binary), rounded up.
    assert pinka.size_mib("1GiB") == 1024
    assert pinka.size_mib("512MiB") == 512
    assert pinka.size_mib("2GB") == 1908  # 2e9 bytes
    assert pinka.size_mib("24G") == 24 * 1024
    assert pinka.size_mib("512m") == 512
    assert pinka.size_mib(1) == 1
    assert pinka.size_mib(2**20) == 1
    for bad in ("", "1 GiB", "GiB", "1Gi", "1XB", "-1GiB"):
        with pytest.raises(pinka.PinkaFilterError):
            pinka.size_mib(bad)


def test_account_ids_by_their_keys() -> None:
    passwd = {"pinka-postgres": ["x", "981", "975", "", "/", ""], "short": ["x"]}
    accounts = {"POSTGRES": "pinka-postgres", "OPA": "pinka-opa", "SHORT": "short"}
    assert pinka.account_ids(accounts, passwd) == {
        "POSTGRES": {"uid": "981", "gid": "975"},
        "OPA": {"uid": "", "gid": ""},  # not created yet (check mode)
        "SHORT": {"uid": "", "gid": ""},
    }
    assert evaluate("a | pinka_account_ids(p)", {"a": {"K": "pinka-postgres"}, "p": passwd}) == {
        "K": {"uid": "981", "gid": "975"}
    }


def test_memberships_and_keys_of_pre_existing_accounts() -> None:
    # pinka records what it adds to an account it did not create.
    researchers: list[dict[str, Any]] = [
        {"name": "researcher1", "admin": True},
        {"name": "researcher2", "admin": False},
        {"name": "researcher3"},
    ]
    assert pinka.researcher_memberships(researchers, ["researcher1", "researcher3"]) == [
        {"user": "researcher1", "group": "pinka"},
        {"user": "researcher1", "group": "pinka-admin"},
        {"user": "researcher3", "group": "pinka"},
    ]
    assert pinka.researcher_memberships(researchers, []) == []
    lines = [
        "# a comment",
        "ssh-ed25519 AAAAC3Nz example-key-1",
        "",
        "  ssh-ed25519 AAAAC3Nz example-key-2  ",
    ]
    text = "\n".join(lines) + "\n"
    assert pinka.key_entries(text, "researcher1") == [
        {"user": "researcher1", "key": "ssh-ed25519 AAAAC3Nz example-key-1"},
        {"user": "researcher1", "key": "ssh-ed25519 AAAAC3Nz example-key-2"},
    ]


def test_subnets_of_the_docker_pool() -> None:
    pools = [{"base": "172.30.0.0/16", "size": 24}]
    assert pinka.subnet(pools, 0) == "172.30.0.0/24"
    assert pinka.subnet(pools, 3) == "172.30.3.0/24"
    with pytest.raises(ValueError, match="no subnet 256"):
        pinka.subnet(pools, 256)


def test_the_driver_is_installed_only_for_a_supported_gpu() -> None:
    # The release's pinned driver must
    # support the GPU with its open kernel module.
    packages = {
        "nvidia_driver": {
            "ubuntu-24.04": {"nvidia-driver-580-open": "580.178.04-0ubuntu0.24.04.1"},
            "debian-13": "TODO(verify)",
        }
    }
    supports = pinka.driver_supports_gpu
    assert supports(packages, "ubuntu-24.04", ["580.178.04"])
    assert not supports(packages, "ubuntu-24.04", [])  # Kepler, Pascal
    assert not supports(packages, "ubuntu-24.04", ["590.1.2"])  # another release's list
    # No verified pin (or a rolling release): any pinned release's list counts.
    assert supports(packages, "debian-13", ["580.178.04"])
    assert not supports(packages, "debian-13", [])
    assert supports(packages, "", ["580.178.04"])
    assert not supports(packages, "", [])


def test_a_release_is_pinned_only_with_verified_pins() -> None:
    packages = {
        "nvidia_driver": {
            "ubuntu-24.04": {"nvidia-driver-580-open": "580.178.04-0ubuntu0.24.04.1"},
            "el-9": {"dkms": "3.4.4-1.el9", "kmod-nvidia-open-dkms": "TODO(verify)"},
            "opensuse-leap-15.6": "TODO(verify)",
            "el-10": {},
        }
    }
    pinned = pinka.lock_pinned
    assert pinned(packages, "nvidia_driver", "ubuntu-24.04")
    assert not pinned(packages, "nvidia_driver", "el-9")  # one package left unverified
    assert not pinned(packages, "nvidia_driver", "opensuse-leap-15.6")
    assert not pinned(packages, "nvidia_driver", "el-10")  # no package at all
    assert not pinned(packages, "nvidia_driver", "sles-15")  # not in the lock
    assert not pinned(packages, "nvidia_driver", "")  # rolling: never pinned
    assert not pinned(packages, "incus", "ubuntu-24.04")  # another component


# --- pre-existing access ----------------------------

ANY_V4 = "0.0.0.0"  # noqa: S104 - a recorded listening address, nothing binds
ACCESS = {
    "host": "shared",
    "session": {"via": "ssh", "address": "192.0.2.10", "port": 22, "user": "owner1"},
    "listeners": [
        {"proto": "tcp", "address": ANY_V4, "port": 22, "process": "sshd", "admitted": False},
        {"proto": "tcp", "address": "::", "port": 22, "process": "sshd", "admitted": False},
        {"proto": "tcp", "address": "192.0.2.10", "port": 8080, "admitted": False},
        {"proto": "udp", "address": "2001:db8::10", "port": 5353, "admitted": False},
        {"proto": "udp", "address": ANY_V4, "port": 68, "admitted": True},
        {"proto": "tcp", "address": ANY_V4, "port": 9000, "process": "docker-proxy"},
    ],
}


def test_a_shared_host_keeps_what_was_reachable_unless_closed() -> None:
    rules = pinka.listener_rules(ACCESS, [])
    assert rules["closed"] == rules["held"] == []
    assert rules["kept"] == [
        {"name": "tcp/22", "proto": "tcp", "port": 22, "address": None, "family": None},
        {"name": "tcp/8080", "proto": "tcp", "port": 8080, "address": "192.0.2.10", "family": "ip"},
        {
            "name": "udp/5353",
            "proto": "udp",
            "port": 5353,
            "address": "2001:db8::10",
            "family": "ip6",
        },
        {"name": "tcp/9000", "proto": "tcp", "port": 9000, "address": None, "family": None},
    ]
    closed = pinka.listener_rules(ACCESS, ["tcp/8080", "udp/5353"])
    assert [r["name"] for r in closed["kept"]] == ["tcp/22", "tcp/9000"]
    assert [r["name"] for r in closed["closed"]] == ["tcp/8080", "udp/5353"]


def test_the_listener_of_the_install_path_closes_only_with_the_path() -> None:
    # SSH on every address serves the install's path to 192.0.2.10:22: held
    # open while the path is open, closed with it once the safeguard held.
    held = pinka.listener_rules(ACCESS, ["tcp/22"])
    assert [r["name"] for r in held["kept"]] == ["tcp/22", "tcp/8080", "udp/5353", "tcp/9000"]
    assert (held["closed"], held["held"]) == ([], ["tcp/22"])
    after = pinka.listener_rules(ACCESS, ["tcp/22"], ["install_path"])
    assert [r["name"] for r in after["closed"]] == ["tcp/22"]
    assert after["held"] == []
    # A listener on another address does not serve the path.
    other = {**ACCESS, "listeners": [{"proto": "tcp", "address": "192.0.2.11", "port": 22}]}
    assert [r["name"] for r in pinka.listener_rules(other, ["tcp/22"])["closed"]] == ["tcp/22"]


def test_a_dedicated_host_keeps_and_closes_nothing() -> None:
    empty: dict[str, list[Any]] = {"kept": [], "closed": [], "held": []}
    assert pinka.listener_rules({**ACCESS, "host": "dedicated"}, ["tcp/8080"]) == empty
    assert pinka.listener_rules({}, []) == empty


@pytest.mark.parametrize(
    ("close", "message"),
    [
        (["8080"], "is not tcp/PORT"),
        (["tcp/9999"], "is not a listener preflight recorded"),
        (["tcp/9000"], "a port Docker publishes for a container"),
    ],
)
def test_a_close_entry_must_name_a_recorded_listener(close: list[str], message: str) -> None:
    with pytest.raises(pinka.PinkaFilterError, match=message):
        pinka.listener_rules(ACCESS, close)


def test_the_install_path_is_an_ssh_session_from_outside_the_tailnet() -> None:
    assert pinka.install_path(ACCESS, []) == {
        "address": "192.0.2.10",
        "port": 22,
        "family": "ip",
        "user": "owner1",
        "closed": False,
    }
    assert pinka.install_path(ACCESS, ["install_path"])["closed"] is True  # type: ignore[index]
    tailnet = {"session": {"via": "ssh", "address": "100.101.2.3", "port": 22, "tailnet": True}}
    assert pinka.install_path(tailnet, []) is None
    assert pinka.install_path({"session": {"via": "console"}}, []) is None
    assert pinka.install_path({}, []) is None


def journal_entry(message: str, uid: str = "0", comm: str = "sshd") -> str:
    """One line of ``journalctl --output=json`` with journald's trusted fields."""
    return json.dumps(
        {"MESSAGE": message, "_UID": uid, "_COMM": comm, "_SYSTEMD_UNIT": "ssh.service"}
    )


TAILNET_STATUS = json.dumps(
    {
        "Self": {"TailscaleIPs": ["100.101.2.1", "fd7a:115c:a1e0::1"]},
        "Peer": {
            "nodekey:a": {"TailscaleIPs": ["100.101.2.3", "fd7a:115c:a1e0::3"]},
            "nodekey:b": {"TailscaleIPs": ["100.101.2.4"]},
        },
    }
)


def test_the_tailnet_peers_are_the_other_nodes() -> None:
    assert pinka.tailnet_peers(TAILNET_STATUS) == [
        "100.101.2.3",
        "100.101.2.4",
        "fd7a:115c:a1e0::3",
    ]
    for broken in ("", "not json", "[]", '{"Peer": null}'):
        assert pinka.tailnet_peers(broken) == []


def test_only_researchers_key_logins_over_the_tailnet_count() -> None:
    peers = pinka.tailnet_peers(TAILNET_STATUS)
    key = "Accepted publickey for {user} from {address} port 51234 ssh2: ED25519 SHA256:x"
    good = journal_entry(key.format(user="researcher1", address="100.101.2.3"))
    v6 = journal_entry(
        key.format(user="researcher2", address="fd7a:115c:a1e0::3"), comm="sshd-session"
    )
    names = ["researcher1", "researcher2", "owner1"]
    assert pinka.tailnet_logins("\n".join([good, v6]), names, peers) == [
        {"user": "researcher1", "address": "100.101.2.3"},
        {"user": "researcher2", "address": "fd7a:115c:a1e0::3"},
    ]
    not_counted = {
        "a login without a key": journal_entry(
            "Accepted password for researcher1 from 100.101.2.3 port 2 ssh2"
        ),
        "a key that needs a second factor": journal_entry(
            "Partial publickey for researcher1 from 100.101.2.3 port 3 ssh2: ED25519 SHA256:x"
        ),
        "a failed key": journal_entry(
            "Failed publickey for researcher1 from 100.101.2.3 port 4 ssh2: ED25519 SHA256:x"
        ),
        "an account that is not a researcher": journal_entry(
            key.format(user="intruder", address="100.101.2.3")
        ),
        "a LAN address in the tailnet's range (carrier-grade NAT)": journal_entry(
            key.format(user="researcher1", address="100.64.7.9")
        ),
        "the host's own tailnet address (a login over loopback)": journal_entry(
            key.format(user="researcher1", address="100.101.2.1")
        ),
        "a peer outside the tailnet's range": journal_entry(
            key.format(user="researcher1", address="192.0.2.50")
        ),
        "a line an account logged, not root": journal_entry(
            key.format(user="researcher1", address="100.101.2.3"), uid="1001"
        ),
        "a line another program of root logged": journal_entry(
            key.format(user="researcher1", address="100.101.2.3"), comm="logger"
        ),
        "sshd's message quoted in another": journal_entry(
            "error: x " + key.format(user="researcher1", address="100.101.2.3")
        ),
        "text instead of JSON": key.format(user="researcher1", address="100.101.2.3"),
    }
    for case, line in not_counted.items():
        assert pinka.tailnet_logins(line, names, peers) == [], case
    # Without the tailnet's peers (tailscale status failed) nothing counts.
    assert pinka.tailnet_logins(good, names, []) == []
    assert pinka.tailnet_logins("", names, peers) == []


def test_new_memberships_leave_out_the_members_already_there() -> None:
    assert pinka.new_memberships(["researcher1", "researcher2"], "incus", ["researcher2"]) == [
        {"user": "researcher1", "group": "incus"}
    ]
    assert pinka.new_memberships([], "incus", []) == []


def test_settings_before_are_the_values_pinka_changes() -> None:
    # Uninstall sets these back.
    lines = [
        "timezone=Europe/Example",
        "sysctl:net.ipv4.ip_forward=0",
        "sysctl:fs.inotify.max_user_watches=1048576",
        "sysctl:fs.inotify.max_user_instances=",
        "unrelated=1",
        "no separator",
    ]
    wanted = {
        "timezone": "UTC",
        "sysctl:net.ipv4.ip_forward": 1,
        "sysctl:fs.inotify.max_user_watches": 1048576,
        "sysctl:fs.inotify.max_user_instances": 8192,
    }
    assert pinka.settings_before(lines, wanted) == {
        "timezone": "Europe/Example",
        "sysctl:net.ipv4.ip_forward": "0",
    }
    # A second run finds pinka's values: nothing to note.
    assert pinka.settings_before(["timezone=UTC", "sysctl:net.ipv4.ip_forward=1"], wanted) == {}


def test_incus_new_objects_are_those_missing_from_an_adopted_incus() -> None:
    found = {
        "storage-pools": json.dumps(["/1.0/storage-pools/default"]),
        "networks": json.dumps(["/1.0/networks/incusbr0", "/1.0/networks/incusbr-1000"]),
        "network-acls": "",
        "projects": json.dumps(["/1.0/projects/default", "/1.0/projects/user-1000"]),
        "certificates": json.dumps([{"name": "owner-laptop"}]),
        "profiles:user-1000": json.dumps(["/1.0/profiles/default?project=user-1000"]),
        "profiles:main": "",
    }
    desired = {
        "pool": "pool0",
        "networks": ["pinka-build0", "incusbr-1000"],
        "acls": ["pinka-run-default"],
        "projects": ["main", "user-1000"],
        "profiles": [
            {"project": "main", "name": "target-container", "config": {}},
            {"project": "user-1000", "name": "default"},
        ],
        "certificates": ["pinka-metrics"],
    }
    # The personal project and its network existed (incus-user made them):
    # they stay the host's.
    assert pinka.incus_new_objects(found, desired) == [
        "acl:pinka-run-default",
        "certificate:pinka-metrics",
        "network:pinka-build0",
        "pool:pool0",
        "profile:main/target-container",
        "project:main",
    ]
    # Every managed network there when pinka adopts the Incus is the host's
    # (incus-user's personal network included); the host's own interfaces,
    # listed unmanaged, are not networks of Incus. The listing is recursive.
    listing = [
        {"name": "incusbr0", "managed": True},
        {"name": "incusbr-1000", "managed": True},
        {"name": "eth0", "managed": False},
        {"name": "lo", "managed": False},
    ]
    networks = {**found, "networks": json.dumps(listing)}
    assert pinka.incus_preexisting_networks(networks) == ["incusbr-1000", "incusbr0"]
    # incus_new_objects reads the recursive listing too.
    assert "network:incusbr-1000" not in pinka.incus_new_objects(networks, desired)
    # A failed listing records nothing, rather than an empty list that stays.
    # A listing of URLs (not recursive) cannot tell managed networks apart.
    urls = json.dumps(["/1.0/networks/incusbr0"])
    for broken in ("", "not json", json.dumps({"a": 1}), urls):
        with pytest.raises(pinka.PinkaFilterError, match="could not be listed"):
            pinka.incus_preexisting_networks({**found, "networks": broken})


def test_incus_config_before_notes_what_pinka_changes() -> None:
    server = json.dumps({"config": {"core.https_address": "192.0.2.10:8443"}})
    wanted = {"core.https_address": "127.0.0.1:8443"}
    assert pinka.incus_config_before(server, wanted) == {
        "incus:config:core.https_address": "192.0.2.10:8443"
    }
    assert pinka.incus_config_before(json.dumps({"config": {}}), wanted) == {
        "incus:config:core.https_address": ""
    }
    unchanged = json.dumps({"config": {"core.https_address": "127.0.0.1:8443"}})
    assert pinka.incus_config_before(unchanged, wanted) == {}
    assert pinka.incus_config_before("", wanted) == {}
    # A project's settings: incus:project:<project>:<key>.
    interval = {"images.auto_update_interval": "0"}
    project = json.dumps({"config": {"images.auto_update_interval": "6"}})
    assert pinka.incus_config_before(project, interval, "default") == {
        "incus:project:default:images.auto_update_interval": "6"
    }
    assert pinka.incus_config_before(json.dumps({"config": {}}), interval, "default") == {
        "incus:project:default:images.auto_update_interval": ""
    }


def test_component_packages_span_every_source_group() -> None:
    matrix = {
        "docker": {
            "ubuntu": {"packages": ["docker-ce", "containerd.io"]},
            "arch": {"packages": ["docker"]},
            "default": {"packages": []},
        },
        "tailscale": {"default": {"packages": ["tailscale"]}},
    }
    assert pinka.component_packages(["docker", "tailscale"], matrix) == [
        "containerd.io",
        "docker",
        "docker-ce",
        "tailscale",
    ]
    with pytest.raises(pinka.PinkaFilterError, match="unknown component"):
        pinka.component_packages(["podman"], matrix)


def test_component_repos_span_every_source_group() -> None:
    matrix = {
        "incus": {
            "ubuntu": {"source": "vendor_repo", "repo": "zabbly-incus-lts", "packages": ["incus"]},
            "fedora": {"source": "distro", "packages": ["incus"]},
        },
        "docker": {
            "ubuntu": {"repo": "docker-deb"},
            "fedora": {"repo": "docker-rpm-fedora"},
            "default": {"packages": []},
        },
    }
    assert pinka.component_repos(["incus"], matrix) == ["zabbly-incus-lts"]
    assert pinka.component_repos(["docker", "incus"], matrix) == [
        "docker-deb",
        "docker-rpm-fedora",
        "zabbly-incus-lts",
    ]
    with pytest.raises(pinka.PinkaFilterError, match="unknown component"):
        pinka.component_repos(["podman"], matrix)


def blueprints(**bases: str) -> dict[str, Any]:
    """image.yaml specs: each name with its base blueprint, or an upstream image ('')."""
    return {
        name: {"base": {"blueprint": base} if base else {"image": "ubuntu-24.04"}}
        for name, base in bases.items()
    }


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["base", "web", "pg"], ["base", "web", "pg"]),
        (["web", "pg", "base"], ["base", "web", "pg"]),
        (["pg", "base", "web"], ["base", "pg", "web"]),
        (["c", "b", "a"], ["a", "b", "c"]),  # a chain, listed backwards
        (["web", "base", "web"], ["base", "web"]),  # a name listed twice builds once
        (["other", "base"], ["other", "base"]),  # independent: the given order
        # The first listed blueprint whose base is placed comes next: web waits for base,
        # so the independent other goes before it.
        (["web", "other", "base"], ["other", "base", "web"]),
        (["pg", "web", "base"], ["base", "pg", "web"]),  # the same base: the listed order
        ([], []),
    ],
)
def test_the_image_build_order_follows_the_bases(names: list[str], expected: list[str]) -> None:
    specs = blueprints(base="", web="base", pg="base", other="", a="", b="a", c="b")
    assert pinka.image_build_order(names, specs) == expected


def test_a_missing_base_is_named_before_a_cycle() -> None:
    # Both refused by name: the missing base first, the cycle once the base is listed.
    specs = blueprints(base="", web="base", a="b", b="a")
    with pytest.raises(pinka.PinkaFilterError, match=r"not built in this run: web \(base base\)"):
        pinka.image_build_order(["web", "a", "b"], specs)
    with pytest.raises(pinka.PinkaFilterError, match="form a cycle: a -> b -> a"):
        pinka.image_build_order(["web", "a", "b", "base"], specs)


def test_a_base_blueprint_not_in_the_run_is_refused_by_name() -> None:
    specs = blueprints(base="", web="base", pg="base")
    with pytest.raises(pinka.PinkaFilterError) as refused:
        pinka.image_build_order(["web", "pg"], specs)
    assert str(refused.value) == (
        "golden image blueprints whose base blueprint is not built in this run: "
        "web (base base), pg (base base); add the base blueprint to the list"
    )


@pytest.mark.parametrize(
    ("bases", "message"),
    [
        ({"a": "b", "b": "a"}, "a -> b -> a"),
        ({"a": "a"}, "a -> a"),
        ({"x": "", "a": "b", "b": "c", "c": "a"}, "a -> b -> c -> a"),
        ({"a": "b", "b": "a", "d": "a"}, "a -> b -> a (and the blueprints that start from one: d)"),
        ({"a": "b", "b": "a", "c": "d", "d": "c"}, "a -> b -> a; c -> d -> c"),
    ],
)
def test_bases_that_form_a_cycle_are_refused_by_name(bases: dict[str, str], message: str) -> None:
    with pytest.raises(pinka.PinkaFilterError) as refused:
        pinka.image_build_order(list(bases), blueprints(**bases))
    assert str(refused.value) == f"golden image blueprints whose bases form a cycle: {message}"


def test_fresh_ids_are_above_every_recorded_one_and_skip_those_in_use() -> None:
    removed = [
        {"name": "researcher1", "uid": "1001", "gid": "1001"},
        {"name": "researcher3", "uid": "1003", "gid": "1005"},
        {"name": "odd", "uid": "", "gid": "x"},
    ]
    passwd = {"root": ["x", "0", "0"], "owner1": ["x", "1004", "1004"], "x1": ["x", "900", "1006"]}
    group = {"root": ["x", "0", ""], "owner1": ["x", "1004", ""], "taken": ["x", "1007", ""]}
    ids = pinka.fresh_ids(["r4", "r5", "taken"], removed, passwd, group, ["pinka", "owner1"])
    # pinka (absent) first: GID 1008, above 1005, skipping 1006 (an account's)
    # and 1007 (a group's); owner1 exists and gets none. Then UIDs above 1003,
    # skipping 1004 (in use), and GIDs after pinka's; an existing group gets no GID.
    assert ids == {
        "groups": {"pinka": "1008"},
        "accounts": {
            "r4": {"uid": "1005", "gid": "1009"},
            "r5": {"uid": "1006", "gid": "1010"},
            "taken": {"uid": "1007", "gid": ""},
        },
    }
    # Without a recorded entry, the system picks them as before.
    assert pinka.fresh_ids(["r4"], [], passwd, group, ["pinka"]) == {"groups": {}, "accounts": {}}
    assert pinka.fresh_ids(["r4"], None, passwd, group) == {"groups": {}, "accounts": {}}


def test_fresh_ids_never_fall_below_the_range_of_ordinary_accounts() -> None:
    # Only service accounts (system IDs) recorded: a new researcher still gets 1000.
    removed = [{"name": "pinka-build", "uid": "990", "gid": "990"}]
    ids = pinka.fresh_ids(["r1"], removed, {}, {}, ["pinka"])
    assert ids == {"groups": {"pinka": "1000"}, "accounts": {"r1": {"uid": "1000", "gid": "1001"}}}


def test_fresh_ids_refuse_to_pass_the_id_range() -> None:
    # The range's end itself is still an ordinary ID (UID_MAX is inclusive).
    at_end = [{"name": "r", "uid": str(pinka.ID_MAX - 1), "gid": "1000"}]
    assert pinka.fresh_ids(["r4"], at_end, {}, {})["accounts"]["r4"]["uid"] == str(pinka.ID_MAX)
    removed = [{"name": "r", "uid": str(pinka.ID_MAX), "gid": "1000"}]
    with pytest.raises(pinka.PinkaFilterError, match="no free UID above 60000 up to 60000"):
        pinka.fresh_ids(["r4"], removed, {}, {})


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ('{"schema_version": 1, "accounts": [{"name": "r", "uid": "1001", "gid": "1001"}]}', ""),
        ('{"accounts": []}', ""),
        ("{", "it is no JSON"),
        ("", "it is no JSON"),
        ("[]", "its accounts are no list of entries"),
        ('{"accounts": {"r": {}}}', "its accounts are no list of entries"),
        ('{"accounts": [1, "x"]}', "its accounts are no list of entries"),
        (
            '{"accounts": [{"name": "r", "uid": "x", "gid": "1"}]}',
            "the entry of 'r' has no numeric UID and GID",
        ),
        (
            '{"accounts": [{"name": "r", "uid": "1"}]}',
            "the entry of 'r' has no numeric UID and GID",
        ),
        (
            '{"accounts": [{"name": "r", "uid": "\u00b2", "gid": "1"}]}',
            "the entry of 'r' has no numeric UID and GID",
        ),
    ],
)
def test_the_record_of_removed_accounts_is_read_as_uninstall_reads_it(
    text: str, problem: str
) -> None:
    assert pinka.removed_record_problems(text) == problem


def test_fresh_ids_skip_getent_fields_that_are_not_decimal() -> None:
    removed = [{"name": "r", "uid": "1001", "gid": "1001"}]
    passwd = {"odd": ["x", "²", "٣"], "owner1": ["x", "1002", "1002"]}
    ids = pinka.fresh_ids(["r2"], removed, passwd, {"g": ["x", "²", ""]})
    assert ids["accounts"] == {"r2": {"uid": "1003", "gid": "1003"}}


def test_the_ids_kept_with_a_lab_root_elsewhere_are_floors_too() -> None:
    roots = [
        {"path": "/srv/old", "uids": [1500, "1501", "x"], "gids": [1600]},
        {"path": "/srv/older", "uids": [], "gids": None},
        "not a root",
    ]
    entries = pinka.kept_root_ids(roots)
    assert entries == [{"uid": "1500"}, {"uid": "1501"}, {"gid": "1600"}]
    assert pinka.kept_root_ids(None) == []
    passwd = {"root": ["x", "0", "0"], "owner1": ["x", "1000", "1000"]}
    group = {"root": ["x", "0"], "owner1": ["x", "1000"]}
    ids = pinka.fresh_ids(["r4"], entries, passwd, group, ["pinka"])
    assert ids == {"groups": {"pinka": "1601"}, "accounts": {"r4": {"uid": "1502", "gid": "1602"}}}


def test_the_parents_of_a_path_top_down() -> None:
    assert pinka.parents("/srv/data/pinka") == ["/srv", "/srv/data"]
    assert pinka.parents("//srv/./x/../data/pinka/") == ["/srv", "/srv/data"]
    assert pinka.parents("/srv") == []
    assert pinka.parents("/") == []
    with pytest.raises(pinka.PinkaFilterError, match="not an absolute path"):
        pinka.parents("srv/pinka")
