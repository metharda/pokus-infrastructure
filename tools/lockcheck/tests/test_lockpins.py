"""make lock-pins: the vendor sources item 0 needs, checked and printed (no network)."""

from __future__ import annotations

import base64
import copy
import dataclasses
import datetime as dt
import gzip
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, BinaryIO

import pinka_image_files as image_files
import pytest
import yaml
from rpm_testlib import metalink, rpm_repo, signature, verify_detached

from pinka_lockcheck import baseimage, checks, lockpins, net, nvidia_gpus, openpgp, rpmindex

ROOT = Path(__file__).resolve().parents[3]
ARMOR = "-----BEGIN PGP PUBLIC" + " KEY BLOCK-----"
ARMOR_END = "-----END PGP PUBLIC" + " KEY BLOCK-----"
NOW = dt.datetime(2026, 10, 17, 12, 0, tzinfo=dt.UTC)
# Not real keys: base64 blobs that start like an OpenSSH key ("AAAA").
ED25519 = base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519 test key one").decode()
ECDSA = base64.b64encode(b"\x00\x00\x00\x13ecdsa-sha2-nistp256 test key").decode()
RSA = base64.b64encode(b"\x00\x00\x00\x07ssh-rsa test key three").decode()


def public_key_packet(seed: bytes) -> bytes:
    """A version 4 public key packet (tag 6) with a body derived from seed."""
    body = b"\x04" + b"\x00\x00\x00\x01" + b"\x16" + hashlib.sha256(seed).digest()
    return bytes([0x80 | (6 << 2), len(body)]) + body


def armored(packet: bytes) -> bytes:
    text = base64.b64encode(packet).decode()
    return f"{ARMOR}\n\n{text}\n{ARMOR_END}\n".encode()


ZABBLY = public_key_packet(b"zabbly")
TAILSCALE = public_key_packet(b"tailscale")
UBUNTU = public_key_packet(b"ubuntu archive")
CLOUD_KEY = public_key_packet(b"ubuntu cloud images")
CLOUD = "https://cloud-images.ubuntu.com/minimal/releases/noble/"
DOCKER = public_key_packet(b"docker")
CTK = public_key_packet(b"nvidia container toolkit")
DOCKER_RPM = public_key_packet(b"docker rpm")
ZABBLY_FP = openpgp.primary_fingerprints(ZABBLY)[0]
TAILSCALE_FP = openpgp.primary_fingerprints(TAILSCALE)[0]
# The distributions' and NVIDIA's driver keys, which the tool pins too.
MORE_KEYS = {
    name: public_key_packet(name.encode())
    for name in (
        "opensuse",
        "suse",
        "opensuse-backports",
        "fedora-43",
        "fedora-44",
        "epel-9",
        "epel-10",
        "nvidia-cuda-rhel9",
        "nvidia-cuda-rhel10",
        "nvidia-opensuse",
    )
}


def grouped(fingerprint: str) -> str:
    groups = [fingerprint[i : i + 4] for i in range(0, 40, 4)]
    return " ".join(groups[:5]) + "  " + " ".join(groups[5:])


def packages_index(versions: Mapping[str, list[str]], arch: str = "amd64") -> bytes:
    stanzas = [
        f"Package: {name}\nVersion: {v}\nArchitecture: {arch}\n"
        for name, listed in versions.items()
        for v in listed
    ]
    return gzip.compress("\n".join(stanzas).encode(), mtime=0)


def in_release(files: Mapping[str, bytes], components: str = "main", extra: str = "") -> bytes:
    sums = "".join(
        f" {hashlib.sha256(data).hexdigest()} {len(data)} {path}\n" for path, data in files.items()
    )
    body = (
        f"Origin: test\nSuite: x\nArchitectures: amd64 arm64\nComponents: {components}\n"
        f"{extra}SHA256:\n{sums}"
    )
    return (
        "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n"
        f"{body}\n-----BEGIN PGP SIGNATURE-----\n\nfake\n-----END PGP SIGNATURE-----\n"
    ).encode()


def apt_repo(
    base: str,
    versions: Mapping[str, Mapping[str, list[str]]],
    component: str = "main",
    **kwargs: str,
) -> dict[str, bytes]:
    files = {
        f"{component}/binary-{arch}/Packages.gz": packages_index(versions[arch], arch)
        for arch in versions
    }
    out = {f"{base}/{path}": data for path, data in files.items()}
    out[f"{base}/InRelease"] = in_release(files, **{"components": component, **kwargs})
    return out


def flat_repo(base: str, versions: Mapping[str, list[str]], arch: str) -> dict[str, bytes]:
    """A flat repository (suite ``/``) of one architecture: the index next to its release file."""
    files = {"Packages.gz": packages_index(versions, arch)}
    return {f"{base}/Packages.gz": files["Packages.gz"], f"{base}/InRelease": in_release(files)}


SOURCES: dict[str, Any] = yaml.safe_load((ROOT / "ansible" / "component-sources.yml").read_text())
FACTS: dict[str, Any] = yaml.safe_load(
    (ROOT / "ansible" / "roles" / "platform_facts" / "vars" / "debian.yml").read_text()
)
LOCK: dict[str, Any] = yaml.safe_load((ROOT / "versions.lock.yml").read_text())
# Each rpm release's vendor repositories, as their vendors lay them out ({arch}: $basearch).
DOCKER_RPM_REPOS = {
    "fedora-43": "https://download.docker.com/linux/fedora/43/{arch}/stable",
    "fedora-44": "https://download.docker.com/linux/fedora/44/{arch}/stable",
    "el-9": "https://download.docker.com/linux/centos/9/{arch}/stable",
    "el-10": "https://download.docker.com/linux/centos/10/{arch}/stable",
}
CTK_RPM_REPO = "https://nvidia.github.io/libnvidia-container/stable/rpm/{arch}"
TAILSCALE_RPM_REPOS = {
    "fedora-43": "https://pkgs.tailscale.com/stable/fedora/{arch}",
    "fedora-44": "https://pkgs.tailscale.com/stable/fedora/{arch}",
    "el-9": "https://pkgs.tailscale.com/stable/rhel/9/{arch}",
    "el-10": "https://pkgs.tailscale.com/stable/rhel/10/{arch}",
    "opensuse-leap-15.6": "https://pkgs.tailscale.com/stable/opensuse/leap/15.6/{arch}",
    "opensuse-leap-16.0": "https://pkgs.tailscale.com/stable/opensuse/leap/16.0/{arch}",
}

# The NVIDIA driver release the lock pins for Ubuntu, and a small GPU list for it:
# Turing and Ada with the open module, Pascal with the proprietary one only,
# Kepler only in the legacy branch.
DRIVER = {r: p for r, p in LOCK["packages"]["nvidia_driver"].items() if r.startswith("ubuntu-")}
UBUNTU_CODENAMES = {"ubuntu-26.04": "resolute", "ubuntu-24.04": "noble", "ubuntu-22.04": "jammy"}
DOCKER_PACKAGES = tuple(SOURCES["components"]["docker"]["ubuntu"]["packages"])
CTK_PACKAGES = tuple(SOURCES["components"]["nvidia_container_toolkit"]["ubuntu"]["packages"])
INCUS_PACKAGES = tuple(SOURCES["components"]["incus"]["ubuntu"]["packages"])
# The build World's Zabbly repository lists last, per architecture.
INCUS_BUILDS = {"x86_64": "1:6.0.6-x-202603272003", "aarch64": "1:6.0.6-x-202603272249"}
DRIVER_VERSION = nvidia_gpus.upstream_version(next(iter(DRIVER["ubuntu-24.04"].values())))
SUPPORTED_GPUS = json.dumps(
    {
        "chips": [
            {"devid": "0x1E04", "name": "RTX 2080 Ti", "features": ["kernelopen"]},
            {"devid": "0x2786", "name": "RTX 4070", "features": ["kernelopen", "vdpaufeatureset"]},
            {"devid": "0x1D01", "name": "GeForce 1030", "features": []},
            {"devid": "0x1287", "name": "GeForce 730", "features": [], "legacybranch": "470.xx"},
        ]
    }
).encode()
README = (
    "The open kernel modules can be used on any Turing or later GPU.\n\n"
    "| Product Name | PCI ID |\n| --- | --- |\n"
    "| NVIDIA GeForce RTX 2080 Ti | 1E04 |\n| NVIDIA GeForce RTX 4070 | 2786 10DE 1234 |\n"
)


def modaliases(*ids: str) -> str:
    return "nvidia(" + ", ".join(f"pci:v000010DEd0000{i}sv*sd*bc03sc*i*" for i in ids) + ")"


def by_hash(index: bytes, directory: str) -> str:
    """The URL of an index's copy by its SHA256 in its directory."""
    return f"{directory}/by-hash/SHA256/{hashlib.sha256(index).hexdigest()}"


def ubuntu_signed(suite: str, stanzas: str, arch: str) -> dict[str, bytes]:
    """A suite's signed restricted index of one architecture, in that architecture's archive.

    Its release file says ``Acquire-By-Hash``, as Ubuntu's do: the index is
    served by its name and by its hash.
    """
    index = gzip.compress(stanzas.encode(), mtime=0)
    files = {f"restricted/binary-{arch}/Packages.gz": index}
    base = f"{lockpins.UBUNTU_ARCHIVES[arch]}/dists/{suite}"
    return {
        f"{base}/restricted/binary-{arch}/Packages.gz": index,
        by_hash(index, f"{base}/restricted/binary-{arch}"): index,
        f"{base}/InRelease": in_release(
            files, components="main restricted", extra="Acquire-By-Hash: yes\n"
        ),
    }


def ubuntu_suites(codename: str) -> dict[str, bytes]:
    """The restricted indexes of ``<codename>-security`` and ``<codename>``: an older driver."""
    out = {}
    for suite in (f"{codename}-security", codename):
        for arch in lockpins.UBUNTU_ARCHIVES:
            out.update(
                ubuntu_signed(
                    suite, "Package: nvidia-driver-580-open\nVersion: 580.0-0ubuntu1\n", arch
                )
            )
    return out


def ubuntu_restricted(
    release: str, codename: str, *, open_ids: tuple[str, ...] = ("1E04", "2786")
) -> dict[str, bytes]:
    """The signed restricted index of ``<codename>-updates`` and the common package it names."""
    (version,) = DRIVER[release].values()
    deb = f"deb of nvidia-kernel-common-580 {version}".encode()
    pool = f"pool/restricted/n/nvidia-graphics-drivers-580/nvidia-kernel-common-580_{version}.deb"
    stanzas = [
        f"Package: nvidia-kernel-common-580\nVersion: {version}\nFilename: {pool}\n"
        f"SHA256: {hashlib.sha256(deb).hexdigest()}\n",
        f"Package: nvidia-driver-580-open\nVersion: {version}\n"
        f"Modaliases: {modaliases(*open_ids)}\n",
        f"Package: nvidia-driver-580\nVersion: {version}\n"
        f"Modaliases: {modaliases('1D01', '1E04', '2786')}\n",
    ]
    out = {f"{lockpins.UBUNTU_ARCHIVE}/{pool}": deb}
    for arch in lockpins.UBUNTU_ARCHIVES:
        out.update(ubuntu_signed(f"{codename}-updates", "\n".join(stanzas), arch))
    return out


def extract(deb: bytes, member: str) -> bytes:
    """The fake packages hold only supported-gpus.json."""
    assert member == nvidia_gpus.JSON_PATH.format(branch="580"), member
    assert deb.startswith(b"deb of nvidia-kernel-common-580")
    return SUPPORTED_GPUS


LEAP160_FLOORS = LOCK["nvidia_driver_kernels"]["releases"]["opensuse-leap-16.0"]["kernel-default"]


