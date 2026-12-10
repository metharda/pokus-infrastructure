"""make lock-check: every apt and rpm package pin is still in its signed index (no network)."""

from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import lzma
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from retry_testlib import quick
from rpm_testlib import metalink, rpm_repo, verify_detached

from pinka_lockcheck import aptindex, checks, cli, net, openpgp, rpmindex

ROOT = Path(__file__).resolve().parents[3]
ZABBLY_URI = "https://pkgs.zabbly.example/incus/lts-6.0"
CTK_URI = "https://ctk.example/stable/deb/{deb_arch}"
ARCHIVE = checks.DISTRO_ARCHIVES["ubuntu"]
ARCHIVE_URI = ARCHIVE.uris["amd64"]
PORTS_URI = ARCHIVE.uris["arm64"]


def public_key_packet(seed: bytes) -> bytes:
    """A version 4 public key packet (tag 6) with a body derived from seed."""
    body = b"\x04" + b"\x00\x00\x00\x01" + b"\x16" + hashlib.sha256(seed).digest()
    return bytes([0x80 | (6 << 2), len(body)]) + body


ZABBLY = public_key_packet(b"zabbly")
CTK = public_key_packet(b"ctk")
UBUNTU = public_key_packet(b"ubuntu archive")
OTHER = public_key_packet(b"someone else")


def fp(key: bytes) -> str:
    return openpgp.primary_fingerprints(key)[0]


def packages(versions: Mapping[str, Any], arch: str = "amd64") -> bytes:
    """An index's text: each package's versions for ``arch``, or ``{arch: [versions]}``."""
    entries = []
    for name, listed in versions.items():
        by_arch = listed if isinstance(listed, Mapping) else {arch: listed}
        for each, versions_of in by_arch.items():
            entries += [
                f"Package: {name}\nVersion: {v}\nArchitecture: {each}\n" for v in versions_of
            ]
    return "\n".join(entries).encode()


def arch_of(prefix: str) -> str:
    """The architecture of an index directory (``main/binary-arm64/``); amd64 otherwise."""
    return "arm64" if "binary-arm64" in prefix else "amd64"


class Repo:
    """A fake network of signed apt repositories.

    Every release file names the key it is signed with; ``verify`` accepts it
    only with that key, as gpgv does.
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.fetched: list[str] = []

    def add(
        self,
        key: bytes,
        base: str,
        indexes: Mapping[str, Mapping[str, Any]],
        *,
        hashes: tuple[str, ...] = ("SHA256",),
        components: str = "",
        name: str = "Packages.gz",
        extra: str = "",
        arch: str = "",
        by_hash: bool = False,
    ) -> None:
        """A release file at ``base`` and one index per prefix (``main/binary-amd64/``).

        With ``by_hash``, the release file says ``Acquire-By-Hash: yes`` and
        every index is served under each of its hashes too.
        """
        lines: dict[str, list[str]] = {h: [] for h in hashes}
        for prefix, versions in indexes.items():
            raw = packages(versions, arch or arch_of(prefix))
            data = gzip.compress(raw) if name.endswith(".gz") else raw
            if name.endswith(".xz"):
                data = lzma.compress(raw)
            path = f"{prefix}{name}"
            self.files[f"{base}/{path}"] = data
            for field in hashes:
                digest = getattr(hashlib, field.lower())(data).hexdigest()
                lines[field].append(f" {digest} {len(data)} {path}")
                if by_hash:
                    self.files[f"{base}/{prefix}by-hash/{field}/{digest}"] = data
        body = f"Origin: test\nX-Test-Key: {fp(key)}\n{extra}"
        if by_hash:
            body += "Acquire-By-Hash: yes\n"
        if components:
            body += f"Components: {components}\n"
        for field in hashes:
            body += f"{field}:\n" + "\n".join(lines[field]) + "\n"
        signed = (
            "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n"
            f"{body}\n-----BEGIN PGP SIGNATURE-----\nnot a signature\n"
            "-----END PGP SIGNATURE-----\n"
        )
        self.files[f"{base}/InRelease"] = signed.encode()

    def fetch(self, url: str) -> bytes:
        self.fetched.append(url)
        if url not in self.files:
            raise net.FetchError(f"{url}: HTTP 404")
        return self.files[url]

    @staticmethod
    def verify(keyring: bytes, signed: bytes) -> str:
        """As gpgv: the signed block wherever it is, its text as the output."""
        assert not keyring.lstrip().startswith(b"-----"), "gpgv gets a binary keyring"
        block = signed.decode().split("-----BEGIN PGP SIGNED MESSAGE-----\n", 1)[1]
        text = block.split("\n\n", 1)[1].split("\n-----BEGIN PGP SIGNATURE-----", 1)[0]
        if f"X-Test-Key: {fp(keyring)}" not in text:
            raise aptindex.AptIndexError("the signature does not verify with the key: BAD")
        return text + "\n"


SOURCES: dict[str, Any] = {
    "repositories": {
        "zabbly": {
            "type": "apt",
            "key": "zabbly",
            "uri": ZABBLY_URI,
            "suite": "{codename}",
            "components": ["main"],
        },
        "ctk-deb": {
            "type": "apt",
            "key": "ctk",
            "uri": CTK_URI,
            "suite": "/",
            "components": [],
        },
        "docker-rpm": {"type": "rpm", "key": "zabbly", "baseurl": "https://x.example/{major}"},
        "ts-rhel": {
            "type": "rpm",
            "key": "ctk",
            "baseurl": "https://ts.example/rhel/{major}/$basearch",
        },
        "ts-suse": {
            "type": "rpm",
            "key": "ctk",
            "baseurl": "https://ts.example/opensuse/{opensuse_release}/$basearch/",
        },
        "ts-deb": {"type": "apt", "key": "ctk", "uri": "https://ts.example/deb", "suite": "x"},
    },
    "components": {
        "incus": {
            "default": {"source": "distro", "packages": ["incus"]},
            "ubuntu": {"source": "vendor_repo", "repo": "zabbly", "packages": ["incus"]},
            "debian": {"source": "vendor_repo", "repo": "zabbly", "packages": ["incus"]},
        },
        "nvidia_container_toolkit": {
            "default": {"source": "vendor_repo", "repo": "docker-rpm"},
            "ubuntu": {"source": "vendor_repo", "repo": "ctk-deb"},
        },
        "tailscale": {
            "default": {"source": "vendor_repo", "repo": "ts-rhel", "packages": ["tailscale"]},
            "opensuse": {"source": "vendor_repo", "repo": "ts-suse", "packages": ["tailscale"]},
            "fedora": {"source": "vendor_repo", "repo": "ts-deb", "packages": ["tailscale"]},
        },
        "nvidia_driver": {
            "default": {"source": "distro", "packages": []},
            "ubuntu": {"source": "distro", "packages": ["nvidia-driver-580-open"]},
            "debian": {"source": "community", "packages": ["nvidia-driver"]},
        },
    },
}
CODENAMES = {"ubuntu-24.04": "noble", "debian-13": "trixie"}


def doc(packages_section: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "repository_keys": {
            "keys": {
                "zabbly": {"urls": ["https://key.example/zabbly.gpg"], "fingerprint": fp(ZABBLY)},
                "ctk": {"urls": ["https://key.example/ctk.gpg"], "fingerprint": fp(CTK)},
            }
        },
        "packages": {"verified_on": "2026-11-12", "source": "test", **packages_section},
    }


def network() -> Repo:
    repo = Repo()
    repo.files["https://key.example/zabbly.gpg"] = ZABBLY
    repo.files["https://key.example/ctk.gpg"] = CTK
    return repo


def run(lock: Mapping[str, Any], repo: Repo, **kwargs: Any) -> list[str]:
    kwargs.setdefault("read_file", lambda path: UBUNTU)
    kwargs.setdefault("policy", quick())
    return [
        str(f)
        for f in checks.package_findings(
            lock, SOURCES, CODENAMES, fetch=repo.fetch, verify=repo.verify, **kwargs
        )
    ]


ZABBLY_NOBLE = f"{ZABBLY_URI}/dists/noble"
NOBLE_INDEX = f"{ZABBLY_NOBLE}/main/binary-amd64/Packages.gz"
NOBLE_ARM64 = f"{ZABBLY_NOBLE}/main/binary-arm64/Packages.gz"


def gone(where: str, package: str, version: str, index: str) -> str:
    return (
        f"error: packages.{where}: {package} {version} is not in {index}, so apt cannot install"
        " it; renew the pin (docs/how-to/update-versions.md)"
    )


def zabbly(
    repo: Repo,
    versions: list[str],
    codename: str = "noble",
    arches: tuple[str, ...] = ("amd64", "arm64"),
) -> None:
    """Zabbly's suite with one index per architecture, each listing the same versions."""
    repo.add(
        ZABBLY,
        f"{ZABBLY_URI}/dists/{codename}",
        {f"main/binary-{arch}/": {"incus": versions} for arch in arches},
        components="main",
    )


# --- a vendor repository ---------------------------------------------------------------------


def test_a_pin_the_index_lists_passes() -> None:
    repo = network()
    zabbly(repo, ["1:6.0.7-b1", "1:6.0.7-b2"])
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1:6.0.7-b1"}}}), repo) == []
    # A package's one version installs on every architecture: both indexes.
    assert repo.fetched == [
        "https://key.example/zabbly.gpg",
        f"{ZABBLY_NOBLE}/InRelease",
        NOBLE_INDEX,
        NOBLE_ARM64,
    ]


def test_a_pin_that_left_its_index_fails_naming_the_pin_and_the_index() -> None:
    repo = network()
    zabbly(repo, ["1:6.0.7-b1", "1:6.0.7-b2"])
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1:6.0.6-old"}}}), repo) == [
        gone("incus.ubuntu-24.04", "incus", "1:6.0.6-old", NOBLE_INDEX),
        gone("incus.ubuntu-24.04", "incus (aarch64)", "1:6.0.6-old", NOBLE_ARM64),
    ]


def test_a_one_version_pin_missing_from_the_arm64_index_alone_names_aarch64() -> None:
    repo = network()
    zabbly_both(repo, ["1:6.0.7-b1"], ["1:6.0.7-b0"])
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1:6.0.7-b1"}}}), repo) == [
        gone("incus.ubuntu-24.04", "incus (aarch64)", "1:6.0.7-b1", NOBLE_ARM64)
    ]


def test_every_missing_package_of_a_pin_is_named_and_the_others_are_not() -> None:
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {
            f"main/binary-{arch}/": {"incus": ["1"], "incus-client": ["1"]}
            for arch in ("amd64", "arm64")
        },
        components="main",
    )
    lock = doc({"incus": {"ubuntu-24.04": {"incus": "1", "incus-client": "2", "incus-base": "1"}}})
    found = run(lock, repo)
    assert len(found) == 4
    assert "incus-client 2 is not in" in found[0]
    assert "incus-base 1 is not in" in found[1]
    assert "incus-client (aarch64) 2 is not in" in found[2]
    assert "incus-base (aarch64) 1 is not in" in found[3]


def test_a_version_of_another_package_does_not_count() -> None:
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {f"main/binary-{arch}/": {"incus-client": ["1"]} for arch in ("amd64", "arm64")},
        components="main",
    )
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == [
        gone("incus.ubuntu-24.04", "incus", "1", NOBLE_INDEX),
        gone("incus.ubuntu-24.04", "incus (aarch64)", "1", NOBLE_ARM64),
    ]


def test_each_release_reads_its_own_suite_and_one_key_download_serves_all() -> None:
    repo = network()
    zabbly(repo, ["1"])
    zabbly(repo, ["2"], "trixie")
    lock = doc({"incus": {"ubuntu-24.04": {"incus": "1"}, "debian-13": {"incus": "1"}}})
    trixie = f"{ZABBLY_URI}/dists/trixie/main"
    assert run(lock, repo) == [
        gone("incus.debian-13", "incus", "1", f"{trixie}/binary-amd64/Packages.gz"),
        gone("incus.debian-13", "incus (aarch64)", "1", f"{trixie}/binary-arm64/Packages.gz"),
    ]
    assert repo.fetched.count("https://key.example/zabbly.gpg") == 1


def zabbly_both(repo: Repo, amd64: list[str], arm64: list[str]) -> None:
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {"main/binary-amd64/": {"incus": amd64}, "main/binary-arm64/": {"incus": arm64}},
        components="main",
    )


def test_a_version_per_architecture_is_looked_up_in_its_architectures_index() -> None:
    repo = network()
    zabbly_both(repo, ["1:6.0.7-a"], ["1:6.0.7-b"])
    pin = {"incus": {"x86_64": "1:6.0.7-a", "aarch64": "1:6.0.7-b"}}
    assert run(doc({"incus": {"ubuntu-24.04": pin}}), repo) == []
    assert repo.fetched == [
        "https://key.example/zabbly.gpg",
        f"{ZABBLY_NOBLE}/InRelease",
        NOBLE_INDEX,
        NOBLE_ARM64,
    ]


def test_a_version_per_architecture_missing_from_its_index_names_the_architecture() -> None:
    repo = network()
    # Each version is listed, but for the other architecture only.
    zabbly_both(repo, ["1:6.0.7-b"], ["1:6.0.7-a"])
    pin = {"incus": {"x86_64": "1:6.0.7-a", "aarch64": "1:6.0.7-b"}, "incus-tools": "1"}
    assert run(doc({"incus": {"ubuntu-24.04": pin}}), repo) == [
        f"error: packages.incus.ubuntu-24.04: incus (x86_64) 1:6.0.7-a is not in {NOBLE_INDEX},"
        " so apt cannot install it; renew the pin (docs/how-to/update-versions.md)",
        f"error: packages.incus.ubuntu-24.04: incus-tools 1 is not in {NOBLE_INDEX}, so apt"
        " cannot install it; renew the pin (docs/how-to/update-versions.md)",
        f"error: packages.incus.ubuntu-24.04: incus (aarch64) 1:6.0.7-b is not in {NOBLE_ARM64},"
        " so apt cannot install it; renew the pin (docs/how-to/update-versions.md)",
        gone("incus.ubuntu-24.04", "incus-tools (aarch64)", "1", NOBLE_ARM64),
    ]


def test_a_marked_version_of_one_architecture_is_left_to_the_marker_check() -> None:
    repo = network()
    zabbly_both(repo, ["1:6.0.7-a"], [])
    pin = {"incus": {"x86_64": "1:6.0.7-a", "aarch64": "TODO(verify)"}}
    assert run(doc({"incus": {"ubuntu-24.04": pin}}), repo) == []
    assert NOBLE_ARM64 not in repo.fetched


def test_an_architecture_the_release_file_lacks_fails_that_architecture_alone() -> None:
    repo = network()
    zabbly(repo, ["1:6.0.7-a"], arches=("amd64",))  # an amd64 index only
    pin = {"incus": {"x86_64": "1:6.0.7-a", "aarch64": "1:6.0.7-b"}}
    (found,) = run(doc({"incus": {"ubuntu-24.04": pin}}), repo)
    assert found.startswith("error: packages.incus.ubuntu-24.04: cannot check the pin (aarch64): ")
    assert NOBLE_INDEX in repo.fetched


def test_an_architecture_the_lock_does_not_have_is_an_error() -> None:
    repo = network()
    zabbly(repo, ["1:6.0.7-a"])
    pin = {"incus": {"x86_64": "1:6.0.7-a", "riscv64": "1:6.0.7-c"}}
    assert run(doc({"incus": {"ubuntu-24.04": pin}}), repo) == [
        "error: packages.incus.ubuntu-24.04: cannot check the pin (riscv64): riscv64 is not an"
        " architecture of the lock (x86_64, aarch64)"
    ]


def test_a_version_per_architecture_of_a_flat_repository_reads_its_architectures_uri() -> None:
    # The Toolkit's flat repository names the architecture in its URI.
    repo = network()
    for apt_arch, version in (("amd64", "1.20.1-1"), ("arm64", "1.20.1-2")):
        repo.add(CTK, CTK_URI.format(deb_arch=apt_arch), {"": {"tk": [version]}}, arch=apt_arch)
    pin = {"tk": {"x86_64": "1.20.1-1", "aarch64": "1.20.1-2"}}
    assert run(doc({"nvidia_container_toolkit": {"ubuntu-24.04": pin}}), repo) == []
    arm64 = CTK_URI.format(deb_arch="arm64")
    assert f"{arm64}/InRelease" in repo.fetched
    pin = {"tk": {"x86_64": "1.20.1-1", "aarch64": "1.20.1-1"}}
    assert run(doc({"nvidia_container_toolkit": {"ubuntu-24.04": pin}}), network_with(repo)) == [
        "error: packages.nvidia_container_toolkit.ubuntu-24.04: tk (aarch64) 1.20.1-1 is not in"
        f" {arm64}/Packages.gz, so apt cannot install it; renew the pin"
        " (docs/how-to/update-versions.md)"
    ]


def test_a_pin_of_the_distributions_archive_is_looked_up_in_its_ports_archive_for_arm64() -> None:
    # Ubuntu serves arm64 from its ports archive, signed with the same key.
    repo = network()
    for uri, apt_arch, versions in (
        (ARCHIVE_URI, "amd64", ["580.1-0"]),
        (PORTS_URI, "arm64", ["580.0-0"]),
    ):
        for suite in ARCHIVE.suites:
            repo.add(
                UBUNTU,
                f"{uri}/dists/{suite.format(codename='noble')}",
                {
                    f"{part}/binary-{apt_arch}/": {"nvidia-driver-580-open": versions}
                    for part in ARCHIVE.components
                },
                components=" ".join(ARCHIVE.components),
            )
    pin = {"nvidia-driver-580-open": "580.1-0"}
    read = [
        f"{PORTS_URI}/dists/{suite}/{part}/binary-arm64/Packages.gz"
        for suite in ("noble-updates", "noble-security", "noble")
        for part in ARCHIVE.components
    ]
    assert run(doc({"nvidia_driver": {"ubuntu-24.04": pin}}), repo) == [
        "error: packages.nvidia_driver.ubuntu-24.04: nvidia-driver-580-open (aarch64) 580.1-0"
        f" is in none of {', '.join(read)}, so apt cannot install it; renew the pin"
        " (docs/how-to/update-versions.md)"
    ]
    # Nothing arm64 is asked of the main archive.
    assert not [u for u in repo.fetched if u.startswith(ARCHIVE_URI) and "arm64" in u]


def test_a_flat_repository_with_sha512_only() -> None:
    repo = network()
    base = CTK_URI.format(deb_arch="amd64")
    for apt_arch in ("amd64", "arm64"):
        repo.add(
            CTK,
            CTK_URI.format(deb_arch=apt_arch),
            {"": {"tk": ["1.20.1-1"]}},
            hashes=("SHA512",),
            name="Packages.xz",
            arch=apt_arch,
        )
    lock = doc({"nvidia_container_toolkit": {"ubuntu-24.04": {"tk": "1.20.1-1"}}})
    assert run(lock, repo) == []
    assert f"{base}/Packages.xz" in repo.fetched
    lock = doc({"nvidia_container_toolkit": {"ubuntu-24.04": {"tk": "1.20.0-1"}}})
    arm64 = CTK_URI.format(deb_arch="arm64")
    assert run(lock, network_with(repo)) == [
        gone("nvidia_container_toolkit.ubuntu-24.04", "tk", "1.20.0-1", f"{base}/Packages.xz"),
        gone(
            "nvidia_container_toolkit.ubuntu-24.04",
            "tk (aarch64)",
            "1.20.0-1",
            f"{arm64}/Packages.xz",
        ),
    ]


def network_with(repo: Repo) -> Repo:
    fresh = Repo()
    fresh.files = dict(repo.files)
    return fresh


# --- what cannot be trusted or read ----------------------------------------------------------


def test_a_release_file_signed_with_another_key_fails() -> None:
    repo = network()
    repo.add(OTHER, ZABBLY_NOBLE, {"main/binary-amd64/": {"incus": ["1"]}}, components="main")
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == [
        f"error: packages.incus.ubuntu-24.04: cannot check the pin: {ZABBLY_NOBLE}/InRelease:"
        " the signature does not verify with the key: BAD"
    ]
    assert NOBLE_INDEX not in repo.fetched


def test_a_key_file_with_another_key_fails() -> None:
    repo = network()
    repo.files["https://key.example/zabbly.gpg"] = OTHER
    zabbly(repo, ["1"])
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == [
        "error: packages.incus.ubuntu-24.04: cannot check the pin: https://key.example/zabbly.gpg"
        f" has primary key(s) {fp(OTHER)}, pinned {fp(ZABBLY)}"
    ]


def test_an_index_whose_hash_differs_from_the_release_file_fails() -> None:
    repo = network()
    zabbly(repo, ["1"])
    repo.files[NOBLE_INDEX] = gzip.compress(packages({"incus": ["1", "evil"]}))
    found = run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo)
    assert len(found) == 1
    assert found[0].startswith(
        "error: packages.incus.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {NOBLE_INDEX} has SHA256 "
    )
    assert ", InRelease says " in found[0]


def test_a_release_file_without_the_component_fails() -> None:
    repo = network()
    repo.add(ZABBLY, ZABBLY_NOBLE, {"main/binary-amd64/": {"incus": ["1"]}}, components="other")
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == [
        "error: packages.incus.ubuntu-24.04: cannot check the pin:"
        f" {ZABBLY_NOBLE}/InRelease names no component 'main'"
    ]


def test_a_release_file_that_lists_no_index_fails() -> None:
    repo = network()
    repo.add(ZABBLY, ZABBLY_NOBLE, {"main/binary-arm64/": {"incus": ["1"]}}, components="main")
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == [
        "error: packages.incus.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {ZABBLY_NOBLE}/InRelease lists no package index in main/binary-amd64/"
    ]


def test_a_download_is_tried_again_after_a_transport_error() -> None:
    repo = network()
    zabbly(repo, ["1"])
    calls: list[str] = []

    def flaky(url: str) -> bytes:
        calls.append(url)
        if url == NOBLE_INDEX and calls.count(url) == 1:
            raise net.FetchError(f"{url}: connection reset", transient=True)
        return repo.fetch(url)

    log: list[str] = []
    found = checks.package_findings(
        doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}),
        SOURCES,
        CODENAMES,
        fetch=flaky,
        verify=repo.verify,
        read_file=lambda path: UBUNTU,
        policy=quick(log),
    )
    assert found == []
    assert calls.count(NOBLE_INDEX) == 2
    assert f"download {NOBLE_INDEX}: attempt 2 of 3" in log


def test_an_index_that_cannot_be_downloaded_fails_the_pin() -> None:
    repo = network()
    zabbly(repo, ["1"])
    del repo.files[NOBLE_INDEX]
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == [
        "error: packages.incus.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {NOBLE_INDEX}: HTTP 404"
    ]


def test_a_source_without_a_known_index_fails() -> None:
    lock = doc({"nvidia_driver": {"debian-13": {"nvidia-driver": "550-1"}}})
    assert run(lock, network()) == [
        "error: packages.nvidia_driver.debian-13: cannot check the pin: no package index is known"
        " for source 'community' on debian-13 (ansible/component-sources.yml)"
    ]


def test_an_rpm_repository_for_an_apt_release_fails() -> None:
    sources = {
        **SOURCES,
        "components": {"incus": {"ubuntu": {"source": "vendor_repo", "repo": "docker-rpm"}}},
    }
    repo = network()
    found = checks.package_findings(
        doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}),
        sources,
        CODENAMES,
        fetch=repo.fetch,
        verify=repo.verify,
        policy=quick(),
    )
    assert [str(f) for f in found] == [
        "error: packages.incus.ubuntu-24.04: cannot check the pin:"
        " repository docker-rpm is not an apt repository"
    ]