def leap160_kernels(kmp_version: str) -> tuple[dict[str, list[str]], dict[Any, Any]]:
    """Leap 16.0's kernel builds per architecture and the kernel symbols of them and the kmp.

    Per architecture: a build older than the lock's oldest that lacks a
    symbol, the lock's oldest, and a newer one; the kmp requires two symbols.
    """
    needs = {"ksym(default:a)": "0000000a", "ksym(default:b)": "0000000b"}
    builds: dict[str, list[str]] = {}
    symbols: dict[Any, Any] = {}
    for arch, floor in LEAP160_FLOORS.items():
        older, newer = "6.12.0-160000.1.1", "6.12.0-160000.99.1"
        builds[arch] = [older, floor, newer]
        symbols[("nvidia-open-driver-G06-signed-kmp-default", arch, kmp_version)] = (
            "requires",
            needs,
        )
        symbols[("kernel-default", arch, older)] = ("provides", {"ksym(default:a)": "0000000a"})
        symbols[("kernel-default", arch, floor)] = ("provides", needs)
        symbols[("kernel-default", arch, newer)] = ("provides", needs)
    return builds, symbols


class World:
    """A fake internet with every source of the tool."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.big: dict[str, bytes] = {}
        self.registry: dict[str, tuple[dict[str, str], Any]] = {}
        self.keyscan_output: str | None = None
        self.trusted = {ZABBLY: ZABBLY, TAILSCALE: TAILSCALE}
        for url in lockpins.KEY_URLS["zabbly"]:
            self.files[url] = armored(ZABBLY)
        for url in lockpins.KEY_URLS["tailscale"]:
            self.files[url] = armored(TAILSCALE)
        self.files[lockpins.FINGERPRINT_PAGES["zabbly"][0]] = (
            f"verify that the fingerprint matches `{grouped(ZABBLY_FP)}`".encode()
        )
        for fp, packet in ((ZABBLY_FP, ZABBLY), (TAILSCALE_FP, TAILSCALE)):
            self.files[lockpins.KEYSERVER.format(fingerprint=fp)] = armored(packet)
        self.add_more_keys()
        self.add_distributions()
        self.add_driver_repositories()
        for name, packet in (
            ("docker-deb", DOCKER),
            ("nvidia-container-toolkit", CTK),
            ("docker-rpm", DOCKER_RPM),
        ):
            self.files[LOCK["repository_keys"]["keys"][name]["urls"][0]] = armored(packet)
        for arch in lockpins.APT_ARCHES:
            for release, base in DOCKER_RPM_REPOS.items():
                pins = LOCK["packages"]["docker"][release]
                self.files.update(
                    rpm_repo(
                        DOCKER_RPM,
                        base.format(arch=arch),
                        {p: ["0.0.1-1", v] for p, v in pins.items()},
                        arch,
                    )
                )
            self.files.update(
                rpm_repo(
                    CTK,
                    CTK_RPM_REPO.format(arch=arch),
                    {p: ["1.20.0-1", "1.20.1-1"] for p in CTK_PACKAGES},
                    arch,
                )
            )
            for base in set(TAILSCALE_RPM_REPOS.values()):
                self.files.update(
                    rpm_repo(
                        TAILSCALE,
                        base.format(arch=arch),
                        {"tailscale": ["1.104.0-1", "1.104.1-1"]},
                        arch,
                    )
                )
        for arch in ("amd64", "arm64"):
            self.files.update(
                flat_repo(
                    f"https://nvidia.github.io/libnvidia-container/stable/deb/{arch}",
                    {p: ["1.20.0-1", "1.20.1-1"] for p in CTK_PACKAGES},
                    arch,
                )
            )
        codenames = {
            "ubuntu-26.04": "resolute",
            "ubuntu-24.04": "noble",
            "ubuntu-22.04": "jammy",
            "debian-13": "trixie",
        }
        for release, codename in codenames.items():
            distro = release.split("-")[0]
            self.files.update(
                apt_repo(
                    f"https://download.docker.com/linux/{distro}/dists/{codename}",
                    {arch: {p: ["1", "2"] for p in DOCKER_PACKAGES} for arch in ("amd64", "arm64")},
                    component="stable",
                )
            )
            build = {"amd64": "202603272003", "arm64": "202603272249"}
            self.files.update(
                apt_repo(
                    f"https://pkgs.zabbly.com/incus/lts-6.0/dists/{codename}",
                    {
                        arch: {
                            p: ["1:6.0.6-x-202603151019", f"1:6.0.6-x-{build[arch]}"]
                            for p in INCUS_PACKAGES
                        }
                        for arch in ("amd64", "arm64")
                    },
                )
            )
            self.files.update(
                apt_repo(
                    f"https://pkgs.tailscale.com/stable/{distro}/dists/{codename}",
                    {arch: {"tailscale": ["1.104.0", "1.104.1"]} for arch in ("amd64", "arm64")},
                )
            )
        for release, codename in UBUNTU_CODENAMES.items():
            self.files.update(ubuntu_restricted(release, codename))
            self.files.update(ubuntu_suites(codename))
        self.files[nvidia_gpus.README_URL.format(version=DRIVER_VERSION)] = README.encode()
        self.registry["tags/list"] = (
            {},
            {"tags": ["4.8.3-distroless", "4.8.4", "4.8.10", "4.9.0-rc1"]},
        )
        self.registry["manifests/4.8.10"] = (
            {"docker-content-digest": "sha256:" + "a" * 64},
            {
                "manifests": [
                    {"platform": {"os": "linux", "architecture": "amd64"}},
                    {"platform": {"os": "linux", "architecture": "arm64"}},
                ]
            },
        )
        self.files[lockpins.DCGM_VERSIONS.format(tag="4.8.10")] = (
            b"# versions\nDCGM_VERSION=4.6.1\nEXPORTER_VERSION=4.8.10\n"
        )
        self.add_cloud_images("20261211.1", "20261211", "20250930")
        self.set_docs(ED25519, ECDSA, RSA)

    def add_cloud_images(self, newest: str, *older: str) -> None:
        """Canonical's dated builds: a listing, and the newest build's signed sums and files."""
        links = "".join(f'<a href="release-{b}/">release-{b}/</a>\n' for b in (*older, newest))
        self.files[CLOUD] = f'<a href="release/">release/</a>\n{links}'.encode()
        sums = ""
        for apt_arch in lockpins.APT_ARCHES.values():
            file = f"ubuntu-24.04-minimal-cloudimg-{apt_arch}.squashfs"
            root = f"root {newest} {apt_arch}".encode()
            self.big[f"{CLOUD}release-{newest}/{file}"] = root
            sums += f"{hashlib.sha256(root).hexdigest()} *{file}\n"
            sums += f"{'0' * 64} *{file}.manifest\n"
        self.files[f"{CLOUD}release-{newest}/SHA256SUMS"] = sums.encode()
        self.files[f"{CLOUD}release-{newest}/SHA256SUMS.gpg"] = signature(CLOUD_KEY, sums.encode())

    def add_more_keys(self) -> None:
        """The distributions' and NVIDIA's driver keys, their keyserver copies and pages."""
        pages: dict[str, list[str]] = {}
        for name, packet in MORE_KEYS.items():
            fp = openpgp.primary_fingerprints(packet)[0]
            for url in lockpins.KEY_URLS[name]:
                self.files[url] = armored(packet)
            self.files[lockpins.KEYSERVER.format(fingerprint=fp)] = armored(packet)
            for page in lockpins.FINGERPRINT_PAGES.get(name, ()):
                pages.setdefault(page, []).append(f"{name}: {grouped(fp)}")
        for page, lines in pages.items():
            self.files[page] = "\n".join(lines).encode()

    def add_metalink_repo(self, repo: str, arch: str, packages: Mapping[str, list[str]]) -> None:
        """An unsigned repository and Fedora's metalink for it (its one HTTPS mirror)."""
        base = f"https://mirror.example/{repo}/{arch}"
        files = rpm_repo(b"", base, packages, arch, signed=False)
        self.files.update(files)
        self.files[checks.FEDORA_METALINK.format(repo=repo, arch=arch)] = metalink(
            [files[f"{base}/repodata/repomd.xml"]], [f"{base}/repodata/repomd.xml"]
        )

    def add_distributions(self) -> None:
        """openSUSE Leap's default repositories (signed) and Fedora's (by metalink).

        Each serves the lock's pins of the components that come from it and an
        older build, so the pins are the newest; Leap 16.0 has no Incus and Leap
        15.6's signed kmp is older than the driver the lock pins. Leap 16.0's
        kernel builds: the lock's oldest that provides the kmp's kernel symbols,
        an older one that lacks one, a newer one.
        """
        pins = LOCK["packages"]
        leap156, leap160 = (
            pins["docker"]["opensuse-leap-15.6"],
            pins["docker"]["opensuse-leap-16.0"],
        )
        incus156 = pins["incus"]["opensuse-leap-15.6"]["incus"]
        driver160 = pins["nvidia_driver"]["opensuse-leap-16.0"]
        kmp = "nvidia-open-driver-G06-signed-kmp-default"
        repositories: dict[str, tuple[str, dict[str, list[str]]]] = {
            "update/leap/15.6/sle": (
                "suse",
                {
                    "docker": ["27.0.1_ce-150000.1.1", leap156["docker"]],
                    "docker-buildx": [leap156["docker-buildx"]],
                    kmp: ["580.126.18_k6.4.0_150600.23.87-150600.3.85.1"],
                },
            ),
            "update/leap/15.6/backports": ("opensuse-backports", {"incus": ["6.7-1", incus156]}),
            "update/leap/15.6/oss": ("opensuse", {"other": ["1-1"]}),
            "distribution/leap/15.6/repo/oss": (
                "opensuse",
                {"docker": ["24.0.7_ce-1"], "docker-compose": [leap156["docker-compose"]]},
            ),
            "distribution/leap/16.0/repo/oss": (
                "opensuse",
                {
                    **{p: ["0.1-1", v] for p, v in leap160.items()},
                    kmp: ["580.1.1_k6.12.0_160000.5-160000.1.1", driver160[kmp]],
                },
            ),
        }
        for path, (key, listed) in repositories.items():
            both: dict[str, Any] = {
                name: dict.fromkeys(lockpins.APT_ARCHES, v) for name, v in listed.items()
            }
            symbols: dict[Any, Any] = {}
            if path == "distribution/leap/16.0/repo/oss":
                both["kernel-default"], symbols = leap160_kernels(driver160[kmp])
            self.files.update(
                rpm_repo(
                    MORE_KEYS[key],
                    f"{checks.OPENSUSE}/{path}",
                    both,
                    "x86_64",
                    symbols=symbols,
                )
            )
        for release in ("fedora-43", "fedora-44"):
            major = release.removeprefix("fedora-")
            for arch in lockpins.APT_ARCHES:
                self.add_metalink_repo(
                    f"updates-released-f{major}", arch, {"incus": [pins["incus"][release]["incus"]]}
                )
                self.add_metalink_repo(f"fedora-{major}", arch, {"incus": [f"6.15-2.fc{major}"]})

    def add_driver_repositories(self) -> None:
        """NVIDIA's CUDA repositories with EPEL, and its openSUSE repository.

        Each driver package has the lock's build of the Ubuntu pins' release, an
        older release and a newer one of the same branch: the pin is the
        release's build, not the newest; dkms belongs to no driver release.
        """
        newer = f"{DRIVER_VERSION.split('.', 1)[0]}.999.1"
        pins = LOCK["packages"]["nvidia_driver"]
        for major in ("9", "10"):
            pinned = pins[f"el-{major}"]
            for arch, cuda_arch in checks.CUDA_ARCHES.items():
                base = (
                    "https://developer.download.nvidia.com/compute/cuda/repos/"
                    f"rhel{major}/{cuda_arch}"
                )
                listed = {
                    p: [f"3:575.1.1-1.el{major}", v, f"3:{newer}-1.el{major}"]
                    for p, v in pinned.items()
                    if p != "dkms"
                }
                self.files.update(
                    rpm_repo(MORE_KEYS[f"nvidia-cuda-rhel{major}"], base, listed, arch)
                )
                self.add_metalink_repo(f"epel-{major}", arch, {"dkms": ["3.0.1-1", pinned["dkms"]]})
        kmp = "nvidia-open-driver-G06-signed-kmp-default"
        leap160 = pins["opensuse-leap-16.0"]
        for version, suffix in (("16.0", "lp160"), ("15.6", "lp156")):
            userspace = {
                p: [leap160[p].replace("lp160", suffix), f"{newer}-{suffix}.3.1"]
                for p in leap160
                if p != kmp
            }
            both = {name: dict.fromkeys(lockpins.APT_ARCHES, v) for name, v in userspace.items()}
            self.files.update(
                rpm_repo(
                    MORE_KEYS["nvidia-opensuse"],
                    f"https://download.nvidia.com/opensuse/leap/{version}",
                    both,
                    "x86_64",
                )
            )

    def set_docs(self, ed: str, ec: str, rsa: str) -> None:
        self.files[lockpins.GITHUB_DOCS.format(name="known_hosts")] = (
            f"```text\ngithub.com ssh-ed25519 {ed}\ngithub.com ecdsa-sha2-nistp256 {ec}\n"
            f"github.com ssh-rsa {rsa}\n```\n"
        ).encode()
        self.files[lockpins.GITHUB_DOCS.format(name="fingerprints")] = (
            f"* `{lockpins.ssh_fingerprint(rsa)}` (RSA)\n"
            f"* `{lockpins.ssh_fingerprint(ec)}` (ECDSA)\n"
            f"* `{lockpins.ssh_fingerprint(ed)}` (Ed25519)\n"
        ).encode()

    def set_meta(self, ed: str = ED25519, ec: str = ECDSA, rsa: str = RSA) -> None:
        self.files[lockpins.GITHUB_META] = json.dumps(
            {
                "ssh_keys": [f"ssh-ed25519 {ed}", f"ecdsa-sha2-nistp256 {ec}", f"ssh-rsa {rsa}"],
                "ssh_key_fingerprints": {
                    "SHA256_ED25519": lockpins.ssh_fingerprint(ed),
                    "SHA256_ECDSA": lockpins.ssh_fingerprint(ec),
                    "SHA256_RSA": lockpins.ssh_fingerprint(rsa),
                },
            }
        ).encode()

    def download(self, url: str) -> bytes:
        if url not in self.files:
            raise net.FetchError(f"{url}: HTTP 404")
        return self.files[url]

    def stream(self, url: str, out: BinaryIO) -> str:
        if url not in self.big:
            raise net.FetchError(f"{url}: HTTP 404")
        out.write(self.big[url])
        return hashlib.sha256(self.big[url]).hexdigest()

    def registry_json(self, image: str, path: str) -> tuple[dict[str, str], Any]:
        if path in self.registry:
            assert image == lockpins.DCGM_IMAGE
            return self.registry[path]
        # Every lab image's index and platform manifests, for the sizes.
        reference = path.removeprefix("manifests/")
        for entry in LOCK["containers"]["images"].values():
            if reference == entry["digest"]:
                children = [
                    {
                        "platform": {"os": "linux", "architecture": arch},
                        "digest": child(entry, arch),
                    }
                    for arch in ("amd64", "arm64")
                ]
                return {}, {"manifests": children}
            for arch in ("amd64", "arm64"):
                if reference == child(entry, arch):
                    return {}, {"layers": [{"size": 1000}, {"size": 23 if arch == "arm64" else 0}]}
        raise net.FetchError(f"{path}: HTTP 404")

    def network(self) -> lockpins.Network:
        trusted = {ZABBLY, TAILSCALE, UBUNTU, DOCKER, CTK}

        def gpgv(keyring: bytes, signed: bytes) -> str:
            if keyring not in trusted or b"tampered" in signed:
                raise lockpins.PinError("BAD signature")
            # As gpgv: the signed block wherever it is, its text alone as the output.
            block = signed.decode().split("-----BEGIN PGP SIGNED MESSAGE-----\n", 1)[1]
            body = block.split("\n\n", 1)[1]
            return body.split("\n-----BEGIN PGP SIGNATURE-----", 1)[0] + "\n"

        def read_file(path: str) -> bytes:
            return {lockpins.UBUNTU_KEYRING: UBUNTU, lockpins.CLOUD_KEYRING: CLOUD_KEY}[path]

        return lockpins.Network(
            download=self.download,
            stream=self.stream,
            registry_json=self.registry_json,
            keyscan=lambda _host: self.keyscan_output,
            gpgv=gpgv,
            read_file=read_file,
            extract=extract,
            now=lambda: NOW,
            verify_detached=verify_detached,
        )