# --- what is not checked -----------------------------------------------------------------------


def test_unverified_values_and_other_releases_are_left_alone() -> None:
    repo = network()
    lock = doc(
        {
            "incus": {
                "ubuntu-24.04": "TODO(verify)",
                "debian-13": {"incus": "TODO(verify): which build"},
                "fedora-44": "TODO(verify)",
                "sles-15": {"incus": "TODO(verify)"},
            }
        }
    )
    assert run(lock, repo) == []
    assert repo.fetched == []


def test_a_verified_pin_of_a_release_no_reader_knows_is_an_error() -> None:
    repo = network()
    lock = doc({"incus": {"sles-15": {"incus": "6.0.0-1"}, "ubuntu-20.04": {"incus": "6.0.0-1"}}})
    assert run(lock, repo) == [
        f"error: packages.incus.{release}: cannot check the pin: {release} is neither an apt"
        " release of platform_facts nor an rpm release the check reads"
        for release in ("sles-15", "ubuntu-20.04")
    ]
    assert repo.fetched == []


def test_an_unverified_package_of_a_pin_is_skipped_and_the_others_are_checked() -> None:
    repo = network()
    zabbly(repo, ["1"])
    lock = doc({"incus": {"ubuntu-24.04": {"incus": "2", "incus-client": "TODO(verify)"}}})
    assert run(lock, repo) == [
        gone("incus.ubuntu-24.04", "incus", "2", NOBLE_INDEX),
        gone("incus.ubuntu-24.04", "incus (aarch64)", "2", NOBLE_ARM64),
    ]


# --- the distribution's own archive ------------------------------------------------------------


def archive(repo: Repo, suite: str, versions: Mapping[str, Mapping[str, list[str]]]) -> None:
    """A suite of Ubuntu's archive (amd64) and of its ports archive (arm64), the same versions."""
    for uri, apt_arch in ((ARCHIVE_URI, "amd64"), (PORTS_URI, "arm64")):
        repo.add(
            UBUNTU,
            f"{uri}/dists/{suite}",
            {f"{part}/binary-{apt_arch}/": v for part, v in versions.items()},
            components=" ".join(ARCHIVE.components),
            name="Packages.xz",
            by_hash=True,  # as Ubuntu's archives say
        )


def ubuntu_archive(repo: Repo, driver: list[str]) -> None:
    for suite in ("noble-updates", "noble-security", "noble"):
        archive(
            repo,
            suite,
            {
                "main": {"bash": ["5"]},
                "restricted": {
                    "nvidia-driver-580-open": driver if suite == "noble-updates" else []
                },
                "universe": {"incus": ["6.0.0"]},
                "multiverse": {},
            },
        )


def index_url(suite: str, part: str, apt_arch: str = "amd64") -> str:
    uri = ARCHIVE_URI if apt_arch == "amd64" else PORTS_URI
    return f"{uri}/dists/{suite}/{part}/binary-{apt_arch}/Packages.xz"


def by_hash_url(repo: Repo, url: str) -> str:
    """The URL of an index's copy by its SHA256, as the release file next to it states."""
    directory, _, name = url.rpartition("/")
    data = repo.files[url]
    assert name.startswith("Packages")
    return f"{directory}/by-hash/SHA256/{hashlib.sha256(data).hexdigest()}"


def test_a_distribution_pin_is_searched_until_found() -> None:
    repo = network()
    ubuntu_archive(repo, ["580.178.04-0ubuntu0.24.04.1"])
    lock = doc(
        {
            "nvidia_driver": {
                "ubuntu-24.04": {"nvidia-driver-580-open": "580.178.04-0ubuntu0.24.04.1"}
            }
        }
    )
    assert run(lock, repo) == []
    # The archive's release files say Acquire-By-Hash: every index is fetched by its hash.
    assert repo.fetched == [
        f"{ARCHIVE_URI}/dists/noble-updates/InRelease",
        by_hash_url(repo, index_url("noble-updates", "main")),
        by_hash_url(repo, index_url("noble-updates", "restricted")),
        f"{PORTS_URI}/dists/noble-updates/InRelease",
        by_hash_url(repo, index_url("noble-updates", "main", "arm64")),
        by_hash_url(repo, index_url("noble-updates", "restricted", "arm64")),
    ]


def test_a_distribution_pin_in_no_suite_names_every_index_read() -> None:
    repo = network()
    ubuntu_archive(repo, ["580.178.05-0ubuntu0.24.04.1"])
    lock = doc(
        {
            "nvidia_driver": {
                "ubuntu-24.04": {"nvidia-driver-580-open": "580.178.04-0ubuntu0.24.04.1"}
            }
        }
    )

    def read(apt_arch: str) -> str:
        return ", ".join(
            index_url(suite, part, apt_arch)
            for suite in ("noble-updates", "noble-security", "noble")
            for part in ARCHIVE.components
        )

    assert run(lock, repo) == [
        "error: packages.nvidia_driver.ubuntu-24.04: nvidia-driver-580-open"
        f" 580.178.04-0ubuntu0.24.04.1 is in none of {read('amd64')}, so apt cannot install"
        " it; renew the pin (docs/how-to/update-versions.md)",
        "error: packages.nvidia_driver.ubuntu-24.04: nvidia-driver-580-open (aarch64)"
        f" 580.178.04-0ubuntu0.24.04.1 is in none of {read('arm64')}, so apt cannot install"
        " it; renew the pin (docs/how-to/update-versions.md)",
    ]


def test_the_archive_is_checked_with_the_machine_s_archive_keyring() -> None:
    repo = network()
    ubuntu_archive(repo, ["1"])
    lock = doc({"nvidia_driver": {"ubuntu-24.04": {"nvidia-driver-580-open": "1"}}})
    asked: list[str] = []

    def read_file(path: str) -> bytes:
        asked.append(path)
        return OTHER

    found = run(lock, repo, read_file=read_file)
    assert asked == ["/usr/share/keyrings/ubuntu-archive-keyring.gpg"]
    assert found == [
        "error: packages.nvidia_driver.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {ARCHIVE_URI}/dists/noble-updates/InRelease: the signature does not verify with the"
        " key: BAD",
        "error: packages.nvidia_driver.ubuntu-24.04: cannot check the pin (aarch64):"
        f" {PORTS_URI}/dists/noble-updates/InRelease: the signature does not verify with the"
        " key: BAD",
    ]


def test_a_missing_archive_keyring_fails_the_pin() -> None:
    lock = doc({"nvidia_driver": {"ubuntu-24.04": {"nvidia-driver-580-open": "1"}}})

    def read_file(path: str) -> bytes:
        raise FileNotFoundError(path)

    found = run(lock, network(), read_file=read_file)
    assert len(found) == 1
    assert found[0].startswith(
        "error: packages.nvidia_driver.ubuntu-24.04: cannot check the pin: the archive keyring"
        " /usr/share/keyrings/ubuntu-archive-keyring.gpg cannot be read"
    )
    assert found[0].endswith("; install it (Ubuntu's package ubuntu-keyring)")


# --- indexes by hash (Acquire-By-Hash) ---------------------------------------------------------

DRIVER_PIN = "580.178.04-0ubuntu0.24.04.1"
DRIVER_LOCK = doc({"nvidia_driver": {"ubuntu-24.04": {"nvidia-driver-580-open": DRIVER_PIN}}})


class Pool(Repo):
    """Ubuntu's archive behind one name, two servers of it in the middle of an update.

    Each request goes to the server ``pick`` names for its URL, as a
    round-robin name sends each connection to any server of the pool. The
    servers differ in the driver's restricted indexes: the new one lists one
    version more. The new server still serves the old indexes by hash, as an
    archive keeps them for a while; the old one has not got the new ones.
    """

    def __init__(self, pick: Callable[[str], str]) -> None:
        super().__init__()
        self.servers = {"old": network(), "new": network()}
        ubuntu_archive(self.servers["old"], [DRIVER_PIN])
        ubuntu_archive(self.servers["new"], [DRIVER_PIN, "580.178.05-0ubuntu0.24.04.1"])
        old = self.servers["old"].files
        self.servers["new"].files.update({u: d for u, d in old.items() if "/by-hash/" in u})
        self.pick = pick
        self.served: list[tuple[str, str]] = []

    def fetch(self, url: str) -> bytes:
        server = self.pick(url)
        self.served.append((server, url))
        return self.servers[server].fetch(url)


def restricted(apt_arch: str = "amd64") -> str:
    return index_url("noble-updates", "restricted", apt_arch)


def test_the_two_generations_of_the_pool_differ_in_the_restricted_index() -> None:
    pool = Pool(lambda url: "new")
    for apt_arch in ("amd64", "arm64"):
        old, new = (pool.servers[s].files[restricted(apt_arch)] for s in ("old", "new"))
        assert old != new
        assert by_hash_url(pool.servers["old"], restricted(apt_arch)) in pool.servers["new"].files
        assert by_hash_url(pool.servers["new"], restricted(apt_arch)) not in (
            pool.servers["old"].files
        )


def test_a_release_file_of_the_old_generation_and_the_new_servers_still_match_by_hash() -> None:
    # The release file from a server not updated yet, every index from an updated one: the
    # index by its name would be the new one, whose hash the old release file does not state.
    pool = Pool(lambda url: "old" if url.endswith("/InRelease") else "new")
    assert run(DRIVER_LOCK, pool) == []
    old = pool.servers["old"]
    assert [u for _, u in pool.served] == [
        f"{ARCHIVE_URI}/dists/noble-updates/InRelease",
        by_hash_url(old, index_url("noble-updates", "main")),
        by_hash_url(old, restricted()),
        f"{PORTS_URI}/dists/noble-updates/InRelease",
        by_hash_url(old, index_url("noble-updates", "main", "arm64")),
        by_hash_url(old, restricted("arm64")),
    ]


def test_an_index_whose_copy_by_hash_a_server_lacks_is_fetched_by_its_name() -> None:
    # The release file of the new generation; its index by hash asked of a server not
    # updated yet (HTTP 404), then by its name of an updated one, as apt does.
    pool = Pool(lambda url: "old" if "/by-hash/" in url else "new")
    assert run(DRIVER_LOCK, pool) == []
    new = pool.servers["new"]
    assert pool.served == [
        ("new", f"{ARCHIVE_URI}/dists/noble-updates/InRelease"),
        ("old", by_hash_url(new, index_url("noble-updates", "main"))),  # the same in both
        ("old", by_hash_url(new, restricted())),
        ("new", restricted()),
        ("new", f"{PORTS_URI}/dists/noble-updates/InRelease"),
        ("old", by_hash_url(new, index_url("noble-updates", "main", "arm64"))),
        ("old", by_hash_url(new, restricted("arm64"))),
        ("new", restricted("arm64")),
    ]


def test_an_index_of_another_generation_by_its_name_still_fails_naming_its_copy_by_hash() -> None:
    # The release file of the new generation, both copies of its index from the old server.
    pool = Pool(lambda url: "new" if url.endswith("/InRelease") else "old")
    old, new = pool.servers["old"], pool.servers["new"]

    def digest(server: Repo, apt_arch: str) -> str:
        return hashlib.sha256(server.files[restricted(apt_arch)]).hexdigest()

    assert run(DRIVER_LOCK, pool) == [
        f"error: packages.nvidia_driver.ubuntu-24.04: cannot check the pin ({arch}):"
        f" {restricted(apt_arch)} has SHA256 {digest(old, apt_arch)}, InRelease says"
        f" {digest(new, apt_arch)} (its copy by hash cannot be fetched:"
        f" {by_hash_url(new, restricted(apt_arch))}: HTTP 404)"
        for arch, apt_arch in (("x86_64", "amd64"), ("aarch64", "arm64"))
    ]


def test_a_copy_by_hash_whose_hash_differs_fails_and_is_not_fetched_by_its_name() -> None:
    repo = network()
    ubuntu_archive(repo, [DRIVER_PIN])
    copy = by_hash_url(repo, restricted())
    evil = lzma.compress(packages({"nvidia-driver-580-open": [DRIVER_PIN, "9:evil"]}))
    repo.files[copy] = evil
    assert run(DRIVER_LOCK, repo) == [
        "error: packages.nvidia_driver.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {restricted()} (its copy by hash {copy}) has SHA256"
        f" {hashlib.sha256(evil).hexdigest()}, InRelease says {copy.rsplit('/', 1)[1]}"
    ]
    assert restricted() not in repo.fetched


def test_an_index_that_cannot_be_fetched_by_its_hash_or_its_name_names_both() -> None:
    repo = network()
    ubuntu_archive(repo, [DRIVER_PIN])
    copy = by_hash_url(repo, restricted())
    del repo.files[copy], repo.files[restricted()]
    assert run(DRIVER_LOCK, repo) == [
        "error: packages.nvidia_driver.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {restricted()}: HTTP 404 (its copy by hash cannot be fetched: {copy}: HTTP 404)"
    ]
    assert repo.fetched.count(copy) == repo.fetched.count(restricted()) == 1


def test_a_transient_error_of_a_copy_by_hash_is_tried_again_before_the_index_by_name() -> None:
    repo = network()
    ubuntu_archive(repo, [DRIVER_PIN])
    copy = by_hash_url(repo, restricted())
    calls: list[str] = []

    def flaky(url: str) -> bytes:
        calls.append(url)
        if url == copy and calls.count(url) == 1:
            raise net.FetchError(f"{url}: HTTP 503", transient=True)
        return repo.fetch(url)

    log: list[str] = []
    found = checks.package_findings(
        DRIVER_LOCK,
        SOURCES,
        CODENAMES,
        fetch=flaky,
        verify=repo.verify,
        read_file=lambda path: UBUNTU,
        policy=quick(log),
    )
    assert found == []
    assert calls.count(copy) == 2
    assert restricted() not in calls
    assert f"download {copy}: attempt 2 of 3" in log


def test_an_index_with_sha256_and_sha512_is_fetched_by_its_sha256() -> None:
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {f"main/binary-{a}/": {"incus": ["1"]} for a in ("amd64", "arm64")},
        components="main",
        hashes=("SHA256", "SHA512"),
        by_hash=True,
    )
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == []
    digest = hashlib.sha256(repo.files[NOBLE_INDEX]).hexdigest()
    assert f"{ZABBLY_NOBLE}/main/binary-amd64/by-hash/SHA256/{digest}" in repo.fetched
    assert not [u for u in repo.fetched if "/by-hash/SHA512/" in u]


@pytest.mark.parametrize("stated", ["../../../../evil", "A" * 64, "abc", "g" * 64])
def test_a_stated_hash_that_is_not_a_digest_is_never_put_into_a_url(stated: str) -> None:
    repo = network()
    zabbly(repo, ["1"])
    release = f"{ZABBLY_NOBLE}/InRelease"
    digest = hashlib.sha256(repo.files[NOBLE_INDEX]).hexdigest()
    repo.files[release] = (
        repo.files[release]
        .replace(digest.encode(), stated.encode())
        .replace(b"Origin: test", b"Origin: test\nAcquire-By-Hash: yes")
    )
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == [
        "error: packages.incus.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {NOBLE_INDEX} has SHA256 {digest}, InRelease says {stated}"
    ]
    assert not [u for u in repo.fetched if "/binary-amd64/by-hash/" in u]
    assert [u for u in repo.fetched if "/binary-arm64/by-hash/" in u]


@pytest.mark.parametrize(
    ("value", "yes"),
    [
        ("yes", True),
        ("Yes", True),
        ("TRUE", True),
        ("1", True),
        ("with", True),
        ("on", True),
        ("enable", True),
        ("no", False),
        ("0", False),
        ("false", False),
        ("", False),
        ("maybe", False),
    ],
)
def test_acquire_by_hash_is_read_as_apt_reads_it(value: str, yes: bool) -> None:
    assert aptindex.by_hash(f"Origin: x\nAcquire-By-Hash: {value}\nSHA256:\n x 1 P\n") is yes
    assert aptindex.by_hash(f"Origin: x\nacquire-by-hash: {value}\n") is yes
    assert aptindex.by_hash("Origin: x\nSHA256:\n x 1 P\n") is False


def test_a_release_file_that_does_not_say_acquire_by_hash_has_its_indexes_fetched_by_name() -> None:
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {f"main/binary-{a}/": {"incus": ["1"]} for a in ("amd64", "arm64")},
        components="main",
        by_hash=True,
    )
    release = f"{ZABBLY_NOBLE}/InRelease"
    repo.files[release] = repo.files[release].replace(
        b"Acquire-By-Hash: yes", b"Acquire-By-Hash: no"
    )
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == []
    assert repo.fetched[-2:] == [NOBLE_INDEX, NOBLE_ARM64]
    assert not [u for u in repo.fetched if "/by-hash/" in u]


def test_a_flat_repository_by_hash_fetches_the_copy_next_to_its_release_file() -> None:
    repo = network()
    for apt_arch in ("amd64", "arm64"):
        repo.add(
            CTK,
            CTK_URI.format(deb_arch=apt_arch),
            {"": {"tk": ["1"]}},
            hashes=("SHA512",),
            name="Packages.xz",
            arch=apt_arch,
            by_hash=True,
        )
    assert run(doc({"nvidia_container_toolkit": {"ubuntu-24.04": {"tk": "1"}}}), repo) == []
    for apt_arch in ("amd64", "arm64"):
        base = CTK_URI.format(deb_arch=apt_arch)
        digest = hashlib.sha512(repo.files[f"{base}/Packages.xz"]).hexdigest()
        assert f"{base}/by-hash/SHA512/{digest}" in repo.fetched
        assert f"{base}/Packages.xz" not in repo.fetched


# --- the index reader --------------------------------------------------------------------------


def test_release_hash_prefers_sha256_and_reads_sha512() -> None:
    release = (
        "Origin: x\nSHA256:\n aaa 1 main/Packages\nSHA512:\n bbb 1 main/Packages\n ccc 2 Packages\n"
    )
    assert aptindex.release_hash(release, "main/Packages") == ("SHA256", "aaa")
    assert aptindex.release_hash(release, "Packages") == ("SHA512", "ccc")
    assert aptindex.release_hash(release, "other") is None


def test_only_the_text_the_signature_check_verified_is_read() -> None:
    # gpgv ignores unsigned text around the signed block; a paragraph put in
    # front of it, with a hash of its own, must not decide anything.
    repo = network()
    zabbly(repo, ["1"])
    evil = gzip.compress(packages({"incus": ["1", "6.0.6-old"]}))
    injected = (
        "Components: main\nSHA256:\n"
        f" {hashlib.sha256(evil).hexdigest()} {len(evil)} main/binary-amd64/Packages.gz\n\n"
    )
    repo.files[f"{ZABBLY_NOBLE}/InRelease"] = (
        injected.encode() + repo.files[f"{ZABBLY_NOBLE}/InRelease"] + b"Components: evil\n"
    )
    repo.files[NOBLE_INDEX] = evil
    found = run(doc({"incus": {"ubuntu-24.04": {"incus": "6.0.6-old"}}}), repo)
    assert len(found) == 2  # the amd64 index refused; the arm64 one lacks the version
    assert found[1] == gone("incus.ubuntu-24.04", "incus (aarch64)", "6.0.6-old", NOBLE_ARM64)
    assert found[0].startswith(
        "error: packages.incus.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {NOBLE_INDEX} has SHA256 "
    )