def child(entry: Mapping[str, Any], arch: str) -> str:
    """The fake digest of one platform's manifest of a lab image."""
    return "sha256:" + hashlib.sha256(f"{entry['digest']}/{arch}".encode()).hexdigest()


def pinned_lock() -> dict[str, Any]:
    """The lock with the fake world's keys and its newest versions pinned."""
    lock = copy.deepcopy(LOCK)
    keys = lock["repository_keys"]["keys"]
    keys["docker-deb"]["fingerprint"] = openpgp.primary_fingerprints(DOCKER)[0]
    keys["nvidia-container-toolkit"]["fingerprint"] = openpgp.primary_fingerprints(CTK)[0]
    keys["docker-rpm"]["fingerprint"] = openpgp.primary_fingerprints(DOCKER_RPM)[0]
    for name, packet in MORE_KEYS.items():
        keys[name]["fingerprint"] = openpgp.primary_fingerprints(packet)[0]
    pins = lock["packages"]
    for release in ("ubuntu-26.04", "ubuntu-24.04", "ubuntu-22.04", "debian-13"):
        pins["docker"][release] = dict.fromkeys(DOCKER_PACKAGES, "2")
        pins["nvidia_container_toolkit"][release] = dict.fromkeys(CTK_PACKAGES, "1.20.1-1")
        pins["incus"][release] = {p: dict(INCUS_BUILDS) for p in INCUS_PACKAGES}
        pins["tailscale"][release] = {"tailscale": "1.104.1"}
    return lock


def run(world: World, lock: Mapping[str, Any] | None = None) -> tuple[str, list[str]]:
    return lockpins.run(lock or pinned_lock(), SOURCES, FACTS, world.network(), NOW)


# --- Debian versions ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("1.0", "1.0", 0),
        ("1:1.0", "2.0", 1),  # the epoch wins
        ("1.0~rc1", "1.0", -1),  # a tilde sorts before everything
        ("1.0-1", "1.0-2", -1),
        ("1.10", "1.9", 1),  # numbers compare as numbers
        ("1.0a", "1.0", 1),
        ("1.0+b1", "1.0a", 1),  # letters sort before other characters
        ("1:6.0.6-ubuntu24.04-202603272003", "1:6.0.6-ubuntu24.04-202603151019", 1),
        ("1.104.1", "1.104.0", 1),
    ],
)
def test_debian_versions_compare_as_dpkg_does(left: str, right: str, expected: int) -> None:
    assert lockpins.compare_versions(left, right) == expected
    assert lockpins.compare_versions(right, left) == -expected


# --- repository keys ----------------------------------------------------------------------------


def test_a_key_is_pinned_from_every_url_with_its_sources() -> None:
    pin = lockpins.pin_key(World().network(), "zabbly")
    assert pin.fingerprint == ZABBLY_FP
    assert pin.urls == lockpins.KEY_URLS["zabbly"]
    assert any("README.md publishes the same fingerprint" in s for s in pin.sources)
    assert any("keyserver.ubuntu.com holds a key" in s for s in pin.sources)
    assert pin.keyring == ZABBLY  # dearmored, for gpgv


def test_key_files_that_differ_are_refused() -> None:
    world = World()
    world.files[lockpins.KEY_URLS["tailscale"][-1]] = armored(ZABBLY)
    with pytest.raises(lockpins.PinError, match="the key files differ"):
        lockpins.pin_key(world.network(), "tailscale")


def test_a_published_fingerprint_that_differs_is_refused() -> None:
    world = World()
    world.files[lockpins.FINGERPRINT_PAGES["zabbly"][0]] = grouped(TAILSCALE_FP).encode()
    with pytest.raises(lockpins.PinError, match="publishes"):
        lockpins.pin_key(world.network(), "zabbly")


def test_a_keyserver_with_another_key_is_refused_and_an_absent_one_is_reported() -> None:
    world = World()
    world.files[lockpins.KEYSERVER.format(fingerprint=TAILSCALE_FP)] = armored(ZABBLY)
    with pytest.raises(lockpins.PinError, match=r"keyserver\.ubuntu\.com returns"):
        lockpins.pin_key(world.network(), "tailscale")
    del world.files[lockpins.KEYSERVER.format(fingerprint=TAILSCALE_FP)]
    pin = lockpins.pin_key(world.network(), "tailscale")
    assert any(s.startswith("not cross-checked with keyserver.ubuntu.com") for s in pin.sources)
    assert any("no publication of the fingerprint" in s for s in pin.sources)


# --- packages -----------------------------------------------------------------------------------


def sources_of(component: str, release: str) -> lockpins.AptSource:
    return next(
        s
        for s in lockpins.apt_sources(LOCK, SOURCES)
        if s.component == component and s.release == release
    )


def test_the_apt_releases_come_from_the_lock_and_the_component_sources() -> None:
    found = {(s.component, s.release, s.repo_name) for s in lockpins.apt_sources(LOCK, SOURCES)}
    releases = ("ubuntu-26.04", "ubuntu-24.04", "ubuntu-22.04", "debian-13")
    assert found == {
        (component, r, repo)
        for component, repo in (
            ("docker", "docker-deb"),
            ("nvidia_container_toolkit", "nvidia-container-toolkit-deb"),
            ("incus", "zabbly-incus-lts"),
            ("tailscale", "tailscale-deb"),
        )
        for r in releases
    }


def test_the_newest_version_of_each_architecture_is_read_from_the_signed_index() -> None:
    world = World()
    key = lockpins.pin_key(world.network(), "zabbly")
    pin = lockpins.pin_packages(world.network(), sources_of("incus", "ubuntu-24.04"), "noble", key)
    assert pin.versions == {a: dict.fromkeys(INCUS_PACKAGES, v) for a, v in INCUS_BUILDS.items()}
    assert pin.index[0].startswith(
        "https://pkgs.zabbly.com/incus/lts-6.0/dists/noble/main/binary-amd64/Packages.gz sha256 "
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("signature", "BAD signature"),
        ("index", "InRelease says"),
        ("component", "names no component 'main'"),
        ("package", "has no package incus"),
        ("injected", "InRelease says"),
    ],
)
def test_a_repository_that_does_not_check_out_is_refused(change: str, message: str) -> None:
    world = World()
    base = "https://pkgs.zabbly.com/incus/lts-6.0/dists/noble"
    if change == "signature":
        world.files[f"{base}/InRelease"] += b"tampered"
    elif change == "index":
        world.files[f"{base}/main/binary-amd64/Packages.gz"] = packages_index({"incus": ["1"]})
    elif change == "component":
        files = {
            p: world.files[f"{base}/{p}"]
            for p in ("main/binary-amd64/Packages.gz", "main/binary-arm64/Packages.gz")
        }
        world.files[f"{base}/InRelease"] = in_release(files, components="contrib")
    elif change == "injected":
        # Unsigned text before the signed block, with a hash of its own for
        # another index: what gpgv verified decides, so the index is refused.
        evil = packages_index({"incus": ["9:evil"]})
        world.files[f"{base}/main/binary-amd64/Packages.gz"] = evil
        world.files[f"{base}/InRelease"] = (
            in_release({"main/binary-amd64/Packages.gz": evil}).split(b"-----BEGIN PGP SIGNED")[0]
            + b"Components: main\nSHA256:\n "
            + hashlib.sha256(evil).hexdigest().encode()
            + b" 1 main/binary-amd64/Packages.gz\n\n"
            + world.files[f"{base}/InRelease"]
        )
    else:
        world.files.update(apt_repo(base, {a: {"other": ["1"]} for a in ("amd64", "arm64")}))
    key = lockpins.pin_key(world.network(), "zabbly")
    with pytest.raises(lockpins.PinError, match=message):
        lockpins.pin_packages(world.network(), sources_of("incus", "ubuntu-24.04"), "noble", key)


def keys_of(world: World, *names: str) -> Any:
    """``key_of`` for :func:`lockpins.pin_rpm_packages`: these keys pinned from the world."""
    pins = {name: lockpins.pin_key(world.network(), name) for name in names}

    def key_of(name: str) -> lockpins.KeyPin:
        if name not in pins:
            raise lockpins.PinError(f"the key {name} is not pinned")
        return pins[name]

    return key_of


def rpm_source(component: str, release: str) -> lockpins.RpmSource:
    return next(
        s
        for s in lockpins.rpm_sources(LOCK, SOURCES)
        if s.component == component and s.release == release
    )


def test_the_rpm_releases_come_from_the_lock_and_the_component_sources() -> None:
    found = {(s.component, s.release, s.repo_name) for s in lockpins.rpm_sources(LOCK, SOURCES)}
    rpm = ("fedora-43", "fedora-44", "el-9", "el-10", "opensuse-leap-15.6", "opensuse-leap-16.0")
    tailscale = {
        "fedora-43": "tailscale-rpm-fedora",
        "fedora-44": "tailscale-rpm-fedora",
        "el-9": "tailscale-rpm-rhel",
        "el-10": "tailscale-rpm-rhel",
        "opensuse-leap-15.6": "tailscale-rpm-opensuse",
        "opensuse-leap-16.0": "tailscale-rpm-opensuse",
    }
    leap = ("opensuse-leap-15.6", "opensuse-leap-16.0")
    distro = "the distribution's repositories"
    # Incus on EL has no source (a verify entry): not read.
    assert found == {
        ("docker", "fedora-43", "docker-rpm-fedora"),
        ("docker", "fedora-44", "docker-rpm-fedora"),
        ("docker", "el-9", "docker-rpm-centos"),
        ("docker", "el-10", "docker-rpm-centos"),
        *{("docker", r, distro) for r in leap},
        *{("incus", r, distro) for r in ("fedora-43", "fedora-44", *leap)},
        *{("nvidia_driver", r, "nvidia-cuda-rhel, epel") for r in ("el-9", "el-10")},
        *{("nvidia_driver", r, f"nvidia-opensuse and the {distro[4:]}") for r in leap},
        *{("nvidia_container_toolkit", r, "nvidia-container-toolkit-rpm") for r in rpm},
        *{("tailscale", r, repo) for r, repo in tailscale.items()},
    }
    sources = {(s.component, s.release): s for s in lockpins.rpm_sources(LOCK, SOURCES)}
    # The lock leaves these as TODO(verify): their failure to pin is noted, not counted.
    assert {k for k, s in sources.items() if s.marked} == {
        ("incus", "opensuse-leap-16.0"),
        ("nvidia_driver", "opensuse-leap-15.6"),
    }
    assert sources["nvidia_driver", "opensuse-leap-16.0"].distro_packages == (
        "nvidia-open-driver-G06-signed-kmp-default",
    )
    assert sources["incus", "fedora-43"].distro_packages == ("incus",)


def test_the_newest_rpm_version_of_each_architecture_is_read_from_the_signed_repository() -> None:
    world = World()
    key_of = keys_of(world, "tailscale")
    world.files.update(
        rpm_repo(
            TAILSCALE,
            TAILSCALE_RPM_REPOS["opensuse-leap-15.6"].format(arch="aarch64"),
            {"tailscale": ["1.104.1-1", "1.106.4-1"], "other": ["9-9"]},
            "aarch64",
        )
    )
    pin = lockpins.pin_rpm_packages(
        world.network(), rpm_source("tailscale", "opensuse-leap-15.6"), key_of
    )
    assert pin.versions == {
        "x86_64": {"tailscale": "1.104.1-1"},
        "aarch64": {"tailscale": "1.106.4-1"},
    }
    base = "https://pkgs.tailscale.com/stable/opensuse/leap/15.6"
    assert [i.split("; ", 1)[1].split("/repodata/")[0] for i in pin.index] == [
        f"{base}/x86_64",
        f"{base}/aarch64",
    ]
    assert all(
        i.startswith(f"repomd.xml of tailscale-rpm-opensuse signed by {TAILSCALE_FP}; ")
        and " sha256 " in i
        for i in pin.index
    )
    assert pin.available["aarch64"]["tailscale"] == {"1.104.1-1", "1.106.4-1"}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("signature", "repomd.xml: the signature does not verify with the key: BAD"),
        ("unsigned", r"signature cannot be fetched, .*repomd\.xml\.asc: HTTP 404"),
        ("index", "has sha256 .*, repodata/repomd.xml says"),
        ("package", r"tailscale-rpm-rhel \(aarch64\) have no package tailscale"),
    ],
)
def test_an_rpm_repository_that_does_not_check_out_is_refused(change: str, message: str) -> None:
    world = World()
    base = TAILSCALE_RPM_REPOS["el-9"].format(arch="aarch64")
    if change == "signature":
        world.files.update(rpm_repo(ZABBLY, base, {"tailscale": ["1-1"]}, "aarch64"))
    elif change == "unsigned":
        del world.files[f"{base}/repodata/repomd.xml.asc"]
    elif change == "index":
        (url,) = [u for u in world.files if u.startswith(f"{base}/repodata/") and "primary" in u]
        world.files[url] += b"\0"
    else:
        world.files.update(rpm_repo(TAILSCALE, base, {"other": ["1-1"]}, "aarch64"))
    key_of = keys_of(world, "tailscale")
    with pytest.raises(lockpins.PinError, match=message):
        lockpins.pin_rpm_packages(world.network(), rpm_source("tailscale", "el-9"), key_of)


def test_rpm_pins_are_printed_with_their_signed_repository() -> None:
    world = World()
    world.set_meta()
    text, failed = run(world)
    assert failed == []
    blocks = blocks_of(text)
    for release in TAILSCALE_RPM_REPOS:
        assert blocks["packages.tailscale"][release] == {"tailscale": "1.104.1-1"}
        assert blocks["packages.nvidia_container_toolkit"][release] == dict.fromkeys(
            CTK_PACKAGES, "1.20.1-1"
        )
    for release in (*DOCKER_RPM_REPOS, "opensuse-leap-15.6", "opensuse-leap-16.0"):
        assert blocks["packages.docker"][release] == LOCK["packages"]["docker"][release]
    assert (
        f"# repomd.xml of tailscale-rpm-rhel signed by {TAILSCALE_FP};"
        " https://pkgs.tailscale.com/stable/rhel/10/aarch64/repodata/"
    ) in text


def test_a_pinned_rpm_version_gone_from_its_index_is_reported_with_its_package_manager() -> None:
    world = World()
    world.set_meta()
    lock = pinned_lock()
    lock["packages"]["tailscale"]["el-9"] = {"tailscale": "1.0-1"}
    lock["packages"]["tailscale"]["opensuse-leap-16.0"] = {
        "tailscale": {"x86_64": "1.104.1-1", "aarch64": "1.0-1"}
    }
    text, failed = run(world, lock)
    assert [f for f in failed if lockpins.GONE in f] == [
        "packages.tailscale.el-9: the pinned tailscale 1.0-1 is no longer in its index;"
        " dnf cannot install it",
        "packages.tailscale.el-9: the pinned tailscale (aarch64) 1.0-1 is no longer in its index;"
        " dnf cannot install it",
        "packages.tailscale.opensuse-leap-16.0: the pinned tailscale (aarch64) 1.0-1 is no longer"
        " in its index; zypper cannot install it",
    ]
    assert "# NOT IN THE INDEX: packages.tailscale.el-9" in text
    assert blocks_of(text)["packages.tailscale"]["el-9"] == {"tailscale": "1.104.1-1"}


def test_rpm_builds_that_differ_per_architecture_are_printed_per_architecture() -> None:
    world = World()
    world.set_meta()
    world.files.update(
        rpm_repo(
            TAILSCALE,
            TAILSCALE_RPM_REPOS["el-10"].format(arch="aarch64"),
            {"tailscale": ["1.104.1-2"]},
            "aarch64",
        )
    )
    lock = pinned_lock()
    lock["packages"]["tailscale"]["el-10"] = {
        "tailscale": {"x86_64": "1.104.1-1", "aarch64": "1.104.1-2"}
    }
    text, failed = run(world, lock)
    assert failed == []
    assert blocks_of(text)["packages.tailscale"]["el-10"] == {
        "tailscale": {"x86_64": "1.104.1-1", "aarch64": "1.104.1-2"}
    }
    el10 = text.split("el-10: {tailscale: ", 1)[1].split("\nel-", 1)[0]
    assert "# a version per architecture for tailscale: the builds differ" in el10


def test_an_rpm_release_whose_template_needs_another_value_is_not_pinned() -> None:
    world = World()
    sources = copy.deepcopy(SOURCES)
    sources["repositories"]["tailscale-rpm-rhel"]["baseurl"] = (
        "https://pkgs.tailscale.com/stable/{distro}/$basearch"
    )
    odd = dataclasses.replace(rpm_source("tailscale", "el-9"), sources=sources)
    with pytest.raises(lockpins.PinError, match="no value for placeholder 'distro'"):
        lockpins.pin_rpm_packages(world.network(), odd, keys_of(world, "tailscale"))


KMP = "nvidia-open-driver-G06-signed-kmp-default"


def test_the_driver_is_pinned_to_the_ubuntu_pins_release_and_dkms_to_its_newest() -> None:
    world = World()
    world.set_meta()
    text, failed = run(world)
    assert failed == []
    driver = blocks_of(text)["packages.nvidia_driver"]
    # The fake repositories also offer 580.999.1 and an older release: neither is taken.
    for release in ("el-9", "el-10", "opensuse-leap-16.0"):
        assert driver[release] == LOCK["packages"]["nvidia_driver"][release], release
    assert "dkms" in driver["el-9"]
    for line in (
        "# repomd.xml of nvidia-cuda-rhel signed by",
        "# repomd.xml of epel from https://mirror.example/epel-9/x86_64, its sha256 stated by"
        f" {checks.FEDORA_METALINK.format(repo='epel-9', arch='x86_64')} over HTTPS"
        " (no signature); ",
        "# repomd.xml of nvidia-opensuse signed by",
        "# repomd.xml of openSUSE distribution/leap/16.0/repo/oss signed by",
    ):
        assert line in text, line


def test_a_driver_package_without_a_build_of_the_release_is_not_pinned() -> None:
    world = World()
    source = rpm_source("nvidia_driver", "el-9")
    key_of = keys_of(world, "nvidia-cuda-rhel9", "epel-9")
    pinned = LOCK["packages"]["nvidia_driver"]["el-9"]
    listed = {p: [v] for p, v in pinned.items() if p != "dkms"}
    listed["nvidia-modprobe"] = ["3:580.1.1-1.el9", "3:580.999.1-1.el9"]
    base = "https://developer.download.nvidia.com/compute/cuda/repos/rhel9/x86_64"
    world.files.update(rpm_repo(MORE_KEYS["nvidia-cuda-rhel9"], base, listed, "x86_64"))
    with pytest.raises(
        lockpins.PinError, match=f"nvidia-modprobe has no build of the driver {DRIVER_VERSION}"
    ):
        lockpins.pin_rpm_packages(world.network(), source, key_of, driver=DRIVER_VERSION)
    # Without the driver's release, each package is its newest.
    pin = lockpins.pin_rpm_packages(world.network(), source, key_of)
    assert pin.versions["x86_64"]["nvidia-modprobe"] == "3:580.999.1-1.el9"


def test_a_driver_package_with_only_other_branches_is_not_pinned() -> None:
    world = World()
    pinned = LOCK["packages"]["nvidia_driver"]["el-9"]
    listed = {p: [v] for p, v in pinned.items() if p != "dkms"}
    listed["nvidia-modprobe"] = ["3:575.64.05-1.el9", "3:590.48.01-1.el9"]
    base = "https://developer.download.nvidia.com/compute/cuda/repos/rhel9/x86_64"
    world.files.update(rpm_repo(MORE_KEYS["nvidia-cuda-rhel9"], base, listed, "x86_64"))
    with pytest.raises(lockpins.NotBuiltError, match="nvidia-modprobe has no build of the driver"):
        lockpins.pin_rpm_packages(
            world.network(),
            rpm_source("nvidia_driver", "el-9"),
            keys_of(world, "nvidia-cuda-rhel9", "epel-9"),
            driver=DRIVER_VERSION,
        )