@pytest.mark.skipif(shutil.which("gpg") is None or shutil.which("gpgv") is None, reason="needs gpg")
def test_the_real_signature_check_returns_only_the_signed_text(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    env = {**os.environ, "GNUPGHOME": str(tmp_path)}
    tmp_path.chmod(0o700)
    # gpg starts an agent for the key; stop it with the test.
    request.addfinalizer(
        lambda: subprocess.run(["gpgconf", "--kill", "gpg-agent"], env=env, check=False)  # noqa: S607
    )

    def gpg(*args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(  # noqa: S603 - fixed arguments
            ["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", "", *args],  # noqa: S607
            input=data,
            capture_output=True,
            check=True,
            env=env,
        ).stdout

    gpg("--quick-gen-key", "Test Repository <repo@example.com>", "ed25519", "sign", "never")
    body = b"Suite: test\nComponents: main\nSHA256:\n good 1 main/binary-amd64/Packages\n"
    signed = gpg("--clearsign", data=body)
    keyring = gpg("--export")
    injected = b"Components: main\nSHA256:\n evil 1 main/binary-amd64/Packages\n\n"
    for data in (signed, injected + signed, signed + b"Components: evil\n"):
        served = {"https://r.example/dists/test/InRelease": data}
        text = aptindex.read_release(
            served.__getitem__,
            aptindex.verify_signature,
            keyring,
            "https://r.example/dists/test",
        )
        assert text == body.decode()
        assert aptindex.release_hash(text, "main/binary-amd64/Packages") == ("SHA256", "good")
    with pytest.raises(aptindex.AptIndexError, match="does not verify"):
        aptindex.verify_signature(keyring, signed.replace(b"good", b"evil"))
    with pytest.raises(aptindex.AptIndexError, match="does not verify"):
        aptindex.verify_signature(public_key_packet(b"another key"), signed)
    latin1 = gpg("--clearsign", data=b"Suite: \xe9\n")
    with pytest.raises(aptindex.AptIndexError, match="the signed text is not UTF-8"):
        aptindex.verify_signature(keyring, latin1)


def test_an_uncompressed_index_is_read_too() -> None:
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {f"main/binary-{arch}/": {"incus": ["1"]} for arch in ("amd64", "arm64")},
        components="main",
        name="Packages",
    )
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == []
    assert f"{ZABBLY_NOBLE}/main/binary-amd64/Packages" in repo.fetched
    assert repo.fetched[-1] == f"{ZABBLY_NOBLE}/main/binary-arm64/Packages"


def test_the_repository_of_each_layout() -> None:
    assert aptindex.Repository.of("https://r.example/", "noble", "main", "amd64") == (
        aptindex.Repository("https://r.example/dists/noble", "main/binary-amd64/", "main")
    )
    assert aptindex.Repository.of("https://r.example/amd64", "/", "", "amd64") == (
        aptindex.Repository("https://r.example/amd64", "")
    )


# --- rpm releases ------------------------------------------------------------------------------

TS_EL9 = "https://ts.example/rhel/9/{arch}"
TS_LEAP = "https://ts.example/opensuse/leap/15.6/{arch}"


def ts_repo(repo: Repo, base: str, versions: Mapping[str, list[str]], key: bytes = CTK) -> None:
    """A signed rpm repository per architecture: ``{arch: [versions of tailscale]}``."""
    for arch, listed in versions.items():
        repo.files.update(rpm_repo(key, base.format(arch=arch), {"tailscale": listed}, arch))


def run_rpm(lock: Mapping[str, Any], repo: Repo) -> list[str]:
    return run(lock, repo, verify_detached=verify_detached)


def primary(repo: Repo, base: str) -> str:
    (url,) = [u for u in repo.files if u.startswith(f"{base}/repodata/") and "primary" in u]
    return url


def test_an_rpm_pin_its_signed_index_lists_passes_on_both_architectures() -> None:
    repo = network()
    ts_repo(repo, TS_EL9, {"x86_64": ["1.104.1-1", "1.106.4-1"], "aarch64": ["1.104.1-1"]})
    assert run_rpm(doc({"tailscale": {"el-9": {"tailscale": "1.104.1-1"}}}), repo) == []
    for arch in ("x86_64", "aarch64"):
        base = TS_EL9.format(arch=arch)
        assert f"{base}/repodata/repomd.xml" in repo.fetched
        assert f"{base}/repodata/repomd.xml.asc" in repo.fetched
        assert primary(repo, base) in repo.fetched
    # One key download serves both architectures.
    assert repo.fetched.count("https://key.example/ctk.gpg") == 1


def test_an_rpm_pin_that_left_its_index_names_the_index_and_dnf_or_zypper() -> None:
    repo = network()
    ts_repo(repo, TS_EL9, {"x86_64": ["1.106.4-1"], "aarch64": ["1.106.4-1"]})
    ts_repo(repo, TS_LEAP, {"x86_64": ["1.106.4-1"], "aarch64": ["1.106.4-1"]})
    lock = doc(
        {
            "tailscale": {
                "el-9": {"tailscale": "1.104.1-1"},
                "opensuse-leap-15.6": {"tailscale": "1.104.1-1"},
            }
        }
    )
    el9 = primary(repo, TS_EL9.format(arch="x86_64"))
    el9_arm = primary(repo, TS_EL9.format(arch="aarch64"))
    leap = primary(repo, TS_LEAP.format(arch="x86_64"))
    leap_arm = primary(repo, TS_LEAP.format(arch="aarch64"))
    tail = "; renew the pin (docs/how-to/update-versions.md)"
    assert run_rpm(lock, repo) == [
        f"error: packages.tailscale.el-9: tailscale 1.104.1-1 is not in {el9},"
        f" so dnf cannot install it{tail}",
        f"error: packages.tailscale.el-9: tailscale (aarch64) 1.104.1-1 is not in {el9_arm},"
        f" so dnf cannot install it{tail}",
        f"error: packages.tailscale.opensuse-leap-15.6: tailscale 1.104.1-1 is not in {leap},"
        f" so zypper cannot install it{tail}",
        f"error: packages.tailscale.opensuse-leap-15.6: tailscale (aarch64) 1.104.1-1 is not in"
        f" {leap_arm}, so zypper cannot install it{tail}",
    ]


def test_an_rpm_version_per_architecture_is_looked_up_in_its_architecture() -> None:
    repo = network()
    ts_repo(repo, TS_EL9, {"x86_64": ["1-1"], "aarch64": ["2-1"]})
    pin = {"tailscale": {"x86_64": "1-1", "aarch64": "2-1"}}
    assert run_rpm(doc({"tailscale": {"el-9": pin}}), repo) == []
    swapped = {"tailscale": {"x86_64": "2-1", "aarch64": "1-1"}}
    found = run_rpm(doc({"tailscale": {"el-9": swapped}}), repo)
    assert [f.split(" is not in ")[0] for f in found] == [
        "error: packages.tailscale.el-9: tailscale (x86_64) 2-1",
        "error: packages.tailscale.el-9: tailscale (aarch64) 1-1",
    ]


def test_an_rpm_index_counts_only_the_packages_of_its_architecture() -> None:
    repo = network()
    # The x86_64 repository lists the version only as an aarch64 build: not installable.
    for arch in ("x86_64", "aarch64"):
        repo.files.update(
            rpm_repo(CTK, TS_EL9.format(arch=arch), {"tailscale": {"aarch64": ["1-1"]}}, arch)
        )
    (found,) = run_rpm(doc({"tailscale": {"el-9": {"tailscale": "1-1"}}}), repo)
    assert found.startswith("error: packages.tailscale.el-9: tailscale 1-1 is not in ")
    assert TS_EL9.format(arch="x86_64") in found


def test_an_rpm_repository_is_trusted_per_key() -> None:
    # Two components read the same repository with different keys: each check
    # verifies the signature with its own key, never reusing the other's result.
    sources = {
        **SOURCES,
        "repositories": {
            **SOURCES["repositories"],
            "ts-rhel-z": {**SOURCES["repositories"]["ts-rhel"], "key": "zabbly"},
        },
        "components": {
            "tailscale": {"default": {"source": "vendor_repo", "repo": "ts-rhel"}},
            "docker": {"default": {"source": "vendor_repo", "repo": "ts-rhel-z"}},
        },
    }
    repo = network()
    ts_repo(repo, TS_EL9, {"x86_64": ["1-1"], "aarch64": ["1-1"]})
    found = checks.package_findings(
        doc(
            {"tailscale": {"el-9": {"tailscale": "1-1"}}, "docker": {"el-9": {"tailscale": "1-1"}}}
        ),
        sources,
        CODENAMES,
        fetch=repo.fetch,
        verify=repo.verify,
        policy=quick(),
        verify_detached=verify_detached,
    )
    assert [f.where for f in found] == ["packages.docker.el-9", "packages.docker.el-9"]
    assert all("the signature does not verify with the key" in f.message for f in found)


def test_an_rpm_repository_signed_with_another_key_cannot_be_checked() -> None:
    repo = network()
    ts_repo(repo, TS_EL9, {"x86_64": ["1-1"], "aarch64": ["1-1"]}, key=OTHER)
    base = TS_EL9.format(arch="x86_64")
    # Each architecture's repomd.xml fails on its own URL: two findings.
    assert run_rpm(doc({"tailscale": {"el-9": {"tailscale": "1-1"}}}), repo) == [
        "error: packages.tailscale.el-9: cannot check the pin (x86_64):"
        f" {base}/repodata/repomd.xml: the signature does not verify with the key: BAD",
        "error: packages.tailscale.el-9: cannot check the pin (aarch64):"
        f" {TS_EL9.format(arch='aarch64')}/repodata/repomd.xml: the signature does not verify"
        " with the key: BAD",
    ]


def test_an_unsigned_rpm_repository_cannot_be_checked() -> None:
    repo = network()
    ts_repo(repo, TS_EL9, {"x86_64": ["1-1"], "aarch64": ["1-1"]})
    for arch in ("x86_64", "aarch64"):
        del repo.files[f"{TS_EL9.format(arch=arch)}/repodata/repomd.xml.asc"]
    found = run_rpm(doc({"tailscale": {"el-9": {"tailscale": "1-1"}}}), repo)
    assert len(found) == 2
    assert all("the repository is not read without one" in f for f in found), found
    assert all("repomd.xml.asc: HTTP 404" in f for f in found), found


def test_a_tampered_rpm_index_cannot_be_checked() -> None:
    repo = network()
    ts_repo(repo, TS_EL9, {"x86_64": ["1-1"], "aarch64": ["1-1"]})
    url = primary(repo, TS_EL9.format(arch="x86_64"))
    repo.files[url] += b"\0"
    (found,) = run_rpm(doc({"tailscale": {"el-9": {"tailscale": "1-1"}}}), repo)
    assert found.startswith(
        f"error: packages.tailscale.el-9: cannot check the pin (x86_64): {url} has sha256 "
    )


def test_an_rpm_release_falls_back_to_the_component_s_default_entry() -> None:
    repo = network()
    ts_repo(repo, "https://ts.example/rhel/10/{arch}", {"x86_64": ["1-1"], "aarch64": ["1-1"]})
    # el-10's group rhel_like has no entry: the default, ts-rhel, serves it.
    assert run_rpm(doc({"tailscale": {"el-10": {"tailscale": "1-1"}}}), repo) == []


def test_a_source_the_check_does_not_read_or_an_apt_repository_is_an_error() -> None:
    lock = doc(
        {
            # The RHEL-compatible releases' own repositories are not read.
            "incus": {"el-9": {"incus": "6.0.7-1.el9"}},
            "nvidia_driver": {"el-9": {"nvidia-driver": "580-1"}},
            "tailscale": {"fedora-43": {"tailscale": "1-1"}},
        }
    )
    sources = {
        **SOURCES,
        "components": {
            **SOURCES["components"],
            "nvidia_driver": {"default": {"source": "community", "packages": ["nvidia-driver"]}},
        },
    }
    assert [
        str(f)
        for f in checks.package_findings(
            lock, sources, CODENAMES, fetch=network().fetch, policy=quick()
        )
    ] == [
        "error: packages.incus.el-9: cannot check the pin: no package index is known for the"
        " distribution's repositories of el-9",
        "error: packages.nvidia_driver.el-9: cannot check the pin: no package index is known for"
        " source 'community' on el-9 (ansible/component-sources.yml)",
        "error: packages.tailscale.fedora-43: cannot check the pin: repository ts-deb is not an"
        " rpm repository",
    ]


# --- rpm releases: the distribution's repositories, metalinks, a vendor beside the distribution --

OPENSUSE_KEY = public_key_packet(b"opensuse")
SUSE_KEY = public_key_packet(b"suse")
BACKPORTS_KEY = public_key_packet(b"opensuse backports")
CUDA9_KEY = public_key_packet(b"cuda rhel9")
EPEL9_KEY = public_key_packet(b"epel 9")
NV_SUSE_KEY = public_key_packet(b"nvidia opensuse")
MORE_KEYS = {
    "opensuse": OPENSUSE_KEY,
    "suse": SUSE_KEY,
    "opensuse-backports": BACKPORTS_KEY,
    "cuda-9": CUDA9_KEY,
    "epel-9": EPEL9_KEY,
    "nv-suse": NV_SUSE_KEY,
}
LEAP156 = {
    "sle": f"{checks.OPENSUSE}/update/leap/15.6/sle",
    "backports": f"{checks.OPENSUSE}/update/leap/15.6/backports",
    "update": f"{checks.OPENSUSE}/update/leap/15.6/oss",
    "oss": f"{checks.OPENSUSE}/distribution/leap/15.6/repo/oss",
}
LEAP160 = f"{checks.OPENSUSE}/distribution/leap/16.0/repo/oss"
CUDA = "https://cuda.example/rhel{major}/{cuda_arch}"
EPEL_METALINK = checks.METALINK_SERVICE + "repo=epel-{major}&arch=$basearch"
NV_SUSE = "https://nv.example/opensuse/{opensuse_release}"
MORE_SOURCES: dict[str, Any] = {
    "repositories": {
        **SOURCES["repositories"],
        "cuda": {"type": "rpm", "key": "cuda-{major}", "baseurl": CUDA},
        "epel": {"type": "rpm", "key": "epel-{major}", "metalink": EPEL_METALINK},
        "nv-suse": {"type": "rpm", "key": "nv-suse", "baseurl": NV_SUSE},
    },
    "components": {
        **SOURCES["components"],
        "docker": {"default": {"source": "distro", "packages": ["docker", "docker-compose"]}},
        "nvidia_driver": {
            "default": {"source": "distro", "packages": []},
            "rhel_like": {
                "source": "vendor_repo",
                "repo": "cuda",
                "extra_repos": ["epel"],
                "packages": ["kmod-nvidia-open-dkms", "dkms"],
            },
            "opensuse": {
                "source": "vendor_repo",
                "repo": "nv-suse",
                "packages": ["kmp", "nvidia-compute-G06"],
                "distro_packages": ["kmp"],
            },
        },
    },
}


def more_doc(packages_section: Mapping[str, Any]) -> dict[str, Any]:
    lock = doc(packages_section)
    for name, key in MORE_KEYS.items():
        lock["repository_keys"]["keys"][name] = {
            "urls": [f"https://key.example/{name}.gpg"],
            "fingerprint": fp(key),
        }
    return lock


def more_network() -> Repo:
    repo = network()
    for name, key in MORE_KEYS.items():
        repo.files[f"https://key.example/{name}.gpg"] = key
    return repo


def run_more(lock: Mapping[str, Any], repo: Repo) -> list[str]:
    return [
        str(f)
        for f in checks.package_findings(
            lock,
            MORE_SOURCES,
            CODENAMES,
            fetch=repo.fetch,
            verify=repo.verify,
            read_file=lambda path: UBUNTU,
            policy=quick(),
            verify_detached=verify_detached,
        )
    ]


def both(*versions: str) -> dict[str, list[str]]:
    """A package of one multi-architecture repository: its builds for both architectures."""
    return {"x86_64": list(versions), "aarch64": list(versions)}


def leap156(repo: Repo, *, sle_key: bytes = SUSE_KEY) -> None:
    repo.files.update(rpm_repo(sle_key, LEAP156["sle"], {"docker": both("28.5.1_ce-1")}, "x"))
    repo.files.update(rpm_repo(BACKPORTS_KEY, LEAP156["backports"], {"incus": both("6.8-5")}, "x"))
    repo.files.update(rpm_repo(OPENSUSE_KEY, LEAP156["update"], {"other": both("1-1")}, "x"))
    repo.files.update(
        rpm_repo(
            OPENSUSE_KEY,
            LEAP156["oss"],
            {"docker": both("24.0.7_ce-1"), "docker-compose": both("2.22.0-1")},
            "x",
        )
    )


def test_a_leap_distribution_pin_is_found_in_its_default_repositories_each_read_once() -> None:
    repo = more_network()
    leap156(repo)
    lock = more_doc(
        {"docker": {"opensuse-leap-15.6": {"docker": "28.5.1_ce-1", "docker-compose": "2.22.0-1"}}}
    )
    assert run_more(lock, repo) == []
    # One repository serves every architecture: each index is read once, each
    # repomd.xml checked with the key that signs it.
    for base in LEAP156.values():
        assert repo.fetched.count(primary(repo, base)) == 1
        assert repo.fetched.count(f"{base}/repodata/repomd.xml.asc") == 1
    assert repo.fetched.count("https://key.example/suse.gpg") == 1


def test_a_leap_distribution_pin_in_none_of_its_repositories_names_each_index_read() -> None:
    repo = more_network()
    leap156(repo)
    (x86, arm) = run_more(more_doc({"docker": {"opensuse-leap-15.6": {"docker": "29-1"}}}), repo)
    read = ", ".join(primary(repo, base) for base in LEAP156.values())
    assert x86 == (
        f"error: packages.docker.opensuse-leap-15.6: docker 29-1 is in none of {read},"
        " so zypper cannot install it; renew the pin (docs/how-to/update-versions.md)"
    )
    assert arm.startswith("error: packages.docker.opensuse-leap-15.6: docker (aarch64) 29-1 ")


def test_a_leap_repository_signed_with_another_key_than_the_lock_s_cannot_be_checked() -> None:
    repo = more_network()
    leap156(repo, sle_key=OPENSUSE_KEY)
    found = run_more(more_doc({"docker": {"opensuse-leap-15.6": {"docker": "28.5.1_ce-1"}}}), repo)
    assert found == [
        "error: packages.docker.opensuse-leap-15.6: cannot check the pin:"
        f" {LEAP156['sle']}/repodata/repomd.xml: the signature does not verify with the key: BAD"
    ]


def fedora_repo(repo: Repo, name: str, arch: str, versions: list[str], mirrors: int = 2) -> str:
    """A Fedora repository on ``mirrors`` mirrors with its metalink; the first mirror is stale."""
    bases = [f"https://mirror{i}.example/{name}/{arch}" for i in range(mirrors)]
    for base in bases:
        repo.files.update(rpm_repo(b"unsigned", base, {"incus": versions}, arch, signed=False))
    current = repo.files[f"{bases[-1]}/repodata/repomd.xml"]
    repo.files[f"{bases[0]}/repodata/repomd.xml"] = b"<repomd>an older copy</repomd>"
    url = checks.FEDORA_METALINK.format(repo=name, arch=arch)
    repo.files[url] = metalink([current], [f"{b}/repodata/repomd.xml" for b in bases])
    return bases[-1]


def test_a_fedora_distribution_pin_is_read_through_the_metalink_updates_first() -> None:
    repo = more_network()
    for arch in ("x86_64", "aarch64"):
        fedora_repo(repo, "updates-released-f44", arch, ["6.23-3.fc44"])
        fedora_repo(repo, "fedora-44", arch, ["6.19.1-2.fc44"])
    assert run_more(more_doc({"incus": {"fedora-44": {"incus": "6.23-3.fc44"}}}), repo) == []
    # Found in the updates: the release repository is not read.
    assert not any("fedora-44&" in u for u in repo.fetched)
    assert run_more(more_doc({"incus": {"fedora-44": {"incus": "6.19.1-2.fc44"}}}), repo) == []


def test_a_fedora_repository_no_mirror_of_which_the_metalink_states_cannot_be_checked() -> None:
    repo = more_network()
    for arch in ("x86_64", "aarch64"):
        base = fedora_repo(repo, "updates-released-f44", arch, ["6.23-3.fc44"])
        repo.files[f"{base}/repodata/repomd.xml"] = b"<repomd>tampered</repomd>"
    found = run_more(more_doc({"incus": {"fedora-44": {"incus": "6.23-3.fc44"}}}), repo)
    # Each architecture's metalink fails on its own: one finding each.
    assert [f.split(" (https://mirror", 1)[0] for f in found] == [
        "error: packages.incus.fedora-44: cannot check the pin (x86_64): "
        f"{checks.FEDORA_METALINK.format(repo='updates-released-f44', arch='x86_64')}:"
        " no mirror tried serves a repomd.xml the metalink states",
        "error: packages.incus.fedora-44: cannot check the pin (aarch64): "
        f"{checks.FEDORA_METALINK.format(repo='updates-released-f44', arch='aarch64')}:"
        " no mirror tried serves a repomd.xml the metalink states",
    ]


def test_a_vendor_repository_per_major_release_and_a_metalink_one_beside_it() -> None:
    repo = more_network()
    for arch, cuda_arch in (("x86_64", "x86_64"), ("aarch64", "sbsa")):
        repo.files.update(
            rpm_repo(
                CUDA9_KEY,
                CUDA.format(major=9, cuda_arch=cuda_arch),
                {"kmod-nvidia-open-dkms": ["3:580.196.07-1.el9"]},
                arch,
            )
        )
        bases = [f"https://epel.example/9/{arch}"]
        repo.files.update(rpm_repo(b"unsigned", bases[0], {"dkms": ["3.4.4-1.el9"]}, arch))
        repo.files[EPEL_METALINK.format(major=9).replace("$basearch", arch)] = metalink(
            [repo.files[f"{bases[0]}/repodata/repomd.xml"]], [f"{bases[0]}/repodata/repomd.xml"]
        )
    pin = {"kmod-nvidia-open-dkms": "3:580.196.07-1.el9", "dkms": "3.4.4-1.el9"}
    assert run_more(more_doc({"nvidia_driver": {"el-9": pin}}), repo) == []
    # aarch64 is NVIDIA's sbsa, the key the one of the release's major version.
    assert f"{CUDA.format(major=9, cuda_arch='sbsa')}/repodata/repomd.xml.asc" in repo.fetched
    assert "https://key.example/cuda-9.gpg" in repo.fetched


def nv_suse(repo: Repo) -> None:
    repo.files.update(
        rpm_repo(
            NV_SUSE_KEY,
            NV_SUSE.format(opensuse_release="leap/16.0"),
            {"nvidia-compute-G06": both("580.196.07-1")},
            "x",
        )
    )
    repo.files.update(rpm_repo(OPENSUSE_KEY, LEAP160, {"kmp": both("580.196.07_k6.12-1")}, "x"))


def test_a_vendor_component_with_distribution_packages_reads_the_distribution_after_it() -> None:
    repo = more_network()
    nv_suse(repo)
    pin = {"kmp": "580.196.07_k6.12-1", "nvidia-compute-G06": "580.196.07-1"}
    assert run_more(more_doc({"nvidia_driver": {"opensuse-leap-16.0": pin}}), repo) == []
    assert primary(repo, LEAP160) in repo.fetched


def test_a_vendor_component_without_distribution_packages_reads_only_its_repositories() -> None:
    repo = more_network()
    nv_suse(repo)
    sources = MORE_SOURCES["components"]["nvidia_driver"]["opensuse"]
    del sources["distro_packages"]
    try:
        found = run_more(
            more_doc({"nvidia_driver": {"opensuse-leap-16.0": {"kmp": "580.196.07_k6.12-1"}}}),
            repo,
        )
    finally:
        sources["distro_packages"] = ["kmp"]
    assert len(found) == 2
    assert all(" is not in https://nv.example/opensuse/leap/16.0/" in f for f in found), found
    assert not any(LEAP160 in u for u in repo.fetched)


KMP_SOURCES: dict[str, Any] = {
    **MORE_SOURCES,
    "components": {
        **MORE_SOURCES["components"],
        "nvidia_driver": {
            **MORE_SOURCES["components"]["nvidia_driver"],
            "opensuse": {
                **MORE_SOURCES["components"]["nvidia_driver"]["opensuse"],
                "kernel_symbols": {"module": "kmp", "kernel": "kernel-default"},
            },
        },
    },
}
KMP_PIN = {"kmp": "580.196.07_k6.12-1", "nvidia-compute-G06": "580.196.07-1"}


def kmp_world(repo: Repo) -> None:
    """Leap 16.0's kmp requires two symbols; kernel 6.12-1.1 lacks one, 6.12-5.1 on has both."""
    nv_suse(repo)
    needs = {"ksym(default:a)": "0000000a", "ksym(default:b)": "0000000b"}
    symbols: dict[Any, Any] = {}
    for arch in ("x86_64", "aarch64"):
        symbols[("kmp", arch, KMP_PIN["kmp"])] = ("requires", needs)
        symbols[("kernel-default", arch, "6.12-1.1")] = (
            "provides",
            {"ksym(default:a)": "0000000a"},
        )
        symbols[("kernel-default", arch, "6.12-5.1")] = ("provides", needs)
        symbols[("kernel-default", arch, "6.12-9.1")] = ("provides", needs)
    listed = {
        "kmp": both(KMP_PIN["kmp"]),
        "kernel-default": both("6.12-1.1", "6.12-5.1", "6.12-9.1"),
    }
    for url in [u for u in repo.files if u.startswith(f"{LEAP160}/repodata/")]:
        del repo.files[url]
    repo.files.update(rpm_repo(OPENSUSE_KEY, LEAP160, listed, "x", symbols=symbols))


def kmp_lock(floors: Mapping[str, str]) -> dict[str, Any]:
    lock = more_doc({"nvidia_driver": {"opensuse-leap-16.0": KMP_PIN}})
    lock[checks.KERNEL_FLOORS] = {
        "verified_on": "2026-12-10",
        "source": "test",
        "releases": {"opensuse-leap-16.0": {"kernel-default": dict(floors)}},
    }
    return lock


def run_kmp(lock: Mapping[str, Any], repo: Repo) -> list[str]:
    return [
        str(f)
        for f in checks.package_findings(
            lock,
            KMP_SOURCES,
            CODENAMES,
            fetch=repo.fetch,
            verify=repo.verify,
            read_file=lambda path: UBUNTU,
            policy=quick(),
            verify_detached=verify_detached,
        )
    ]


def test_the_oldest_kernel_of_a_kmp_is_recomputed_from_the_signed_index() -> None:
    repo = more_network()
    kmp_world(repo)
    assert run_kmp(kmp_lock({"x86_64": "6.12-5.1", "aarch64": "6.12-5.1"}), repo) == []
    # The index, which serves both architectures, is read once.
    assert repo.fetched.count(primary(repo, LEAP160)) == 1
    found = run_kmp(kmp_lock({"x86_64": "6.12-9.1", "aarch64": "6.12-1.1"}), repo)
    assert found == [
        "error: nvidia_driver_kernels.releases.opensuse-leap-16.0.kernel-default.x86_64: the lock"
        " names 6.12-9.1; the oldest kernel-default build from which on every build"
        " provides every kernel symbol kmp 580.196.07_k6.12-1 requires is 6.12-5.1",
        "error: nvidia_driver_kernels.releases.opensuse-leap-16.0.kernel-default.aarch64: the lock"
        " names 6.12-1.1; the oldest kernel-default build from which on every build"
        " provides every kernel symbol kmp 580.196.07_k6.12-1 requires is 6.12-5.1",
    ]


def test_an_oldest_kernel_whose_index_cannot_be_read_cannot_be_checked() -> None:
    repo = more_network()
    kmp_world(repo)
    gone = primary(repo, LEAP160)
    del repo.files[gone]
    found = run_kmp(kmp_lock({"x86_64": "6.12-5.1", "aarch64": "6.12-5.1"}), repo)
    kernel = [f for f in found if "nvidia_driver_kernels" in f]
    assert len(kernel) == 2
    assert all(": cannot check the oldest kernel: " in f for f in kernel), kernel
    # The kmp pin and both floors share the index: it was asked for once.
    assert repo.fetched.count(gone) == 1


def test_the_lock_names_an_oldest_kernel_exactly_where_a_kmp_pin_needs_it() -> None:
    floors = {"x86_64": "6.12-5.1", "aarch64": "6.12-5.1"}
    assert checks.kernel_floor_coverage_findings(kmp_lock(floors), KMP_SOURCES) == []
    missing = kmp_lock(floors)
    del missing[checks.KERNEL_FLOORS]["releases"]["opensuse-leap-16.0"]
    extra = kmp_lock(floors)
    extra[checks.KERNEL_FLOORS]["releases"]["opensuse-leap-15.6"] = {"kernel-default": floors}
    one_arch = kmp_lock({"x86_64": "6.12-5.1"})
    other_kernel = kmp_lock(floors)
    other_kernel[checks.KERNEL_FLOORS]["releases"]["opensuse-leap-16.0"] = {"kernel-64kb": floors}
    marked = kmp_lock(floors)
    marked["packages"]["nvidia_driver"]["opensuse-leap-16.0"] = "TODO(verify)"
    where = "nvidia_driver_kernels.releases.opensuse-leap-1"
    assert [str(f) for f in checks.kernel_floor_coverage_findings(missing, KMP_SOURCES)] == [
        f"error: {where}6.0: missing: the oldest kernel-default build from which on every build"
        " provides every kernel symbol the pinned module requires, for x86_64 and aarch64"
        " (make lock-pins)"
    ]
    assert [str(f) for f in checks.kernel_floor_coverage_findings(extra, KMP_SOURCES)] == [
        f"error: {where}5.6: no verified NVIDIA driver pin of this release comes from a source"
        " with kernel_symbols (ansible/component-sources.yml); remove it"
    ]
    for lock in (one_arch, other_kernel):
        (finding,) = checks.kernel_floor_coverage_findings(lock, KMP_SOURCES)
        assert str(finding).startswith(f"error: {where}6.0: must name kernel-default with a")
    # A release the lock leaves unverified needs none; a source without
    # kernel_symbols none either.
    assert [str(f) for f in checks.kernel_floor_coverage_findings(marked, KMP_SOURCES)] == [
        f"error: {where}6.0: no verified NVIDIA driver pin of this release comes from a source"
        " with kernel_symbols (ansible/component-sources.yml); remove it"
    ]
    assert len(checks.kernel_floor_coverage_findings(kmp_lock(floors), MORE_SOURCES)) == 1


def test_an_oldest_kernel_section_of_another_shape_is_missing_not_a_crash(tmp_path: Path) -> None:
    floors = {"x86_64": "6.12-5.1", "aarch64": "6.12-5.1"}
    listed_pins = kmp_lock(floors)
    listed_pins["packages"]["nvidia_driver"] = ["a list"]
    assert checks.kernel_floor_coverage_findings(listed_pins, KMP_SOURCES)[0].where.endswith("16.0")
    for shape in (["a list"], {"releases": "text"}, None):
        lock = kmp_lock(floors)
        lock[checks.KERNEL_FLOORS] = shape
        (finding,) = checks.kernel_floor_coverage_findings(lock, KMP_SOURCES)
        assert "opensuse-leap-16.0: missing: " in str(finding)
        # Online, nothing to recompute; the coverage finding names it.
        repo = more_network()
        kmp_world(repo)
        assert run_kmp(lock, repo) == []
    # The CLI blames the sources file only for what fails in it.
    (finding,) = cli._kernel_floor_coverage(kmp_lock(floors), tmp_path)
    assert str(finding).startswith(
        "error: nvidia_driver_kernels: cannot read ansible/component-sources.yml: FileNotFoundError"
    )


@pytest.mark.parametrize(
    ("release", "expected"),
    [
        ("fedora-43", ("fedora", {"major": "43", "opensuse_release": ""})),
        ("el-10", ("rhel_like", {"major": "10", "opensuse_release": ""})),
        ("opensuse-leap-16.0", ("opensuse", {"major": "16", "opensuse_release": "leap/16.0"})),
        ("ubuntu-24.04", None),
        ("el-x", None),
        ("arch", None),
    ],
)
def test_the_rpm_release_keys_of_the_lock(release: str, expected: Any) -> None:
    assert checks.rpm_release(release) == expected


# --- the real lock and the command -------------------------------------------------------------


def real(path: str) -> Any:
    return yaml.safe_load((ROOT / path).read_text())


def test_every_verified_package_pin_of_the_lock_has_an_index_to_check() -> None:
    lock = checks.load(ROOT / "versions.lock.yml")
    sources = real("ansible/component-sources.yml")
    codenames = checks.apt_codenames(real("ansible/roles/platform_facts/vars/debian.yml"))

    def unreachable(url: str) -> bytes:
        raise net.FetchError(f"{url}: offline")

    found = checks.package_findings(
        lock, sources, codenames, fetch=unreachable, read_file=lambda p: UBUNTU, policy=quick()
    )
    pins = {
        f"packages.{component}.{release}"
        for component, releases in lock["packages"].items()
        if isinstance(releases, dict)
        for release, pin in releases.items()
        if (release in codenames or checks.rpm_release(release) is not None)
        and isinstance(pin, dict)
        and any(checks.MARKER_RE.search(str(v)) is None for v in pin.values())
    }
    floors = {
        f"{checks.KERNEL_FLOORS}.releases.{release}.{kernel}.{arch}"
        for release, kernels in lock[checks.KERNEL_FLOORS]["releases"].items()
        for kernel, by_arch in kernels.items()
        for arch in by_arch
    }
    # Every one of them reaches a download: none is left without an index.
    assert {f.where for f in found} == pins | floors
    assert all(": offline" in f.message for f in found), [str(f) for f in found]
    assert {
        "packages.incus.ubuntu-24.04",
        "packages.nvidia_driver.ubuntu-24.04",
        "packages.docker.fedora-43",
        "packages.nvidia_container_toolkit.opensuse-leap-16.0",
        "packages.tailscale.el-10",
    } <= pins
    assert f"{checks.KERNEL_FLOORS}.releases.opensuse-leap-16.0.kernel-default.x86_64" in floors


def test_the_lock_check_runs_the_package_check_with_the_tree_s_sources(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def fake(lock: Any, sources: Any, codenames: Any) -> list[checks.Finding]:
        seen.update(sources=sources, codenames=codenames)
        return [checks.Finding(checks.ERROR, "packages.incus.ubuntu-24.04", "gone")]

    monkeypatch.setattr(checks, "package_findings", fake)
    assert (
        cli.main(
            [
                "check",
                "--lock",
                str(ROOT / "versions.lock.yml"),
                "--only",
                "packages",
                "--skip-markers",
            ]
        )
        == 1
    )
    assert seen["sources"] == real("ansible/component-sources.yml")
    assert seen["codenames"]["ubuntu-24.04"] == "noble"
    assert "error: packages.incus.ubuntu-24.04: gone" in capsys.readouterr().out


def test_the_lock_check_fails_when_the_sources_cannot_be_read(tmp_path: Path) -> None:
    findings = cli._package_findings({}, tmp_path)
    assert [f.where for f in findings] == ["packages"]
    assert findings[0].severity == checks.ERROR
    assert findings[0].message.startswith("cannot read the sources: ")


def test_packages_is_a_category_every_lock_check_runs() -> None:
    assert "packages" in cli.CATEGORIES
    makefile = (ROOT / "Makefile").read_text()
    for target in ("lock-check:", "lock-check-without-markers:"):
        recipe = makefile.split(f"\n{target}", 1)[1].split("\n\n", 1)[0]
        assert "--only" not in recipe, target


# --- after the first review --------------------------------------------------------------------


def armored(packet: bytes) -> bytes:
    import base64  # noqa: PLC0415 - only here

    begin, end = (
        "-----BEGIN PGP PUBLIC" + " KEY BLOCK-----",
        "-----END PGP PUBLIC" + " KEY BLOCK-----",
    )
    return f"{begin}\n\n{base64.b64encode(packet).decode()}\n{end}\n".encode()


def test_an_armored_vendor_key_is_dearmored_for_the_check() -> None:
    repo = network()
    repo.files["https://key.example/zabbly.gpg"] = armored(ZABBLY)
    zabbly(repo, ["1"])
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == []


def test_a_sha512_mismatch_fails_and_neither_a_404_nor_a_mismatch_is_tried_again() -> None:
    repo = network()
    base = CTK_URI.format(deb_arch="amd64")
    for apt_arch in ("amd64", "arm64"):
        repo.add(
            CTK,
            CTK_URI.format(deb_arch=apt_arch),
            {"": {"tk": ["1"]}},
            hashes=("SHA512",),
            name="Packages.xz",
            arch=apt_arch,
        )
    repo.files[f"{base}/Packages.xz"] = lzma.compress(packages({"tk": ["1", "2"]}))
    found = run(doc({"nvidia_container_toolkit": {"ubuntu-24.04": {"tk": "1"}}}), repo)
    assert len(found) == 1
    assert f"cannot check the pin (x86_64): {base}/Packages.xz has SHA512 " in found[0]
    assert repo.fetched.count(f"{base}/Packages.xz") == 1
    repo = network()
    zabbly(repo, ["1"])
    del repo.files[NOBLE_INDEX]
    run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo)
    assert repo.fetched.count(NOBLE_INDEX) == 1


def test_every_component_of_a_vendor_repository_is_read() -> None:
    sources = {
        **SOURCES,
        "repositories": {
            **SOURCES["repositories"],
            "zabbly": {**SOURCES["repositories"]["zabbly"], "components": ["main", "extra"]},
        },
    }
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {
            index: versions
            for arch in ("amd64", "arm64")
            for index, versions in (
                (f"main/binary-{arch}/", {"incus": ["1"]}),
                (f"extra/binary-{arch}/", {"incus-ui": ["2"]}),
            )
        },
        components="main extra",
    )
    found = checks.package_findings(
        doc({"incus": {"ubuntu-24.04": {"incus": "1", "incus-ui": "2"}}}),
        sources,
        CODENAMES,
        fetch=repo.fetch,
        verify=repo.verify,
        policy=quick(),
    )
    assert found == []
    assert f"{ZABBLY_NOBLE}/extra/binary-amd64/Packages.gz" in repo.fetched