def test_a_vendor_package_is_taken_from_the_vendor_only() -> None:
    world = World()
    pins = LOCK["packages"]["nvidia_driver"]["opensuse-leap-16.0"]
    leap160 = LOCK["packages"]["docker"]["opensuse-leap-16.0"]
    newer = f"{DRIVER_VERSION}-lp160.99.1"
    # The distribution offers a newer build of NVIDIA's userspace package.
    world.files.update(
        rpm_repo(
            MORE_KEYS["opensuse"],
            f"{checks.OPENSUSE}/distribution/leap/16.0/repo/oss",
            {
                **{p: {a: [v] for a in lockpins.APT_ARCHES} for p, v in leap160.items()},
                KMP: {a: [pins[KMP]] for a in lockpins.APT_ARCHES},
                "nvidia-compute-G06": {a: [newer] for a in lockpins.APT_ARCHES},
            },
            "x86_64",
        )
    )
    pin = lockpins.pin_rpm_packages(
        world.network(),
        rpm_source("nvidia_driver", "opensuse-leap-16.0"),
        keys_of(world, "nvidia-opensuse", "opensuse"),
        driver=DRIVER_VERSION,
    )
    assert pin.versions["x86_64"]["nvidia-compute-G06"] == pins["nvidia-compute-G06"]


def test_a_package_outside_a_repositorys_list_is_not_taken_from_it() -> None:
    world = World()
    # EPEL lists dkms only: its nvidia-modprobe of the driver's release is not dnf's to take.
    for arch in lockpins.APT_ARCHES:
        world.add_metalink_repo(
            "epel-9",
            arch,
            {
                "dkms": [LOCK["packages"]["nvidia_driver"]["el-9"]["dkms"]],
                "nvidia-modprobe": [f"3:{DRIVER_VERSION}-9.el9"],
            },
        )
    pin = lockpins.pin_rpm_packages(
        world.network(),
        rpm_source("nvidia_driver", "el-9"),
        keys_of(world, "nvidia-cuda-rhel9", "epel-9"),
        driver=DRIVER_VERSION,
    )
    assert (
        pin.versions["x86_64"]["nvidia-modprobe"]
        == LOCK["packages"]["nvidia_driver"]["el-9"]["nvidia-modprobe"]
    )
    assert (
        "nvidia-modprobe" not in pin.available["x86_64"]
        or f"3:{DRIVER_VERSION}-9.el9" not in (pin.available["x86_64"]["nvidia-modprobe"])
    )


def test_an_index_that_fails_is_read_once_per_run() -> None:
    world = World()
    world.set_meta()
    base = f"{checks.OPENSUSE}/distribution/leap/16.0/repo/oss"
    world.files[f"{base}/repodata/repomd.xml.asc"] = b"not a signature"
    asked: list[str] = []
    download = world.download

    def counting(url: str) -> bytes:
        asked.append(url)
        return download(url)

    world.download = counting  # type: ignore[method-assign]
    _, failed = run(world)
    # Docker, Incus (a marked release) and the driver read it, for both architectures.
    assert asked.count(f"{base}/repodata/repomd.xml.asc") == 1
    assert {f.split(":")[0] for f in failed} >= {
        "packages.docker.opensuse-leap-16.0",
        "packages.incus.opensuse-leap-16.0",
        "packages.nvidia_driver.opensuse-leap-16.0",
    }


def test_a_marked_release_whose_repository_does_not_check_out_is_a_failure() -> None:
    world = World()
    world.set_meta()
    base = "https://download.nvidia.com/opensuse/leap/15.6"
    world.files[f"{base}/repodata/repomd.xml"] += b"<!-- tampered -->"
    text, failed = run(world)
    assert [f.split(":")[0] for f in failed] == ["packages.nvidia_driver.opensuse-leap-15.6"]
    assert "# opensuse-leap-15.6: NOT PINNED: " in text
    assert "# opensuse-leap-15.6: STILL NOT PINNABLE" not in text


def test_a_distribution_package_is_taken_from_the_distribution_only() -> None:
    world = World()
    newer = f"{DRIVER_VERSION}_k6.12.0_160000.99-160000.9.1"
    world.files.update(
        rpm_repo(
            MORE_KEYS["nvidia-opensuse"],
            "https://download.nvidia.com/opensuse/leap/16.0",
            {
                **{
                    p: {arch: [v] for arch in lockpins.APT_ARCHES}
                    for p, v in LOCK["packages"]["nvidia_driver"]["opensuse-leap-16.0"].items()
                },
                KMP: {arch: [newer] for arch in lockpins.APT_ARCHES},
            },
            "x86_64",
        )
    )
    pin = lockpins.pin_rpm_packages(
        world.network(),
        rpm_source("nvidia_driver", "opensuse-leap-16.0"),
        keys_of(world, "nvidia-opensuse", "opensuse"),
        driver=DRIVER_VERSION,
    )
    # NVIDIA's repository's kmp is not openSUSE's signed one: not taken.
    assert (
        pin.versions["x86_64"][KMP] == LOCK["packages"]["nvidia_driver"]["opensuse-leap-16.0"][KMP]
    )


def test_a_fedora_repository_is_read_through_the_metalink() -> None:
    world = World()
    world.set_meta()
    text, failed = run(world)
    assert failed == []
    assert blocks_of(text)["packages.incus"]["fedora-43"] == LOCK["packages"]["incus"]["fedora-43"]
    metalink_url = checks.FEDORA_METALINK.format(repo="updates-released-f43", arch="aarch64")
    assert (
        "# repomd.xml of Fedora updates-released-f43 from"
        f" https://mirror.example/updates-released-f43/aarch64, its sha256 stated by"
        f" {metalink_url} over HTTPS (no signature); "
    ) in text
    # A repomd.xml the metalink does not state is refused.
    repomd = "https://mirror.example/updates-released-f43/aarch64/repodata/repomd.xml"
    world.files[repomd] += b"<!-- changed -->"
    text, failed = run(world)
    assert [f.split(":")[0] for f in failed] == ["packages.incus.fedora-43"]


def test_a_release_the_lock_leaves_unverified_that_still_cannot_be_pinned_is_not_a_failure() -> (
    None
):
    world = World()
    world.set_meta()
    text, failed = run(world)
    assert failed == []
    still = [line for line in text.splitlines() if ": STILL NOT PINNABLE" in line]
    assert [line.split(":")[0] for line in still] == [
        "# opensuse-leap-16.0",
        "# opensuse-leap-15.6",
    ]
    assert "have no package incus" in still[0]
    assert f"has no build of the driver {DRIVER_VERSION}" in still[1]
    assert (
        "# 2 release(s) the lock leaves as TODO(verify) still cannot be pinned;"
        " see the STILL NOT PINNABLE lines"
    ) in text
    # Once the distribution has a build of the release, it is pinned like any other.
    kmp = f"{DRIVER_VERSION}_k6.4.0_150600.23.90-150600.3.90.1"
    world.files.update(
        rpm_repo(
            MORE_KEYS["suse"],
            f"{checks.OPENSUSE}/update/leap/15.6/sle",
            {
                "docker": {
                    a: [LOCK["packages"]["docker"]["opensuse-leap-15.6"]["docker"]]
                    for a in lockpins.APT_ARCHES
                },
                "docker-buildx": {
                    a: [LOCK["packages"]["docker"]["opensuse-leap-15.6"]["docker-buildx"]]
                    for a in lockpins.APT_ARCHES
                },
                KMP: {a: [kmp] for a in lockpins.APT_ARCHES},
                "kernel-default": {a: ["6.4.0-150600.23.90.1"] for a in lockpins.APT_ARCHES},
            },
            "x86_64",
            symbols={
                **{
                    (KMP, a, kmp): ("requires", {"ksym(default:a)": "1"})
                    for a in lockpins.APT_ARCHES
                },
                **{
                    ("kernel-default", a, "6.4.0-150600.23.90.1"): (
                        "provides",
                        {"ksym(default:a)": "1"},
                    )
                    for a in lockpins.APT_ARCHES
                },
            },
        )
    )
    text, failed = run(world)
    assert failed == []
    assert blocks_of(text)["packages.nvidia_driver"]["opensuse-leap-15.6"][KMP] == kmp
    # And so is the oldest kernel its kmp loads into.
    assert blocks_of(text)["nvidia_driver_kernels.releases"]["opensuse-leap-15.6"] == {
        "kernel-default": dict.fromkeys(lockpins.APT_ARCHES, "6.4.0-150600.23.90.1")
    }


def test_a_key_that_cannot_be_pinned_fails_the_releases_that_need_it() -> None:
    world = World()
    world.set_meta()
    del world.files[lockpins.KEY_URLS["nvidia-cuda-rhel9"][0]]
    # EPEL is read through the metalink: its key signs only the packages, which dnf checks.
    del world.files[lockpins.KEY_URLS["epel-10"][0]]
    text, failed = run(world)
    assert [f.split(":")[0] for f in failed] == [
        "repository_keys.keys.epel-10",
        "repository_keys.keys.nvidia-cuda-rhel9",
        "packages.nvidia_driver.el-9",
    ]
    assert failed[-1] == "packages.nvidia_driver.el-9: the key nvidia-cuda-rhel9 is not pinned"
    assert (
        blocks_of(text)["packages.nvidia_driver"]["el-10"]
        == LOCK["packages"]["nvidia_driver"]["el-10"]
    )


# --- the DCGM exporter, the base images, GitHub's keys ----------------------------------------


def test_the_newest_dcgm_release_tag_is_pinned_and_cross_checked() -> None:
    pin = lockpins.pin_dcgm(World().network())
    assert (pin.tag, pin.digest) == ("4.8.10", "sha256:" + "a" * 64)
    assert pin.platforms == ["linux/amd64", "linux/arm64"]
    assert "DCGM_VERSION=4.6.1" in pin.notes[0]


def test_a_dcgm_release_whose_source_names_another_version_is_refused() -> None:
    world = World()
    world.files[lockpins.DCGM_VERSIONS.format(tag="4.8.10")] = b"EXPORTER_VERSION=4.8.9\n"
    with pytest.raises(lockpins.PinError, match=r"EXPORTER_VERSION 4\.8\.9"):
        lockpins.pin_dcgm(world.network())


def test_a_base_image_is_the_newest_signed_build() -> None:
    world = World()
    entry = LOCK["incus_base_images"]["images"]["ubuntu-24.04"]
    pin = lockpins.pin_base_image(world.network(), "ubuntu-24.04", entry)
    # A second build of a day comes after the first one.
    assert pin.build == "20261211.1"
    assert set(pin.rootfs) == set(pin.fingerprints) == {"x86_64", "aarch64"}
    pinned = {**entry, "build": pin.build, "rootfs": pin.rootfs}
    for arch, root in pin.rootfs.items():
        data = world.big[root["url"]]
        assert root["url"].startswith(f"{CLOUD}release-20261211.1/ubuntu-24.04-minimal-")
        assert (root["sha256"], root["size"]) == (hashlib.sha256(data).hexdigest(), len(data))
        meta = image_files.base_metadata(baseimage.describe("ubuntu-24.04", pinned, arch))
        assert pin.fingerprints[arch] == hashlib.sha256(meta + data).hexdigest()
    assert "the newest of 3" in pin.notes[0]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda w: w.big.update(dict.fromkeys(w.big, b"x")), "SHA256SUMS says"),
        (lambda w: w.files.update({f"{CLOUD}release-20261211.1/SHA256SUMS": b""}), "not verify"),
        (lambda w: w.files.update({CLOUD: b"nothing"}), "no dated build"),
        (lambda w: w.big.clear(), "HTTP 404"),
    ],
)
def test_a_base_image_that_does_not_check_out_is_not_pinned(
    change: Callable[[World], object], message: str
) -> None:
    world = World()
    change(world)
    entry = LOCK["incus_base_images"]["images"]["ubuntu-24.04"]
    with pytest.raises((lockpins.PinError, net.FetchError), match=message):
        lockpins.pin_base_image(world.network(), "ubuntu-24.04", entry)