def test_a_release_file_is_trusted_only_for_the_key_it_was_checked_with() -> None:
    # Two sources on one base with different keys: the second is checked with
    # its own key, not trusted on the first one's check.
    sources = {
        **SOURCES,
        "repositories": {
            **SOURCES["repositories"],
            "same-base": {**SOURCES["repositories"]["zabbly"], "key": "ctk"},
        },
        "components": {
            **SOURCES["components"],
            "tailscale": {"ubuntu": {"source": "vendor_repo", "repo": "same-base"}},
        },
    }
    repo = network()
    zabbly(repo, ["1"])
    found = checks.package_findings(
        doc(
            {
                "incus": {"ubuntu-24.04": {"incus": "1"}},
                "tailscale": {"ubuntu-24.04": {"incus": "1"}},
            }
        ),
        sources,
        CODENAMES,
        fetch=repo.fetch,
        verify=repo.verify,
        policy=quick(),
    )
    assert [str(f) for f in found] == [
        "error: packages.tailscale.ubuntu-24.04: cannot check the pin:"
        f" {ZABBLY_NOBLE}/InRelease: the signature does not verify with the key: BAD"
    ]


@pytest.mark.parametrize(
    "broken",
    [b"not gzip", gzip.compress(b"")[:10] + b"\xff" * 16],
    ids=["not-gzip", "corrupt-deflate-stream"],
)
def test_a_corrupt_index_fails_the_pin_without_ending_the_check(broken: bytes) -> None:
    repo = network()
    zabbly(repo, ["1"])
    zabbly(repo, ["1"], "trixie")
    release = repo.files[f"{ZABBLY_NOBLE}/InRelease"].decode()
    good = hashlib.sha256(repo.files[NOBLE_INDEX]).hexdigest()
    repo.files[f"{ZABBLY_NOBLE}/InRelease"] = release.replace(
        good, hashlib.sha256(broken).hexdigest()
    ).encode()
    repo.files[NOBLE_INDEX] = broken
    lock = doc({"incus": {"ubuntu-24.04": {"incus": "1"}, "debian-13": {"incus": "1"}}})
    found = run(lock, repo)
    assert len(found) == 1
    assert found[0].startswith(
        "error: packages.incus.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {NOBLE_INDEX} cannot be read: "
    )
    # The check went on to the next release, which passed.
    assert f"{ZABBLY_URI}/dists/trixie/main/binary-amd64/Packages.gz" in repo.fetched