def test_github_keys_need_two_agreeing_sources() -> None:
    world = World()
    with pytest.raises(lockpins.PinError, match="at least 2 agreeing sources, 1 reachable"):
        lockpins.pin_github_keys(world.network())
    world.set_meta()
    keys, lines = lockpins.pin_github_keys(world.network())
    assert keys == {"ssh-ed25519": ED25519, "ecdsa-sha2-nistp256": ECDSA, "ssh-rsa": RSA}
    assert "not reachable: the server (ssh-keyscan github.com): no keys" in lines
    world.keyscan_output = f"github.com ssh-ed25519 {ED25519}\ngithub.com ssh-rsa {RSA}\n"
    with pytest.raises(lockpins.PinError, match="ecdsa-sha2-nistp256: the server"):
        lockpins.pin_github_keys(world.network())


def test_github_keys_whose_published_fingerprint_differs_are_refused() -> None:
    world = World()
    world.set_meta()
    meta = json.loads(world.files[lockpins.GITHUB_META])
    meta["ssh_key_fingerprints"]["SHA256_RSA"] = lockpins.ssh_fingerprint(ED25519)
    world.files[lockpins.GITHUB_META] = json.dumps(meta).encode()
    with pytest.raises(lockpins.PinError, match="published fingerprint of ssh-rsa"):
        lockpins.pin_github_keys(world.network())


# --- the GPU list of the NVIDIA driver ---------------------------------------------------------


def test_the_gpu_list_is_pinned_from_the_signed_index_and_cross_checked() -> None:
    (pin,) = lockpins.pin_nvidia_gpus(World().network(), LOCK, UBUNTU_CODENAMES)
    assert pin.version == DRIVER_VERSION
    assert pin.gpus.open_module == ("1E04", "2786")  # neither Pascal nor Kepler
    assert pin.gpus.current == ("1D01", "1E04", "2786")  # Kepler needs the legacy branch
    assert pin.sha256 == hashlib.sha256(SUPPORTED_GPUS).hexdigest()
    assert pin.source.startswith(f"{lockpins.UBUNTU_ARCHIVE}/pool/restricted/")
    assert "noble-updates restricted: InRelease signed" in pin.notes[0]
    assert "equal NVIDIA's open-gpu-kernel-modules README" in pin.notes[1]
    assert pin.notes[2].startswith("the same file in ubuntu-22.04")
    entry = yaml.safe_load("\n".join(lockpins.render_gpu_pins([pin])))[DRIVER_VERSION]
    assert entry["open_module"] == ["1E04", "2786"]
    assert nvidia_gpus.verify_entry(DRIVER_VERSION, entry, World().download, extract) == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("open-modaliases", "the Modaliases of the open driver package differs: missing 2786"),
        ("readme", "NVIDIA's README table differs: missing 2786"),
        ("readme-turing", "no longer states which GPUs"),
        ("package", "the index says otherwise"),
        ("signature", "BAD signature"),
        ("injected", "InRelease says"),
    ],
)
def test_a_gpu_list_that_does_not_check_out_is_refused(change: str, message: str) -> None:
    world = World()
    readme = nvidia_gpus.README_URL.format(version=DRIVER_VERSION)
    noble = f"{lockpins.UBUNTU_ARCHIVE}/dists/noble-updates/InRelease"
    if change == "open-modaliases":
        world.files.update(ubuntu_restricted("ubuntu-24.04", "noble", open_ids=("1E04",)))
    elif change == "readme":
        world.files[readme] = README.replace("| NVIDIA GeForce RTX 4070 |", "|").encode()
    elif change == "readme-turing":
        world.files[readme] = README.replace("Turing", "Volta").encode()
    elif change == "package":
        deb = next(u for u in world.files if u.endswith(".deb") and "24.04" in u)
        world.files[deb] += b"tampered"
    elif change == "injected":
        # Unsigned text before the signed block, stating another index's hash. The index's
        # copy by the signed hash is gone, so it is read by its name; the copy by the stated
        # hash is there, but never asked for.
        index = noble.replace("InRelease", "restricted/binary-amd64/Packages.gz")
        evil = gzip.compress(b"Package: nvidia-driver-580-open\nVersion: 9:evil\n", mtime=0)
        directory = index.rsplit("/", 1)[0]
        del world.files[by_hash(world.files[index], directory)]
        world.files[index] = evil
        world.files[by_hash(evil, directory)] = evil
        world.files[noble] = (
            b"SHA256:\n "
            + hashlib.sha256(evil).hexdigest().encode()
            + b" 1 restricted/binary-amd64/Packages.gz\n\n"
            + world.files[noble]
        )
    else:
        world.files[noble] += b"tampered"
    with pytest.raises(lockpins.PinError, match=message):
        lockpins.pin_nvidia_gpus(world.network(), LOCK, UBUNTU_CODENAMES)


def test_the_gpu_list_is_read_by_hash_and_its_notes_name_the_index() -> None:
    # Ubuntu's release files say Acquire-By-Hash: with every restricted index gone by its name,
    # the copies by hash serve, and the notes still name each index by its name.
    world = World()
    named = [u for u in world.files if "/restricted/binary-" in u and u.endswith("Packages.gz")]
    index = f"{lockpins.UBUNTU_ARCHIVE}/dists/noble-updates/restricted/binary-amd64/Packages.gz"
    digest = hashlib.sha256(world.files[index]).hexdigest()
    for url in named:
        del world.files[url]
    (pin,) = lockpins.pin_nvidia_gpus(world.network(), LOCK, UBUNTU_CODENAMES)
    assert pin.version == DRIVER_VERSION
    assert (
        "noble-updates restricted: InRelease signed by the Ubuntu archive keyring;"
        f" Packages.gz sha256 {digest})"
    ) in pin.notes[0]


def test_the_gpu_list_is_read_as_nvidia_documents_it() -> None:
    mixed = {"chips": [{"devid": "0x1E04", "features": ["kernelopen"]}, {"devid": "0x1E04"}]}
    with pytest.raises(nvidia_gpus.GpuListError, match="open-module and other entries: 1E04"):
        nvidia_gpus.parse_supported_gpus(json.dumps(mixed).encode())
    with pytest.raises(nvidia_gpus.GpuListError, match="bad devid"):
        nvidia_gpus.parse_supported_gpus(b'{"chips": [{"devid": "1E04"}]}')
    with pytest.raises(nvidia_gpus.GpuListError, match=r"not a supported-gpus\.json"):
        nvidia_gpus.parse_supported_gpus(b"[]")
    assert nvidia_gpus.upstream_version("1:580.178.04-0ubuntu0.24.04.1") == "580.178.04"
    assert nvidia_gpus.branch_of("nvidia-driver-580-open") == "580"
    assert nvidia_gpus.branch_of("nvidia-driver-580") is None


def test_lock_check_recomputes_the_pinned_list() -> None:
    (pin,) = lockpins.pin_nvidia_gpus(World().network(), LOCK, UBUNTU_CODENAMES)
    entry = yaml.safe_load("\n".join(lockpins.render_gpu_pins([pin])))[DRIVER_VERSION]
    files = World().files
    assert nvidia_gpus.verify_entry(DRIVER_VERSION, entry, files.__getitem__, extract) == []
    assert entry["proprietary_only"] == ["1D01"]
    changed = {**entry, "open_module": ["1E04"], "proprietary_only": []}
    assert nvidia_gpus.verify_entry(DRIVER_VERSION, changed, files.__getitem__, extract) == [
        f"the open_module list of {DRIVER_VERSION} differs from the pinned list",
        f"the proprietary_only list of {DRIVER_VERSION} differs from the pinned list",
    ]
    files[entry["source"]] += b"tampered"
    (problem,) = nvidia_gpus.verify_entry(DRIVER_VERSION, entry, files.__getitem__, extract)
    assert "has sha256" in problem


# --- the whole run ------------------------------------------------------------------------------


def test_the_run_prints_every_section_in_the_lock_format() -> None:
    world = World()
    world.set_meta()
    text, failed = run(world)
    assert failed == []
    blocks = {}
    for block in text.split("# --- ")[1:]:
        header, _, body = block.partition("\n")
        blocks[header.split(" ")[0]] = yaml.safe_load(body)
    assert blocks["repository_keys.keys"]["zabbly"] == {
        "urls": list(lockpins.KEY_URLS["zabbly"]),
        "fingerprint": ZABBLY_FP,
    }
    # Zabbly's builds differ per architecture: a version for each; Tailscale's do not.
    assert blocks["packages.incus"]["ubuntu-24.04"] == dict.fromkeys(INCUS_PACKAGES, INCUS_BUILDS)
    assert blocks["packages.tailscale"]["debian-13"] == {"tailscale": "1.104.1"}
    incus = text.split("# --- packages.incus ", 1)[1].split("# --- ", 1)[0]
    differ = "# a version per architecture for incus, incus-base, incus-client: the builds differ"
    assert incus.count(differ) == 4
    tailscale = text.split("# --- packages.tailscale ", 1)[1].split("# --- ", 1)[0]
    assert "the same versions on x86_64 and aarch64" in tailscale
    assert "per architecture" not in tailscale
    assert blocks["containers.images.dcgm_exporter"]["dcgm_exporter"]["tag"] == "4.8.10"
    sizes = blocks["containers.images.<name>.sizes"]
    assert set(sizes) == set(LOCK["containers"]["images"])
    assert sizes["vllm"] == {"sizes": {"linux/amd64": 1000, "linux/arm64": 1023}}
    # The printed block replaces the lock's keys of the same names.
    block = blocks["incus_base_images.images.<name>"]["ubuntu-24.04"]
    assert set(block) == {"build", "rootfs", "fingerprints"}
    renewed = checks.load(ROOT / "versions.lock.yml")
    renewed["incus_base_images"]["images"]["ubuntu-24.04"] |= block
    assert checks.schema_findings(renewed) == []
    assert set(blocks["github_ssh_host_keys.keys"]) == set(lockpins.SSH_KEY_TYPES)
    assert blocks["nvidia_driver_gpus.releases"][DRIVER_VERSION]["open_module"] == ["1E04", "2786"]
    # The oldest kernel build from which on every build provides the pinned kmp's symbols.
    assert blocks["nvidia_driver_kernels.releases"] == {
        "opensuse-leap-16.0": {"kernel-default": LEAP160_FLOORS}
    }
    assert text.startswith("# make lock-pins 2026-10-17T12:00:00Z")


def test_a_section_that_cannot_be_pinned_is_named_and_the_rest_is_printed() -> None:
    world = World()  # no meta API, no ssh-keyscan
    del world.files[lockpins.KEY_URLS["zabbly"][0]]
    text, failed = run(world)
    assert [f.split(":")[0] for f in failed] == [
        "repository_keys.keys.zabbly",
        "packages.incus.ubuntu-24.04",
        "packages.incus.ubuntu-26.04",
        "packages.incus.ubuntu-22.04",
        "packages.incus.debian-13",
        "github_ssh_host_keys",
    ]
    assert "# zabbly: NOT PINNED" in text
    assert 'ubuntu-24.04: {tailscale: "1.104.1"}' in text
    assert "# 6 section(s) not pinned" in text