def test_a_key_the_lock_does_not_have_fails_the_pin_without_ending_the_check() -> None:
    lock = doc({"incus": {"ubuntu-24.04": {"incus": "1"}}})
    del lock["repository_keys"]["keys"]["zabbly"]
    assert run(lock, network()) == [
        "error: packages.incus.ubuntu-24.04: cannot check the pin: KeyError: 'zabbly'"
    ]


# --- Valid-Until and flat repositories of every architecture -------------------------------------

NOW = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    ("valid_until", "refused"),
    [
        ("Sat, 28 Nov 2026 11:59:59 UTC", "Valid-Until Sat, 28 Nov 2026 11:59:59 UTC has passed"),
        ("Sat, 28 Nov 2026 12:00:00 UTC", "Valid-Until Sat, 28 Nov 2026 12:00:00 UTC has passed"),
        ("Sun, 29 Nov 2026 12:00:00 UTC", ""),
        ("Sun, 29 Nov 2026 12:00:00 +0000", ""),
        ("next week", "Valid-Until 'next week' is not a date"),
    ],
)
def test_a_release_file_past_its_valid_until_is_refused(valid_until: str, refused: str) -> None:
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {f"main/binary-{arch}/": {"incus": ["1"]} for arch in ("amd64", "arm64")},
        components="main",
        extra=f"Valid-Until: {valid_until}\n",
    )
    found = run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo, now=lambda: NOW)
    if not refused:
        assert found == []
        return
    # Refused once (both architectures read the one release file), before any index.
    assert len(found) == 1, found
    assert found[0].startswith(
        f"error: packages.incus.ubuntu-24.04: cannot check the pin: {ZABBLY_NOBLE}/InRelease: "
    )
    assert refused in found[0]
    assert NOBLE_INDEX not in repo.fetched