# --- gpgv, for real ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("gpg") is None or shutil.which("gpgv") is None, reason="needs gpg")
def test_the_signature_check_runs_gpgv_with_only_the_pinned_key(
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
    signed = gpg("--clearsign", data=b"Suite: test\n")
    keyring = gpg("--export")
    assert lockpins._gpgv(keyring, signed) == "Suite: test\n"
    # Unsigned text before the signed block is not in what is read.
    assert lockpins._gpgv(keyring, b"Suite: evil\n\n" + signed) == "Suite: test\n"
    assert lockpins._gpgv(keyring, signed + b"Suite: evil\n") == "Suite: test\n"
    with pytest.raises(lockpins.PinError, match="does not verify"):
        lockpins._gpgv(keyring, signed.replace(b"Suite: test", b"Suite: evil"))
    other = public_key_packet(b"another key")
    with pytest.raises(lockpins.PinError, match="does not verify"):
        lockpins._gpgv(other, signed)


# --- the target ---------------------------------------------------------------------------------


def test_make_lock_pins_runs_the_tool_and_is_documented() -> None:
    makefile = (ROOT / "Makefile").read_text()
    assert "\nlock-pins: $(VENV)/.synced ## Maintainers only:" in makefile
    assert "$(LOCKCHECK).lockpins" in makefile
    page = (ROOT / "docs" / "how-to" / "pin-vendor-sources.md").read_text()
    assert "make lock-pins" in page
    # The wheel shortcut of one development environment is no documented path.
    assert "ansible-14.4.0-py3-none-any.whl" not in page


# --- every apt pin: Docker, the Toolkit's flat repository, the driver, pins gone ---------------


def blocks_of(text: str) -> dict[str, Any]:
    out = {}
    for block in text.split("# --- ")[1:]:
        header, _, body = block.partition("\n")
        out[header.split(" ")[0]] = yaml.safe_load(body)
    return out


def test_docker_the_toolkit_and_the_driver_are_pinned_from_their_signed_indexes() -> None:
    world = World()
    world.set_meta()
    text, failed = run(world)
    assert failed == []
    blocks = blocks_of(text)
    assert blocks["packages.docker"]["ubuntu-26.04"] == dict.fromkeys(DOCKER_PACKAGES, "2")
    assert blocks["packages.docker"]["debian-13"] == dict.fromkeys(DOCKER_PACKAGES, "2")
    assert blocks["packages.nvidia_container_toolkit"]["ubuntu-24.04"] == dict.fromkeys(
        CTK_PACKAGES, "1.20.1-1"
    )
    # The flat repository: one release file per architecture, its URI naming it.
    for arch in ("amd64", "arm64"):
        base = f"https://nvidia.github.io/libnvidia-container/stable/deb/{arch}"
        assert f"{base}/Packages.gz sha256 " in text
    # The driver: the newest version in Ubuntu's restricted pocket, -updates first.
    driver = blocks["packages.nvidia_driver"]
    assert set(driver) == {*UBUNTU_CODENAMES, "el-9", "el-10", "opensuse-leap-16.0"}
    for release, pinned in DRIVER.items():
        assert driver[release] == pinned
    assert "resolute-security restricted: InRelease signed by the Ubuntu archive keyring" in text


def test_a_pinned_version_gone_from_its_index_is_reported() -> None:
    world = World()
    world.set_meta()
    lock = pinned_lock()
    lock["packages"]["incus"]["ubuntu-24.04"] = {"incus": "1:6.0.5-x-old"}
    lock["packages"]["nvidia_driver"]["ubuntu-26.04"] = {"nvidia-driver-580-open": "570.1-0"}
    text, failed = run(world, lock)
    gone = [f for f in failed if "no longer in its index" in f]
    assert gone == [
        "packages.incus.ubuntu-24.04: the pinned incus 1:6.0.5-x-old is no longer in its index;"
        " apt cannot install it",
        # One version installs on every architecture: looked up in each.
        "packages.incus.ubuntu-24.04: the pinned incus (aarch64) 1:6.0.5-x-old is no longer in"
        " its index; apt cannot install it",
        "packages.nvidia_driver.ubuntu-26.04: the pinned nvidia-driver-580-open 570.1-0 is no"
        " longer in its index; apt cannot install it",
        "packages.nvidia_driver.ubuntu-26.04: the pinned nvidia-driver-580-open (aarch64) 570.1-0"
        " is no longer in its index; apt cannot install it",
    ]
    assert "# NOT IN THE INDEX: packages.incus.ubuntu-24.04" in text
    # Counted on their own; the one section not pinned is the GPU list of the
    # driver version the lock now names.
    assert "# 4 pinned version(s) not in their index; see the NOT IN THE INDEX lines" in text
    assert "# 1 section(s) not pinned; see the NOT PINNED lines" in text
    assert [f.split(":")[0] for f in failed if lockpins.GONE not in f] == ["nvidia_driver_gpus"]
    # The new pin is still printed for the maintainer to paste.
    assert blocks_of(text)["packages.incus"]["ubuntu-24.04"] == dict.fromkeys(
        INCUS_PACKAGES, INCUS_BUILDS
    )


def test_a_version_per_architecture_is_looked_up_in_its_architecture() -> None:
    world = World()
    world.set_meta()
    lock = pinned_lock()
    # Listed for its own architecture only: not gone.
    lock["packages"]["incus"]["ubuntu-24.04"] = {
        "incus": {"x86_64": "1:6.0.6-x-202603272003", "aarch64": "1:6.0.6-x-202603272249"}
    }
    # The aarch64 version gone (and listed for amd64 only), the x86_64 one still there.
    lock["packages"]["incus"]["debian-13"] = {
        "incus": {"x86_64": "1:6.0.6-x-202603272003", "aarch64": "1:6.0.6-x-202603272003"}
    }
    # A package's one version installs on every architecture: the aarch64
    # index does not list it, so it is gone there.
    lock["packages"]["incus"]["ubuntu-22.04"] = {"incus": "1:6.0.6-x-202603272003"}
    # A marked version is left to the marker check.
    lock["packages"]["incus"]["ubuntu-26.04"] = {
        "incus": {"x86_64": "1:6.0.6-x-202603272003", "aarch64": "TODO(verify)"}
    }
    text, failed = run(world, lock)
    assert failed == [
        "packages.incus.ubuntu-22.04: the pinned incus (aarch64) 1:6.0.6-x-202603272003 is no"
        " longer in its index; apt cannot install it",
        "packages.incus.debian-13: the pinned incus (aarch64) 1:6.0.6-x-202603272003 is no"
        " longer in its index; apt cannot install it",
    ]
    assert text.count("# NOT IN THE INDEX: ") == 2


def test_package_pins_render_one_version_or_one_per_architecture() -> None:
    versions = {
        "x86_64": {"incus": "1:6.0.7-a", "incus-client": "2"},
        "aarch64": {"incus": "1:6.0.7-b", "incus-client": "2"},
    }
    rendered = lockpins.render_package_pins(versions)
    assert rendered == 'incus: {x86_64: "1:6.0.7-a", aarch64: "1:6.0.7-b"}, incus-client: "2"'
    assert yaml.safe_load(f"{{{rendered}}}") == {
        "incus": {"x86_64": "1:6.0.7-a", "aarch64": "1:6.0.7-b"},
        "incus-client": "2",
    }


def test_a_marked_pin_and_a_package_outside_the_layout_are_not_reported_gone() -> None:
    world = World()
    world.set_meta()
    # Zabbly's noble index also lists a package the layout does not install.
    world.files.update(
        apt_repo(
            "https://pkgs.zabbly.com/incus/lts-6.0/dists/noble",
            {
                arch: {
                    **{p: ["1:6.0.6-x-202603272003"] for p in INCUS_PACKAGES},
                    "incus-extra": ["7"],
                }
                for arch in ("amd64", "arm64")
            },
        )
    )
    lock = pinned_lock()
    lock["packages"]["incus"]["ubuntu-24.04"] = {
        "incus": "1:6.0.6-x-202603272003",
        "incus-extra": "7",
    }
    lock["packages"]["docker"]["ubuntu-26.04"]["docker-ce"] = "TODO(verify)"
    text, failed = run(world, lock)
    assert failed == []
    assert "NOT IN THE INDEX" not in text


def restricted_suite(world: World, suite: str, stanzas: str) -> None:
    """Replace a suite's signed restricted indexes in Ubuntu's archives (amd64 and arm64)."""
    for arch in lockpins.UBUNTU_ARCHIVES:
        world.files.update(ubuntu_signed(suite, stanzas, arch))


def test_the_driver_is_the_newest_over_its_three_suites() -> None:
    (pinned,) = DRIVER["ubuntu-26.04"].values()
    for suite in ("resolute-security", "resolute"):
        world = World()
        world.set_meta()
        restricted_suite(world, suite, "Package: nvidia-driver-580-open\nVersion: 580.999-0\n")
        text, failed = run(world)
        driver = blocks_of(text)["packages.nvidia_driver"]["ubuntu-26.04"]
        assert driver == {"nvidia-driver-580-open": "580.999-0"}, suite
        # Still listed: the lock's version is not gone. The rpm releases take the Ubuntu
        # pins' release, and the Ubuntu releases no longer agree on one.
        assert failed == [
            f"packages.nvidia_driver.{release}: the rpm releases take the upstream release of"
            f" the Ubuntu pins, and those pinned ['{DRIVER_VERSION}', '580.999']"
            # Leap 15.6 too, though the lock leaves it unverified: this is no
            # missing build but pins that disagree.
            for release in ("el-9", "el-10", "opensuse-leap-15.6", "opensuse-leap-16.0")
        ], suite
        assert pinned != "580.999-0"


def test_a_driver_package_in_no_suite_or_a_suite_that_fails_is_not_pinned() -> None:
    world = World()
    world.set_meta()
    lock = pinned_lock()
    lock["packages"]["nvidia_driver"]["ubuntu-22.04"] = {"nvidia-driver-999-open": "1"}
    # resolute-security's index (its copy by hash) no longer matches the hash its release
    # file states.
    directory = f"{lockpins.UBUNTU_ARCHIVE}/dists/resolute-security/restricted/binary-amd64"
    security = by_hash(world.files[f"{directory}/Packages.gz"], directory)
    world.files[security] = gzip.compress(b"Package: other\nVersion: 1\n", mtime=0)
    text, failed = run(world, lock)
    driver = [f for f in failed if f.startswith("packages.nvidia_driver.")]
    # In the lock's order: 24.04, 22.04, 26.04.
    assert [f.split(":")[0] for f in driver] == [
        "packages.nvidia_driver.ubuntu-22.04",
        "packages.nvidia_driver.ubuntu-26.04",
    ]
    named = f"{directory}/Packages.gz"
    assert f"{named} (its copy by hash {security}) has SHA256" in driver[1]
    assert any("has no package nvidia-driver-999-open" in f for f in driver)
    assert "# ubuntu-26.04: NOT PINNED:" in text
    assert "NOT IN THE INDEX" not in text


def test_the_tools_key_urls_are_the_locks() -> None:
    for name, urls in lockpins.KEY_URLS.items():
        assert list(urls) == LOCK["repository_keys"]["keys"][name]["urls"], name


def test_a_key_the_lock_does_not_pin_is_not_pinned_and_named() -> None:
    world = World()
    with pytest.raises(lockpins.PinError, match="the lock pins no key nope with a URL"):
        lockpins.lock_key(world.network(), LOCK, "nope")


def test_a_vendor_key_is_the_lock_s_own_and_its_fingerprint_is_checked() -> None:
    world = World()
    world.set_meta()
    world.files[LOCK["repository_keys"]["keys"]["docker-deb"]["urls"][0]] = armored(TAILSCALE)
    text, failed = run(world)
    docker = [f for f in failed if f.startswith("packages.docker.")]
    assert len(docker) == 4
    assert f"holds {TAILSCALE_FP}, the lock pins " in docker[0]
    assert "# ubuntu-26.04: NOT PINNED:" in text


def test_every_component_a_repository_names_is_read() -> None:
    world = World()
    base = "https://pkgs.zabbly.com/incus/lts-6.0/dists/noble"
    world.files.update(
        {
            f"{base}/main/binary-{arch}/Packages.gz": packages_index({"incus": ["1"]}, arch)
            for arch in ("amd64", "arm64")
        }
    )
    world.files.update(
        {
            f"{base}/extra/binary-{arch}/Packages.gz": packages_index({"incus-ui": ["2"]}, arch)
            for arch in ("amd64", "arm64")
        }
    )
    files = {
        p: world.files[f"{base}/{p}"]
        for p in (
            "main/binary-amd64/Packages.gz",
            "main/binary-arm64/Packages.gz",
            "extra/binary-amd64/Packages.gz",
            "extra/binary-arm64/Packages.gz",
        )
    }
    world.files[f"{base}/InRelease"] = in_release(files, components="main extra")
    source = sources_of("incus", "ubuntu-24.04")
    two = lockpins.AptSource(
        source.component,
        source.release,
        source.repo_name,
        {**source.repo, "components": ["main", "extra"]},
        ("incus", "incus-ui"),
    )
    key = lockpins.pin_key(world.network(), "zabbly")
    pin = lockpins.pin_packages(world.network(), two, "noble", key)
    assert pin.versions["x86_64"] == {"incus": "1", "incus-ui": "2"}
    assert len(pin.index) == 4


# --- Valid-Until, one-version pins on arm64, flat repositories --------------------------------


@pytest.mark.parametrize(
    ("valid_until", "problem"),
    [
        ("Sat, 17 Oct 2026 11:59:59 UTC", "has passed"),
        ("Sat, 17 Oct 2026 12:00:00 UTC", "has passed"),
        ("next week", "is not a date"),
    ],
)
def test_a_release_file_past_its_valid_until_is_not_pinned(valid_until: str, problem: str) -> None:
    world = World()
    world.set_meta()
    base = "https://pkgs.zabbly.com/incus/lts-6.0/dists/noble"
    files = {
        p: world.files[f"{base}/{p}"]
        for p in ("main/binary-amd64/Packages.gz", "main/binary-arm64/Packages.gz")
    }
    world.files[f"{base}/InRelease"] = in_release(files, extra=f"Valid-Until: {valid_until}\n")
    text, failed = run(world)
    (incus,) = [f for f in failed if f.startswith("packages.incus.")]
    assert incus.startswith("packages.incus.ubuntu-24.04:")
    assert f"{base}/InRelease: Valid-Until" in incus
    assert valid_until in incus
    assert problem in incus
    assert "ubuntu-24.04: NOT PINNED:" in text


def test_a_release_file_valid_until_later_is_pinned() -> None:
    world = World()
    world.set_meta()
    base = "https://pkgs.zabbly.com/incus/lts-6.0/dists/noble"
    files = {
        p: world.files[f"{base}/{p}"]
        for p in ("main/binary-amd64/Packages.gz", "main/binary-arm64/Packages.gz")
    }
    world.files[f"{base}/InRelease"] = in_release(
        files, extra="Valid-Until: Sat, 17 Oct 2026 12:00:01 UTC\n"
    )
    _text, failed = run(world)
    assert failed == []


def test_a_driver_suite_past_its_valid_until_in_the_ports_archive_is_not_pinned() -> None:
    world = World()
    world.set_meta()
    base = f"{lockpins.UBUNTU_ARCHIVES['arm64']}/dists/noble-updates"
    path = "restricted/binary-arm64/Packages.gz"
    world.files[f"{base}/InRelease"] = in_release(
        {path: world.files[f"{base}/{path}"]},
        components="main restricted",
        extra="Valid-Until: Thu, 01 Jan 2026 00:00:00 UTC\n",
    )
    _text, failed = run(world)
    (driver,) = [f for f in failed if f.startswith("packages.nvidia_driver.")]
    assert driver.startswith("packages.nvidia_driver.ubuntu-24.04:")
    assert f"{base}/InRelease: Valid-Until Thu, 01 Jan 2026 00:00:00 UTC has passed" in driver


def test_the_driver_is_the_newest_version_both_architectures_list() -> None:
    world = World()
    world.set_meta()
    (pinned,) = DRIVER["ubuntu-26.04"].values()
    # A newer build on amd64 alone: arm64 does not list it, so the pin stays.
    world.files.update(
        ubuntu_signed(
            "resolute-security", "Package: nvidia-driver-580-open\nVersion: 580.999-0\n", "amd64"
        )
    )
    text, failed = run(world)
    assert failed == []
    driver = blocks_of(text)["packages.nvidia_driver"]["ubuntu-26.04"]
    assert driver == {"nvidia-driver-580-open": pinned}
    assert "# one version for amd64 and arm64, the newest both list, as the lock pins it" in text
    assert "amd64 only" not in text


def test_a_driver_with_no_version_both_architectures_list_is_not_pinned() -> None:
    world = World()
    world.set_meta()
    for suite in ("resolute-updates", "resolute-security", "resolute"):
        world.files.update(
            ubuntu_signed(suite, "Package: nvidia-driver-580-open\nVersion: 580.2-0\n", "arm64")
        )
    text, failed = run(world)
    driver = [f for f in failed if f.startswith("packages.nvidia_driver.")]
    assert driver == [
        "packages.nvidia_driver.ubuntu-26.04: nvidia-driver-580-open has no version Ubuntu lists"
        " for both amd64 and arm64 in resolute; the lock pins one driver version for every"
        " architecture"
    ]
    assert "# ubuntu-26.04: NOT PINNED:" in text


def test_a_driver_package_missing_from_the_ports_archive_is_named_with_arm64() -> None:
    world = World()
    world.set_meta()
    for suite in ("noble-updates", "noble-security", "noble"):
        world.files.update(ubuntu_signed(suite, "Package: other\nVersion: 1\n", "arm64"))
    _text, failed = run(world)
    (driver,) = [f for f in failed if f.startswith("packages.nvidia_driver.")]
    assert driver.startswith("packages.nvidia_driver.ubuntu-24.04:")
    assert "Ubuntu's restricted pocket for noble (arm64) has no package nvidia-driver-580" in driver


def test_a_flat_repository_of_every_architecture_keeps_each_architectures_packages() -> None:
    world = World()
    world.set_meta()
    sources = copy.deepcopy(SOURCES)
    flat = "https://example.com/flat"
    sources["repositories"]["nvidia-container-toolkit-deb"]["uri"] = flat
    # One index for both architectures: arm64 has a newer build than amd64.
    stanzas = [
        f"Package: {p}\nVersion: {v}\nArchitecture: {a}\n"
        for p in CTK_PACKAGES
        for a, v in (("amd64", "1.20.1-1"), ("arm64", "1.20.1-1"), ("arm64", "1.20.2-1"))
    ]
    stanzas.append("Package: libnvidia-container1\nVersion: 9.9.9-1\nArchitecture: riscv64\n")
    index = gzip.compress("\n".join(stanzas).encode(), mtime=0)
    world.files[f"{flat}/Packages.gz"] = index
    world.files[f"{flat}/InRelease"] = in_release({"Packages.gz": index})
    text, failed = lockpins.run(pinned_lock(), sources, FACTS, world.network(), NOW)
    assert failed == []
    ctk = blocks_of(text)["packages.nvidia_container_toolkit"]["ubuntu-24.04"]
    assert ctk == {p: {"x86_64": "1.20.1-1", "aarch64": "1.20.2-1"} for p in CTK_PACKAGES}
    # Read for both architectures, named once per release (four releases).
    assert text.count(f"{flat}/Packages.gz sha256 ") == 4


def test_a_release_file_naming_a_field_twice_is_not_pinned() -> None:
    world = World()
    world.set_meta()
    base = "https://pkgs.zabbly.com/incus/lts-6.0/dists/noble"
    files = {
        p: world.files[f"{base}/{p}"]
        for p in ("main/binary-amd64/Packages.gz", "main/binary-arm64/Packages.gz")
    }
    world.files[f"{base}/InRelease"] = in_release(
        files,
        extra=(
            "Valid-Until: Sun, 18 Oct 2026 12:00:00 UTC\n"
            "valid-until: Fri, 16 Oct 2026 12:00:00 UTC\n"
        ),
    )
    _text, failed = run(world)
    assert [f for f in failed if f.startswith("packages.incus.")] == [
        f"packages.incus.ubuntu-24.04: {base}/InRelease: a paragraph names the field"
        " 'valid-until' twice"
    ]


# --- the oldest kernel of a kmp -----------------------------------------------------------------


def test_the_oldest_kernel_is_read_from_the_releases_signed_repositories() -> None:
    world = World()
    key_of = keys_of(world, "opensuse", "suse", "opensuse-backports", "nvidia-opensuse")
    cache: lockpins.PrimaryCache = {}
    symbols = checks.kernel_symbol_query(SOURCES)
    assert symbols == rpmindex.SymbolQuery(
        frozenset({"nvidia-open-driver-G06-signed-kmp-default"}), frozenset({"kernel-default"})
    )
    source = rpm_source("nvidia_driver", "opensuse-leap-16.0")
    pin = lockpins.pin_rpm_packages(
        world.network(), source, key_of, driver=DRIVER_VERSION, cache=cache, symbols=symbols
    )
    floor = lockpins.pin_kernel_floor(
        world.network(), pin, sources=SOURCES, key_of=key_of, cache=cache, symbols=symbols
    )
    assert floor == ("kernel-default", LEAP160_FLOORS)
    # A source without kernel_symbols, and a kmp no kernel build serves.
    el = lockpins.PackagePin("nvidia_driver", "el-9", {}, "x", [], {})
    with pytest.raises(lockpins.PinError, match="el-9 names no kernel_symbols"):
        lockpins.pin_kernel_floor(
            world.network(), el, sources=SOURCES, key_of=key_of, cache=cache, symbols=symbols
        )
    kmp = "nvidia-open-driver-G06-signed-kmp-default"
    other = lockpins.PackagePin(
        "nvidia_driver",
        "opensuse-leap-16.0",
        {arch: {kmp: "580.1.1_k6.12.0_160000.5-160000.1.1"} for arch in lockpins.APT_ARCHES},
        "x",
        [],
        {},
    )
    with pytest.raises(lockpins.PinError, match="requires no kernel symbol"):
        lockpins.pin_kernel_floor(
            world.network(), other, sources=SOURCES, key_of=key_of, cache=cache, symbols=symbols
        )


def test_a_kmp_no_kernel_build_loads_fails_the_run() -> None:
    world = World()
    world.set_meta()
    base = f"{checks.OPENSUSE}/distribution/leap/16.0/repo/oss"
    pins = LOCK["packages"]
    kmp = "nvidia-open-driver-G06-signed-kmp-default"
    driver160 = pins["nvidia_driver"]["opensuse-leap-16.0"]

    def each_arch(version: str) -> dict[str, list[str]]:
        return {arch: [version] for arch in lockpins.APT_ARCHES}

    listed = {
        **{p: each_arch(v) for p, v in pins["docker"]["opensuse-leap-16.0"].items()},
        kmp: each_arch(driver160[kmp]),
        "kernel-default": each_arch("6.12.0-160000.1.1"),
    }
    needs = ("requires", {"ksym(default:a)": "0000000a"})
    symbols = {(kmp, arch, driver160[kmp]): needs for arch in lockpins.APT_ARCHES}
    world.files.update(rpm_repo(MORE_KEYS["opensuse"], base, listed, "x86_64", symbols=symbols))
    text, failed = run(world)
    assert [f for f in failed if "kernel" in f] == [
        "nvidia_driver_kernels.releases.opensuse-leap-16.0: the newest kernel-default build"
        " (x86_64) of opensuse-leap-16.0 does not provide every kernel symbol"
        f" {kmp} {driver160[kmp]} requires"
    ]
    assert "# opensuse-leap-16.0: NOT PINNED: the newest kernel-default build" in text


def test_no_oldest_kernel_without_the_kmp_pin_says_why() -> None:
    world = World()
    world.set_meta()
    base = f"{checks.OPENSUSE}/distribution/leap/16.0/repo/oss"
    docker = LOCK["packages"]["docker"]["opensuse-leap-16.0"]
    listed = {p: {arch: [v] for arch in lockpins.APT_ARCHES} for p, v in docker.items()}
    # Leap 16.0's index has no kmp: its driver pin fails, so no floor is computed.
    world.files.update(rpm_repo(MORE_KEYS["opensuse"], base, listed, "x86_64"))
    text, failed = run(world)
    assert [f.split(":")[0] for f in failed] == ["packages.nvidia_driver.opensuse-leap-16.0"]
    assert blocks_of(text)["nvidia_driver_kernels.releases"] is None
    assert (
        "# --- nvidia_driver_kernels.releases\n# none: no release whose driver source names"
        " kernel_symbols got its driver pins in this run\n"
    ) in text