def test_only_the_signed_valid_until_counts() -> None:
    # gpgv ignores text outside the signed block: a Valid-Until put there decides nothing.
    repo = network()
    zabbly(repo, ["1"])
    release = f"{ZABBLY_NOBLE}/InRelease"
    repo.files[release] = b"Valid-Until: Sat, 01 Jan 2000 00:00:00 UTC\n\n" + repo.files[release]
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo, now=lambda: NOW) == []


FLAT_URI = "https://flat.example/repo"


def test_a_flat_repository_of_every_architecture_answers_for_each_architecture() -> None:
    # One index for every architecture (no {deb_arch} in its URI): a version
    # built for amd64 alone does not install on arm64.
    sources = {
        **SOURCES,
        "repositories": {
            **SOURCES["repositories"],
            "flat": {"type": "apt", "key": "ctk", "uri": FLAT_URI, "suite": "/", "components": []},
        },
        "components": {
            **SOURCES["components"],
            "tailscale": {"ubuntu": {"source": "vendor_repo", "repo": "flat"}},
        },
    }
    repo = network()
    repo.add(
        CTK,
        FLAT_URI,
        {"": {"ts": {"amd64": ["2", "1"], "arm64": ["1"]}, "ts-docs": {"all": ["1"]}}},
    )

    def check(pin: Mapping[str, Any]) -> list[str]:
        return [
            str(f)
            for f in checks.package_findings(
                doc({"tailscale": {"ubuntu-24.04": pin}}),
                sources,
                CODENAMES,
                fetch=network_with(repo).fetch,
                verify=repo.verify,
                policy=quick(),
            )
        ]

    assert check({"ts": "1", "ts-docs": "1"}) == []
    assert check({"ts": "2"}) == [
        gone("tailscale.ubuntu-24.04", "ts (aarch64)", "2", f"{FLAT_URI}/Packages.gz")
    ]
    assert check({"ts": {"x86_64": "2", "aarch64": "1"}}) == []
    assert check({"ts": {"x86_64": "1", "aarch64": "2"}}) == [
        gone("tailscale.ubuntu-24.04", "ts (aarch64)", "2", f"{FLAT_URI}/Packages.gz")
    ]


def test_an_index_keeps_only_the_packages_of_the_architecture_asked() -> None:
    listed = [
        {"Package": "a", "Version": "1", "Architecture": "amd64"},
        {"Package": "a", "Version": "2", "Architecture": "arm64"},
        {"Package": "b", "Version": "1", "Architecture": "all"},
        {"Package": "c", "Version": "1"},
    ]
    assert [p["Version"] + p["Package"] for p in aptindex.of_arch(listed, "arm64")] == [
        "2a",
        "1b",
        "1c",
    ]


@pytest.mark.parametrize(
    ("valid_until", "passed"),
    [("Sat, 28 Nov 2026 11:59:59 -0000", True), ("Sat, 28 Nov 2026 12:00:01 -0000", False)],
)
def test_a_valid_until_without_a_zone_is_read_as_utc(valid_until: str, passed: bool) -> None:
    # "-0000" is RFC 2822's date of unknown zone: Python reads it without one.
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {f"main/binary-{arch}/": {"incus": ["1"]} for arch in ("amd64", "arm64")},
        components="main",
        extra=f"Valid-Until: {valid_until}\n",
    )
    found = run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo, now=lambda: NOW)
    assert found == (
        [
            f"error: packages.incus.ubuntu-24.04: cannot check the pin: {ZABBLY_NOBLE}/InRelease:"
            f" Valid-Until {valid_until} has passed: a stale release file (a mirror out of date,"
            " or an old one served again)"
        ]
        if passed
        else []
    )


def test_a_field_name_counts_in_any_case() -> None:
    # apt compares field names without case: a lower-case valid-until still dates the file.
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {f"main/binary-{arch}/": {"incus": ["1"]} for arch in ("amd64", "arm64")},
        components="main",
        extra="valid-until: Thu, 01 Jan 2026 00:00:00 UTC\n",
    )
    (found,) = run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo, now=lambda: NOW)
    assert "Valid-Until Thu, 01 Jan 2026 00:00:00 UTC has passed" in found
    index = [
        {"Package": "a", "architecture": "arm64"},
        {"Package": "b", "ARCHITECTURE": "all"},
        {"Package": "c"},
    ]
    assert [p["Package"] for p in aptindex.of_arch(index, "amd64")] == ["b", "c"]
    assert [p["Package"] for p in aptindex.of_arch(index, "arm64")] == ["a", "b", "c"]


@pytest.mark.parametrize(
    "pin",
    [
        # A version per architecture: both fail alike.
        {"incus": {"x86_64": "1", "aarch64": "2"}},
        # x86_64 has only a package's one version, aarch64 both kinds.
        {"incus": {"x86_64": "TODO(verify)", "aarch64": "2"}, "incus-client": "1"},
    ],
)
def test_one_failure_of_every_architecture_is_reported_once_for_the_whole_pin(
    pin: dict[str, Any],
) -> None:
    repo = network()
    repo.add(
        OTHER,
        ZABBLY_NOBLE,
        {f"main/binary-{arch}/": {"incus": ["1"]} for arch in ("amd64", "arm64")},
        components="main",
    )
    assert run(doc({"incus": {"ubuntu-24.04": pin}}), repo) == [
        f"error: packages.incus.ubuntu-24.04: cannot check the pin: {ZABBLY_NOBLE}/InRelease:"
        " the signature does not verify with the key: BAD"
    ]


def test_a_failure_of_one_architecture_names_it() -> None:
    repo = network()
    zabbly(repo, ["1"])
    repo.files.pop(NOBLE_ARM64)
    assert run(
        doc({"incus": {"ubuntu-24.04": {"incus": {"x86_64": "1", "aarch64": "1"}}}}), repo
    ) == [
        f"error: packages.incus.ubuntu-24.04: cannot check the pin (aarch64): {NOBLE_ARM64}:"
        " HTTP 404"
    ]


@pytest.mark.parametrize("second", ["valid-until", "Valid-Until"])
def test_a_release_file_naming_a_field_twice_is_refused(second: str) -> None:
    # The later date would hide behind the earlier one, or the other way round.
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {f"main/binary-{arch}/": {"incus": ["1"]} for arch in ("amd64", "arm64")},
        components="main",
        extra=(
            f"Valid-Until: Sun, 29 Nov 2026 12:00:00 UTC\n{second}: Thu, 01 Jan 2026 00:00:00 UTC\n"
        ),
    )
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo, now=lambda: NOW) == [
        f"error: packages.incus.ubuntu-24.04: cannot check the pin: {ZABBLY_NOBLE}/InRelease:"
        f" a paragraph names the field '{second}' twice"
    ]
    assert NOBLE_INDEX not in repo.fetched


def test_an_index_paragraph_naming_a_field_twice_is_refused() -> None:
    index = b"Package: incus\nVersion: 1\nArchitecture: arm64\narchitecture: amd64\n"
    with pytest.raises(aptindex.AptIndexError, match="names the field 'architecture' twice"):
        list(aptindex.paragraphs(index.decode()))
    repo = network()
    zabbly(repo, ["1"])
    # The amd64 index replaced, its hash in the signed release file with it.
    old, new = repo.files[NOBLE_INDEX], gzip.compress(index, mtime=0)
    release = f"{ZABBLY_NOBLE}/InRelease"
    stated = f"{hashlib.sha256(old).hexdigest()} {len(old)} ".encode()
    assert repo.files[release].count(stated) == 1
    repo.files[release] = repo.files[release].replace(
        stated, f"{hashlib.sha256(new).hexdigest()} {len(new)} ".encode()
    )
    repo.files[NOBLE_INDEX] = new
    assert run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo) == [
        "error: packages.incus.ubuntu-24.04: cannot check the pin (x86_64):"
        f" {NOBLE_INDEX}: a paragraph names the field 'architecture' twice"
    ]


def test_a_field_name_with_spaces_before_its_colon_counts() -> None:
    repo = network()
    repo.add(
        ZABBLY,
        ZABBLY_NOBLE,
        {f"main/binary-{arch}/": {"incus": ["1"]} for arch in ("amd64", "arm64")},
        components="main",
        extra="Valid-Until : Thu, 01 Jan 2026 00:00:00 UTC\n",
    )
    (found,) = run(doc({"incus": {"ubuntu-24.04": {"incus": "1"}}}), repo, now=lambda: NOW)
    assert "Valid-Until Thu, 01 Jan 2026 00:00:00 UTC has passed" in found


def test_a_metalink_is_read_only_from_fedoras_service() -> None:
    repo = {"type": "rpm", "key": "k", "metalink": "https://mirrors.example/metalink?repo=x"}
    with pytest.raises(rpmindex.RpmIndexError, match="a metalink is read only from"):
        checks.vendor_rpm_repository("odd", repo, "el-9", "x86_64")
    fedora = {**repo, "metalink": checks.METALINK_SERVICE + "repo=epel-{major}&arch=$basearch"}
    assert checks.vendor_rpm_repository("epel", fedora, "el-9", "aarch64").metalink == (
        checks.METALINK_SERVICE + "repo=epel-9&arch=aarch64"
    )
