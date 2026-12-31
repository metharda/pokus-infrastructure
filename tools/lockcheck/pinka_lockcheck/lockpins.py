"""Pin the vendor sources the lock cannot verify from its own data, checked and printed.

Maintainer tooling (``make lock-pins``), run only by a maintainer when pinning
or upgrading these sources; users and bootstrap never run it. It reads public
URLs and prints; it installs and changes nothing, and its output is reviewed
before it is committed. It covers:

* the repository keys of :data:`KEY_URLS` (Zabbly's Incus LTS, Tailscale,
  openSUSE, SUSE, openSUSE Backports, Fedora's and EPEL's per release,
  NVIDIA's CUDA repositories and its openSUSE repository): each key file is
  downloaded and its primary fingerprint computed with
  :mod:`pinka_lockcheck.openpgp`; every listed URL must carry the same single
  key. Each fingerprint is printed with where it was taken from, and
  cross-checked against a second source where one exists: the fingerprint the
  publisher shows elsewhere (Zabbly's README on GitHub, :data:`FINGERPRINT_PAGES`)
  and the key that keyserver.ubuntu.com returns for that fingerprint;
* the package versions of every apt release of the lock whose component
  comes from a vendor repository (Docker, the NVIDIA Container Toolkit, Incus
  from Zabbly, Tailscale; Docker's and the Toolkit's keys as the lock pins
  them, their fingerprints checked), with the repository layout of
  ``ansible/component-sources.yml``: the release file (``InRelease``) must
  carry a valid signature of that key (checked with ``gpgv``; only the text
  gpgv verified is read), name the components the layout uses and list the
  package indexes with the hash it states (every component; a flat
  repository's index next to its release file); the newest version of every
  package the component installs is read for x86_64 and aarch64, and printed
  as one version where both are the same, else as
  ``{x86_64: <version>, aarch64: <version>}`` (Zabbly builds each
  architecture separately);
* the package versions of every rpm release of the lock (``fedora-<n>``,
  ``el-<n>``, ``opensuse-leap-<version>``) whose component's entry is
  verified, for x86_64 and aarch64 (``$basearch``), from the repositories
  :func:`pinka_lockcheck.checks.rpm_repositories` names (a vendor's, its
  ``extra_repos``, the distribution's own): ``repodata/repomd.xml`` must
  carry a valid detached signature (``repomd.xml.asc``) of the repository's
  key (checked with ``gpgv``), or for Fedora's and EPEL's repositories a
  sha256 Fedora's metalink states (weaker), and the primary index it names
  the hash it states (:mod:`pinka_lockcheck.rpmindex`); the newest version
  of every package, as rpm orders them, is printed as for apt, the NVIDIA
  driver's at the release of the Ubuntu pins;
* the NVIDIA driver's packages of every Ubuntu release of the lock: the
  newest version in Ubuntu's restricted pocket (``-updates``, ``-security``,
  the release), amd64, through the machine's Ubuntu archive keyring;
* every version the lock pins for one of these releases that its indexes no
  longer list (``NOT IN THE INDEX``; apt cannot install it; a package's one
  version is looked up in the amd64 indexes, a version per architecture in
  its architecture's): the new pin is printed all the same, and the run
  exits 1;
* the DCGM exporter image: the newest release tag on nvcr.io, cross-checked
  with the release's own ``hack/versions.env`` on GitHub, and its index
  digest and platforms;
* the base images of the golden image pipeline: the newest dated build of
  Canonical's cloud image of the pinned release and variant. Its
  ``SHA256SUMS`` must carry a valid signature of the cloud image keyring of
  the machine (``/usr/share/keyrings``) and name the root file system's
  sha256, which is computed from the download too, together with the
  fingerprint (:mod:`pinka_lockcheck.baseimage`);
* GitHub's SSH host keys: from GitHub's meta API, GitHub's documentation and
  the server itself (``ssh-keyscan``); every reachable source must agree, at
  least two must be reachable, and each fingerprint is computed from its key.
* the GPU list of every NVIDIA driver release the lock pins for Ubuntu
  (``nvidia_driver_gpus``): NVIDIA's ``supported-gpus.json`` from Ubuntu's
  ``nvidia-kernel-common-<branch>`` package of that version, read through the
  signed ``-updates`` index (``InRelease`` checked with ``gpgv`` and the Ubuntu
  archive keyring of the machine, ``/usr/share/keyrings``), the index's hash
  (SHA256, else SHA512) and the package's sha256 checked; its open-module
  device IDs must equal NVIDIA's
  open-gpu-kernel-modules README at the release tag and the ``Modaliases`` of
  ``nvidia-driver-<branch>-open``, and its current IDs those of
  ``nvidia-driver-<branch>`` (:mod:`pinka_lockcheck.nvidia_gpus`);
* the oldest kernel of each kernel module package pin built for one kernel
  (``nvidia_driver_kernels``): from the release's signed index, the oldest
  build of the kernel package from which on every build provides every
  kernel symbol the pinned module requires (:func:`pin_kernel_floor`).

Where a release file says ``Acquire-By-Hash`` (Ubuntu's archives do), each
index is fetched by its hash first, as apt does, and by its name when that
copy cannot be fetched (:mod:`pinka_lockcheck.aptindex`).

A section that cannot be pinned prints why and no pins, and the run exits 1;
a release the lock leaves as ``TODO(verify)`` whose repositories, checked,
still have nothing to pin prints ``STILL NOT PINNABLE`` instead, which is not
a failure (:class:`NotBuiltError`).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import functools
import hashlib
import json
import re
import shutil
import subprocess
import sys
import textwrap
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from pinka_lockcheck import aptindex, baseimage, checks, net, nvidia_gpus, openpgp, rpmindex

# The components whose apt releases come from a vendor repository, and the
# repository keys this tool pins (the other vendor keys come from the lock).
COMPONENTS = ("docker", "nvidia_container_toolkit", "incus", "tailscale")
# Every URL of a key must carry the same single key; the first is the one the
# pkg role downloads (Tailscale publishes the same key for every distribution).
KEY_URLS: dict[str, tuple[str, ...]] = {
    "zabbly": ("https://pkgs.zabbly.com/key.asc",),
    "tailscale": (
        "https://pkgs.tailscale.com/stable/ubuntu/noble.asc",
        "https://pkgs.tailscale.com/stable/ubuntu/resolute.asc",
        "https://pkgs.tailscale.com/stable/ubuntu/jammy.asc",
        "https://pkgs.tailscale.com/stable/debian/trixie.asc",
        "https://pkgs.tailscale.com/stable/fedora/repo.gpg",
        "https://pkgs.tailscale.com/stable/rhel/9/repo.gpg",
        "https://pkgs.tailscale.com/stable/rhel/10/repo.gpg",
        "https://pkgs.tailscale.com/stable/opensuse/leap/15.6/repo.gpg",
        "https://pkgs.tailscale.com/stable/opensuse/leap/16.0/repo.gpg",
        "https://pkgs.tailscale.com/stable/opensuse/tumbleweed/repo.gpg",
    ),
    # The distributions' own keys, which sign the repositories lock-pins and
    # lock-check read: openSUSE's and SUSE's, each repomd.xml's key file;
    # Fedora's and EPEL's, from Fedora's package sources and its download
    # server (dnf checks the packages with them; their repositories are read
    # through the metalink, checks.FEDORA_METALINK).
    "opensuse": (
        "https://download.opensuse.org/distribution/leap/16.0/repo/oss/repodata/repomd.xml.key",
        "https://download.opensuse.org/distribution/leap/15.6/repo/oss/repodata/repomd.xml.key",
        "https://download.opensuse.org/update/leap/15.6/oss/repodata/repomd.xml.key",
    ),
    "suse": ("https://download.opensuse.org/update/leap/15.6/sle/repodata/repomd.xml.key",),
    "opensuse-backports": (
        "https://download.opensuse.org/update/leap/15.6/backports/repodata/repomd.xml.key",
    ),
    "fedora-43": (
        "https://src.fedoraproject.org/rpms/fedora-repos/raw/rawhide/f/RPM-GPG-KEY-fedora-43-primary",
        "https://src.fedoraproject.org/rpms/fedora-repos/raw/f43/f/RPM-GPG-KEY-fedora-43-primary",
    ),
    "fedora-44": (
        "https://src.fedoraproject.org/rpms/fedora-repos/raw/rawhide/f/RPM-GPG-KEY-fedora-44-primary",
        "https://src.fedoraproject.org/rpms/fedora-repos/raw/f44/f/RPM-GPG-KEY-fedora-44-primary",
    ),
    "epel-9": (
        "https://dl.fedoraproject.org/pub/epel/RPM-GPG-KEY-EPEL-9",
        "https://src.fedoraproject.org/rpms/epel-release/raw/epel9/f/RPM-GPG-KEY-EPEL-9",
    ),
    "epel-10": (
        "https://dl.fedoraproject.org/pub/epel/RPM-GPG-KEY-EPEL-10",
        "https://src.fedoraproject.org/rpms/epel-release/raw/epel10/f/RPM-GPG-KEY-EPEL-10",
    ),
    # NVIDIA's driver repositories: CUDA's per RHEL major version (one key for
    # x86_64 and sbsa), and the openSUSE one (one key for every release).
    "nvidia-cuda-rhel9": (
        "https://developer.download.nvidia.com/compute/cuda/repos/rhel9/x86_64/D42D0685.pub",
        "https://developer.download.nvidia.com/compute/cuda/repos/rhel9/sbsa/D42D0685.pub",
    ),
    "nvidia-cuda-rhel10": (
        "https://developer.download.nvidia.com/compute/cuda/repos/rhel10/x86_64/CDF6BA43.pub",
        "https://developer.download.nvidia.com/compute/cuda/repos/rhel10/sbsa/CDF6BA43.pub",
    ),
    "nvidia-opensuse": (
        "https://download.nvidia.com/opensuse/leap/16.0/repodata/repomd.xml.key",
        "https://download.nvidia.com/opensuse/leap/15.6/repodata/repomd.xml.key",
        "https://download.nvidia.com/opensuse/tumbleweed/repodata/repomd.xml.key",
    ),
}
# Where a vendor publishes its key's fingerprint apart from the key file.
FINGERPRINT_PAGES: dict[str, tuple[str, ...]] = {
    "zabbly": ("https://raw.githubusercontent.com/zabbly/incus/daily/README.md",),
    "suse": ("https://www.suse.com/support/security/keys/",),
    **dict.fromkeys(
        ("fedora-43", "fedora-44", "epel-9", "epel-10"), ("https://fedoraproject.org/security/",)
    ),
}
KEYSERVER = "https://keyserver.ubuntu.com/pks/lookup?op=get&options=mr&search=0x{fingerprint}"
# The lock's architectures and their apt names.
APT_ARCHES = checks.APT_ARCHES
DCGM_IMAGE = "nvcr.io/nvidia/k8s/dcgm-exporter"
DCGM_VERSIONS = "https://raw.githubusercontent.com/NVIDIA/dcgm-exporter/{tag}/hack/versions.env"
# Release tags of the exporter since 4.8.4 are its own version only.
DCGM_TAG_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)\Z")
# Canonical's dated cloud image builds per variant, and the keyring that signs them.
CLOUD_IMAGES = {
    "minimal": "https://cloud-images.ubuntu.com/minimal/releases/{release}/",
    "server": "https://cloud-images.ubuntu.com/releases/{release}/",
}
CLOUD_KEYRING = "/usr/share/keyrings/ubuntu-cloudimage-keyring.gpg"
CLOUD_BUILD_RE = re.compile(r'href="release-([0-9]{8}(?:\.[0-9]+)?)/"')
GITHUB_META = "https://api.github.com/meta"
GITHUB_DOCS = "https://raw.githubusercontent.com/github/docs/main/data/reusables/ssh/{name}.md"
SSH_KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa")
META_FINGERPRINTS = {
    "ssh-ed25519": "SHA256_ED25519",
    "ecdsa-sha2-nistp256": "SHA256_ECDSA",
    "ssh-rsa": "SHA256_RSA",
}
DOCS_FINGERPRINTS = {"Ed25519": "ssh-ed25519", "ECDSA": "ecdsa-sha2-nistp256", "RSA": "ssh-rsa"}
MIN_SSH_SOURCES = 2
# A fingerprint as vendors print it: 40 hex digits, in groups of four or not.
FINGERPRINT_RE = re.compile(r"\b(?:[0-9A-F]{4} {0,2}){9}[0-9A-F]{4}\b")


class PinError(RuntimeError):
    """A source cannot be pinned; the message says why."""


class NotBuiltError(PinError):
    """The repositories, all checked out, have no build to pin.

    No such package, or no build of the driver's release. A release the lock
    leaves as ``TODO(verify)`` may still be in this state; any other failure
    is one.
    """


def _keyscan(host: str) -> str | None:
    command = shutil.which("ssh-keyscan")
    if command is None:
        return None
    done = subprocess.run(  # noqa: S603 - fixed arguments
        [command, "-T", "15", "-t", "ed25519,ecdsa,rsa", host],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout if done.returncode == 0 and done.stdout.strip() else None


def _gpgv(keyring: bytes, signed: bytes) -> str:
    try:
        return aptindex.verify_signature(keyring, signed)
    except aptindex.AptIndexError as exc:
        raise PinError(str(exc)) from exc


def _read_file(path: str) -> bytes:
    return Path(path).read_bytes()


@dataclass
class Network:
    """Everything the tool reads from outside; the tests replace it.

    Attributes:
        download: ``url -> content`` (small files).
        stream: Streams a URL into a file-like object and returns its sha256
            (large files).
        registry_json: ``(image, path) -> (headers, JSON)`` from a registry's v2 API
            (header names in lower case).
        keyscan: ``host -> ssh-keyscan output``, or None when it cannot run.
        gpgv: ``(keyring, signed) -> signed text``, the text gpgv verified (its
            output); raises :class:`PinError` on a bad signature.
        read_file: ``path -> content`` of a local file (the keyrings of the
            Ubuntu archive and of its cloud images).
        extract: ``(deb, path) -> content`` of a file inside a Debian package.
        now: The current time (aware), for the release files' ``Valid-Until``.
        verify_detached: ``(keyring, signature, data)``; raises
            :class:`rpmindex.RpmIndexError` on a bad signature (``repomd.xml``,
            the cloud images' ``SHA256SUMS``).
        zstd: Decompresses zstd data (an rpm primary index).
    """

    download: Callable[[str], bytes] = net.download
    stream: baseimage.Stream = net.sha256_of_url
    registry_json: Callable[[str, str], tuple[Mapping[str, str], Any]] = net.registry_json
    keyscan: Callable[[str], str | None] = _keyscan
    gpgv: Callable[[bytes, bytes], str] = _gpgv
    read_file: Callable[[str], bytes] = _read_file
    extract: Callable[[bytes, str], bytes] = nvidia_gpus.extract_member
    now: Callable[[], dt.datetime] = aptindex.utc_now
    verify_detached: Callable[[bytes, bytes, bytes], None] = rpmindex.verify_detached
    zstd: Callable[[bytes], bytes] = rpmindex.unzstd


# --- Debian versions ----------------------------------------------------------------------------


def _order(char: str) -> int:
    if char == "~":
        return -1
    if char.isalpha():
        return ord(char)
    return ord(char) + 256


def _compare_part(left: str, right: str) -> int:
    """Compare an upstream version or a revision as dpkg does."""
    while left or right:
        lead_l = re.match(r"^\D*", left).group(0)  # type: ignore[union-attr]
        lead_r = re.match(r"^\D*", right).group(0)  # type: ignore[union-attr]
        for index in range(max(len(lead_l), len(lead_r))):
            a = _order(lead_l[index]) if index < len(lead_l) else 0
            b = _order(lead_r[index]) if index < len(lead_r) else 0
            if a != b:
                return -1 if a < b else 1
        left, right = left[len(lead_l) :], right[len(lead_r) :]
        num_l = re.match(r"^\d*", left).group(0)  # type: ignore[union-attr]
        num_r = re.match(r"^\d*", right).group(0)  # type: ignore[union-attr]
        a, b = int(num_l or 0), int(num_r or 0)
        if a != b:
            return -1 if a < b else 1
        left, right = left[len(num_l) :], right[len(num_r) :]
    return 0


def compare_versions(left: str, right: str) -> int:
    """Compare two Debian package versions as dpkg does (-1, 0 or 1)."""

    def split(version: str) -> tuple[int, str, str]:
        epoch, _, rest = version.rpartition(":") if ":" in version else ("0", "", version)
        upstream, _, revision = rest.rpartition("-") if "-" in rest else (rest, "", "")
        return int(epoch or 0), upstream, revision

    e_l, u_l, r_l = split(left)
    e_r, u_r, r_r = split(right)
    if e_l != e_r:
        return -1 if e_l < e_r else 1
    return _compare_part(u_l, u_r) or _compare_part(r_l, r_r)


def newest(versions: Iterable[str]) -> str:
    """The newest of some Debian versions."""
    best = ""
    for version in versions:
        if not best or compare_versions(version, best) > 0:
            best = version
    if not best:
        raise PinError("no version")
    return best


# --- repository keys ----------------------------------------------------------------------------


@dataclass
class KeyPin:
    """One repository key.

    Attributes:
        name: The key's name under ``repository_keys.keys``.
        urls: Where it is downloaded from (the first is the one the pkg role uses).
        fingerprint: Its primary key fingerprint.
        keyring: Its primary key packets, binary (for gpgv).
        sources: One line per source the fingerprint was taken from or checked against.
    """

    name: str
    urls: tuple[str, ...]
    fingerprint: str
    keyring: bytes
    sources: list[str] = field(default_factory=list)


def _single_fingerprint(data: bytes, url: str) -> str:
    try:
        found = openpgp.primary_fingerprints(data)
    except openpgp.OpenPGPError as exc:
        raise PinError(f"{url}: {exc}") from exc
    if len(found) != 1:
        raise PinError(f"{url} holds {len(found)} primary keys, expected one")
    return found[0]


def pin_key(network: Network, name: str) -> KeyPin:
    """Download a repository key from every URL and cross-check its fingerprint.

    Raises:
        PinError: If the URLs disagree or a published fingerprint differs.
    """
    urls = KEY_URLS[name]
    fingerprints = {}
    first = b""
    for url in urls:
        data = network.download(url)
        fingerprints[url] = _single_fingerprint(data, url)
        first = first or data
    if len(set(fingerprints.values())) != 1:
        found = ", ".join(f"{u}: {f}" for u, f in fingerprints.items())
        raise PinError(f"{name}: the key files differ ({found})")
    fingerprint = fingerprints[urls[0]]
    sources = [f"taken from {url}, primary key computed" for url in urls]
    for page in FINGERPRINT_PAGES.get(name, ()):
        text = network.download(page).decode("utf-8", errors="replace")
        published = {m.replace(" ", "") for m in FINGERPRINT_RE.findall(text)}
        if fingerprint not in published:
            raise PinError(f"{name}: {page} publishes {sorted(published) or 'no fingerprint'}")
        sources.append(f"cross-checked: {page} publishes the same fingerprint")
    lookup = KEYSERVER.format(fingerprint=fingerprint)
    try:
        held = _single_fingerprint(network.download(lookup), lookup)
    except (net.FetchError, PinError) as exc:
        sources.append(f"not cross-checked with keyserver.ubuntu.com: {exc}")
    else:
        if held != fingerprint:
            raise PinError(f"{name}: keyserver.ubuntu.com returns {held} for {fingerprint}")
        sources.append(
            "cross-checked: keyserver.ubuntu.com holds a key with this fingerprint "
            "(the keyserver confirms the key exists, not who owns it)"
        )
    if not FINGERPRINT_PAGES.get(name):
        sources.append("no publication of the fingerprint apart from the key files is known")
    keyring = (
        openpgp.dearmor(first.decode("ascii")) if first.lstrip().startswith(b"-----") else first
    )
    return KeyPin(name, urls, fingerprint, keyring, sources)


# --- packages -----------------------------------------------------------------------------------


@dataclass
class PackagePin:
    """The package versions of one component on one release.

    Attributes:
        component: The component (``incus``).
        release: The release key (``ubuntu-24.04``).
        versions: ``{arch: {package: version}}`` for x86_64 and aarch64.
        repository: The ``component-sources.yml`` repository read.
        index: Each package index read (URL), with the hash its signed release
            file states.
        available: ``{arch: {package: {version, ...}}}``, every version the
            indexes list, to tell whether the lock's pins are still there.
    """

    component: str
    release: str
    versions: dict[str, dict[str, str]]
    repository: str
    index: list[str]
    available: dict[str, dict[str, set[str]]] = field(default_factory=dict)


def _codenames(platform_facts_vars: Mapping[str, Any]) -> dict[str, str]:
    table = platform_facts_vars["platform_facts_family"]["codenames"]
    return {f"{v['distro']}-{v['version']}": name for name, v in table.items()}


_paragraphs = aptindex.paragraphs


@dataclass(frozen=True)
class AptSource:
    """One apt release of a component that comes from a vendor repository.

    Attributes:
        component: The component (``incus``).
        release: The release key (``ubuntu-24.04``).
        repo_name: The repository's name in ``component-sources.yml``.
        repo: The repository (``uri``, ``suite``, ``components``, ``key``).
        packages: The packages the component installs.
    """

    component: str
    release: str
    repo_name: str
    repo: Mapping[str, Any]
    packages: tuple[str, ...]


def _release(network: Network, keyring: bytes, base: str) -> str:
    """A release file's text as gpgv verified it with the keyring, refused when out of date."""
    signed = network.download(f"{base}/InRelease")
    try:
        text = network.gpgv(keyring, signed)
    except PinError as exc:
        raise PinError(f"{base}/InRelease: {exc}") from exc
    problem = aptindex.valid_until_problem(text, network.now())
    if problem:
        raise PinError(f"{base}/InRelease: {problem}")
    return text


def _index(network: Network, release: str, repository: aptindex.Repository) -> aptindex.IndexFile:
    try:
        return aptindex.read_packages(network.download, release, repository)
    except aptindex.AptIndexError as exc:
        raise PinError(str(exc)) from exc


def pin_packages(network: Network, source: AptSource, codename: str, key: KeyPin) -> PackagePin:
    """Read the newest versions of a component's packages from a signed apt repository.

    Every component the repository names is read, for x86_64 and aarch64; a
    flat repository (suite ``/``) has its architecture in its URI
    (``{deb_arch}``) or lists every architecture in one index, of which only
    the packages of the architecture read count. Only the text gpgv verified
    is read from a release file, and one whose ``Valid-Until`` has passed is
    refused.

    Raises:
        PinError: If the signature, the layout or an index does not check out.
    """
    component, release, repo_name, repo = (
        source.component,
        source.release,
        source.repo_name,
        source.repo,
    )
    packages = source.packages
    distro, _, version = release.partition("-")
    releases: dict[str, str] = {}
    versions: dict[str, dict[str, str]] = {}
    available: dict[str, dict[str, set[str]]] = {}
    index = []
    for arch, apt_arch in APT_ARCHES.items():
        values = {
            "distro": distro,
            "codename": codename,
            "major": version.split(".")[0],
            "deb_arch": apt_arch,
        }
        uri = str(repo["uri"]).format(**values).rstrip("/")
        suite = str(repo["suite"]).format(**values)
        found: dict[str, list[str]] = {}
        for part in repo.get("components") or [""]:
            repository = aptindex.Repository.of(uri, suite, str(part), apt_arch)
            if repository.base not in releases:
                releases[repository.base] = _release(network, key.keyring, repository.base)
            head = next(iter(_paragraphs(releases[repository.base])), {})
            if repository.component and apt_arch not in head.get("Architectures", "").split():
                raise PinError(f"{repository.base}/InRelease has no architecture {apt_arch}")
            read = _index(network, releases[repository.base], repository)
            note = f"{read.url} {read.field.lower()} {read.digest}"
            if note not in index:  # a flat repository's one index serves both architectures
                index.append(note)
            # A flat repository's one index lists every architecture.
            for paragraph in aptindex.of_arch(read.packages, apt_arch):
                found.setdefault(paragraph.get("Package", ""), []).append(
                    paragraph.get("Version", "")
                )
        missing = [p for p in packages if p not in found]
        if missing:
            raise PinError(f"{uri} ({apt_arch}) has no package {', '.join(missing)}")
        versions[arch] = {p: newest(found[p]) for p in packages}
        available[arch] = {p: set(v) for p, v in found.items()}
    return PackagePin(component, release, versions, repo_name, index, available)


# The components whose rpm releases this tool pins: from a vendor repository,
# the distribution's own (openSUSE's signed ones, Fedora's through its
# metalink) or both (checks.rpm_repositories); the NVIDIA driver too, at the
# upstream release of its Ubuntu pins.
RPM_COMPONENTS = (*COMPONENTS, "nvidia_driver")


@dataclass(frozen=True)
class RpmSource:
    """One rpm release of a component and where it comes from.

    Attributes:
        component: The component (``tailscale``).
        release: The release key (``el-9``).
        repo_name: What the output calls its source (the entry's repositories,
            or the distribution's).
        sources: ``ansible/component-sources.yml``, from which
            :func:`pinka_lockcheck.checks.rpm_repositories` names the
            repositories per architecture.
        packages: The packages the component installs.
        distro_packages: Those the distribution's repositories provide beside a
            vendor's (``distro_packages``); every package of a ``distro``
            source comes from them.
        marked: The lock leaves the release as ``TODO(verify)``: a release that
            still cannot be pinned is noted, not a failure.
    """

    component: str
    release: str
    repo_name: str
    sources: Mapping[str, Any]
    packages: tuple[str, ...]
    distro_packages: tuple[str, ...] = ()
    marked: bool = False


# (repository base or metalink, keyring) -> the primary index read, or why it
# could not be: openSUSE's repositories serve both architectures and several
# components, and one that failed is not downloaded again.
PrimaryCache = dict[tuple[str, bytes], "tuple[str, rpmindex.PrimaryFile] | PinError"]


def _rpm_primary(
    network: Network,
    repo: checks.RpmRepository,
    key_of: Callable[[str], KeyPin],
    cache: PrimaryCache,
    symbols: rpmindex.SymbolQuery | None = None,
) -> tuple[str, rpmindex.PrimaryFile]:
    """Read one repository's primary index, checked, with the line that says how.

    ``symbols`` are the kernel symbols read with it; one run passes the same
    query to every read, as the cache keeps the first.
    """
    if repo.metalink:
        slot: tuple[str, bytes] = (repo.metalink, b"")
    else:
        slot = (repo.base, key_of(repo.key).keyring)
    if slot not in cache:
        try:
            if repo.metalink:
                repomd, base = rpmindex.read_metalink_repomd(network.download, repo.metalink)
                how = (
                    f"repomd.xml of {repo.name} from {base}, its sha256 stated by"
                    f" {repo.metalink} over HTTPS (no signature)"
                )
            else:
                base = repo.base
                repomd = rpmindex.read_repomd(
                    network.download, network.verify_detached, slot[1], base
                )
                how = f"repomd.xml of {repo.name} signed by {key_of(repo.key).fingerprint}"
            primary = rpmindex.read_primary(network.download, repomd, base, network.zstd, symbols)
        except (rpmindex.RpmIndexError, net.FetchError) as exc:
            cache[slot] = PinError(str(exc))
        else:
            cache[slot] = (f"{how}; {primary.url} {primary.field} {primary.digest}", primary)
    read = cache[slot]
    if isinstance(read, PinError):
        raise read
    return read


def _driver_build(versions: Iterable[str], upstream: str) -> str | None:
    """The newest build of an NVIDIA driver release among a package's versions.

    A build of ``580.196.07`` has that rpm version, or it followed by ``_``
    (openSUSE's kmp: ``580.196.07_k6.12.0_160000.41``).

    Returns:
        None when none is that release.
    """
    builds = [
        v
        for v in versions
        if rpmindex.split_evr(v)[1] == upstream
        or rpmindex.split_evr(v)[1].startswith(f"{upstream}_")
    ]
    return rpmindex.newest(builds) if builds else None


def _pick(package: str, builds: set[str], driver: str, where: str) -> str:
    """The version to pin of a package: its newest, or for the driver its release's newest build.

    With ``driver``, every package but those not built per driver release
    (:data:`pinka_lockcheck.nvidia_gpus.DRIVER_INDEPENDENT_PACKAGES`, which
    take their newest) takes the newest build of that release, never another
    release's.

    Raises:
        NotBuiltError: If a driver package has no build of the driver's release.
    """
    if not driver or package in nvidia_gpus.DRIVER_INDEPENDENT_PACKAGES:
        return rpmindex.newest(builds)
    build = _driver_build(builds, driver)
    if build is None:
        raise NotBuiltError(
            f"{package} has no build of the driver {driver} (the Ubuntu pins' release) in {where}"
        )
    return build


def pin_rpm_packages(
    network: Network,
    source: RpmSource,
    key_of: Callable[[str], KeyPin],
    *,
    driver: str = "",
    cache: PrimaryCache | None = None,
    symbols: rpmindex.SymbolQuery | None = None,
) -> PackagePin:
    """Read the newest versions of a component's packages from its rpm repositories.

    For x86_64 and aarch64 (``$basearch``), each repository's ``repomd.xml``
    must verify with its pinned key (a signed repository) or have a sha256
    Fedora's metalink states over HTTPS (Fedora's and EPEL's, weaker), and its
    primary index the hash ``repomd.xml`` states; only packages of the
    architecture and ``noarch`` count. A package of ``distro_packages`` is
    taken from the distribution's repositories, every other from the vendor's.

    Args:
        network: The network.
        source: The release.
        key_of: A ``repository_keys.keys`` name -> the key (raises :class:`PinError`).
        driver: For the NVIDIA driver, its upstream release (``580.196.07``):
            every package is pinned to the newest build of the release, except
            those not built per release (dkms), pinned to their newest.
        cache: Primary indexes already read in this run.
        symbols: The kernel symbols to read with each index (:func:`pin_kernel_floor`).

    Raises:
        NotBuiltError: If the repositories, which checked out, have no
            package or no build of the driver's release to pin.
        PinError: If a repository, an index or a key does not check out.
    """
    if checks.rpm_release(source.release) is None:
        raise PinError(f"{source.release} is not an rpm release key")
    cache = {} if cache is None else cache
    versions: dict[str, dict[str, str]] = {}
    available: dict[str, dict[str, set[str]]] = {}
    index: list[str] = []
    for arch in APT_ARCHES:
        try:
            repositories = checks.rpm_repositories(
                source.sources, source.component, source.release, arch
            )
        except KeyError as exc:
            raise PinError(f"{source.repo_name}: no value for placeholder {exc}") from exc
        except (rpmindex.RpmIndexError, ValueError) as exc:
            raise PinError(str(exc)) from exc
        own = set(checks.distro_rpm_repositories(source.release, arch))
        found: dict[str, set[str]] = {}
        found_in: dict[bool, dict[str, set[str]]] = {True: {}, False: {}}
        for repo in repositories:
            line, primary = _rpm_primary(network, repo, key_of, cache, symbols)
            if line not in index:
                index.append(line)
            for name, listed in repo.packages_of(rpmindex.of_arch(primary.packages, arch)).items():
                found.setdefault(name, set()).update(listed)
                found_in[repo in own].setdefault(name, set()).update(listed)
        names = ", ".join(r.name for r in repositories)
        missing = [p for p in source.packages if p not in found]
        if missing:
            raise NotBuiltError(f"{names} ({arch}) have no package {', '.join(missing)}")
        picked: dict[str, str] = {}
        for package in source.packages:
            from_own = package in source.distro_packages or all(r in own for r in repositories)
            builds = found_in[from_own].get(package)
            if not builds:
                where = "the distribution's" if from_own else "the vendor's"
                raise NotBuiltError(
                    f"{package} ({arch}) is in none of {where} repositories ({names})"
                )
            picked[package] = _pick(package, builds, driver, f"{names} ({arch})")
        versions[arch] = picked
        available[arch] = found
    return PackagePin(
        source.component, source.release, versions, source.repo_name, index, available
    )


def pin_kernel_floor(
    network: Network,
    pin: PackagePin,
    *,
    sources: Mapping[str, Any],
    key_of: Callable[[str], KeyPin],
    cache: PrimaryCache,
    symbols: rpmindex.SymbolQuery,
) -> tuple[str, dict[str, str]]:
    """The oldest kernel build from which on a release's pinned kernel module package loads.

    For a driver source with ``kernel_symbols`` (openSUSE's kmp, built for
    one kernel): per architecture, the oldest build of the kernel package in
    the release's own repositories (signed, as :func:`pin_rpm_packages` reads
    them) from which on every build provides every kernel symbol the pinned
    module build requires, at its value (:func:`rpmindex.kernel_floor`).

    Returns:
        The kernel package's name and its oldest build per architecture.

    Raises:
        PinError: If the source names no ``kernel_symbols``, an index cannot
            be read, or the newest kernel build does not provide the symbols.
    """
    pair = checks.kernel_symbols_of(sources, pin.release)
    if not pair:
        raise PinError(f"nvidia_driver of {pin.release} names no kernel_symbols")
    module, kernel = str(pair["module"]), str(pair["kernel"])
    floors: dict[str, str] = {}
    for arch in APT_ARCHES:
        found: dict[rpmindex.PackageKey, dict[str, str]] = {}
        for repo in checks.distro_rpm_repositories(pin.release, arch):
            primary = _rpm_primary(network, repo, key_of, cache, symbols)[1]
            try:
                rpmindex.merge_symbols(found, primary.symbols, primary.url)
            except rpmindex.RpmIndexError as exc:
                raise PinError(str(exc)) from exc
        build = (module, arch, pin.versions[arch][module])
        try:
            floor = rpmindex.kernel_floor(found, build, kernel)
        except rpmindex.RpmIndexError as exc:
            raise PinError(str(exc)) from exc
        if floor is None:
            raise PinError(
                f"the newest {kernel} build ({arch}) of {pin.release} does not provide every"
                f" kernel symbol {module} {build[2]} requires"
            )
        floors[arch] = floor
    return kernel, floors


def rpm_sources(lock: Mapping[str, Any], sources: Mapping[str, Any]) -> list[RpmSource]:
    """The rpm releases of the lock whose component's entry is verified.

    A component's source group falls back to its ``default`` entry, as the
    play's; an entry with ``verify`` (no verified source) and an entry
    without packages (a manual install) are not read.
    """
    found = []
    for component in RPM_COMPONENTS:
        for release, pinned in lock["packages"][component].items():
            rpm = checks.rpm_release(str(release))
            if rpm is None:
                continue
            entries = sources["components"][component]
            entry = entries.get(rpm[0]) or entries.get("default") or {}
            if entry.get("verify") or not entry.get("packages"):
                continue
            if entry.get("source") == "vendor_repo":
                repos = [str(entry["repo"]), *(str(r) for r in entry.get("extra_repos") or [])]
                name = ", ".join(repos)
                if entry.get("distro_packages"):
                    name += " and the distribution's repositories"
            else:
                name = "the distribution's repositories"
            packages = tuple(str(p) for p in entry["packages"])
            own = packages if entry.get("source") == "distro" else ()
            found.append(
                RpmSource(
                    component,
                    str(release),
                    name,
                    sources,
                    packages,
                    tuple(str(p) for p in entry.get("distro_packages") or ()) or own,
                    marked=not isinstance(pinned, Mapping),
                )
            )
    return found


def lock_key(network: Network, lock: Mapping[str, Any], name: str) -> KeyPin:
    """A vendor key this tool does not pin, as the lock pins it (its fingerprint checked).

    Raises:
        PinError: If the key file holds another key.
    """
    try:
        entry = lock["repository_keys"]["keys"][name]
        url = str(entry["urls"][0])
    except (KeyError, IndexError, TypeError) as exc:
        raise PinError(f"the lock pins no key {name} with a URL") from exc
    data = network.download(url)
    fingerprint = _single_fingerprint(data, url)
    if fingerprint != entry["fingerprint"]:
        raise PinError(f"{url} holds {fingerprint}, the lock pins {entry['fingerprint']}")
    sources = [f"the lock's key, taken from {url}, its fingerprint checked"]
    return KeyPin(name, tuple(entry["urls"]), fingerprint, openpgp.key_bytes(data), sources)


def _key_of(
    network: Network, lock: Mapping[str, Any], keys: dict[str, KeyPin], name: str
) -> KeyPin:
    """A repository key: one this tool pinned in this run, or the lock's (:func:`lock_key`).

    Raises:
        PinError: If it is one of this tool's keys that could not be pinned, or
            the lock's does not check out.
    """
    if name not in keys:
        if name in KEY_URLS:
            raise PinError(f"the key {name} is not pinned")
        keys[name] = lock_key(network, lock, name)
    return keys[name]


def apt_sources(lock: Mapping[str, Any], sources: Mapping[str, Any]) -> list[AptSource]:
    """The apt releases of the lock whose component comes from a vendor repository."""
    found = []
    for component in COMPONENTS:
        for release in lock["packages"][component]:
            if release in ("verified_on", "source"):
                continue
            group = release.split("-", 1)[0]
            entry = sources["components"][component].get(group)
            if not entry or entry.get("source") != "vendor_repo":
                continue
            repo = sources["repositories"][entry["repo"]]
            if repo.get("type") != "apt":
                continue
            found.append(
                AptSource(component, release, str(entry["repo"]), repo, tuple(entry["packages"]))
            )
    return found


# --- the DCGM exporter --------------------------------------------------------------------------


@dataclass
class ImagePin:
    """A container image.

    Attributes:
        image: The image name.
        tag: Its tag.
        digest: The digest of the tag's index or manifest.
        platforms: Its platforms the lock knows.
        notes: Lines for the review.
    """

    image: str
    tag: str
    digest: str
    platforms: list[str]
    notes: list[str]


def _release_key(tag: str) -> tuple[int, ...]:
    return tuple(int(x) for x in tag.split("."))


def pin_dcgm(network: Network) -> ImagePin:
    """The newest DCGM exporter release on nvcr.io, cross-checked with its source.

    Raises:
        PinError: If no release tag exists or the source does not match it.
    """
    _, tags = network.registry_json(DCGM_IMAGE, "tags/list")
    releases = [t for t in tags.get("tags") or [] if DCGM_TAG_RE.match(t)]
    if not releases:
        raise PinError(f"{DCGM_IMAGE} has no release tag X.Y.Z")
    tag = max(releases, key=_release_key)
    versions_url = DCGM_VERSIONS.format(tag=tag)
    env = dict(
        line.split("=", 1)
        for line in network.download(versions_url).decode().splitlines()
        if "=" in line and not line.startswith("#")
    )
    if env.get("EXPORTER_VERSION") != tag:
        raise PinError(f"{versions_url} names EXPORTER_VERSION {env.get('EXPORTER_VERSION')}")
    headers, manifest = network.registry_json(DCGM_IMAGE, f"manifests/{tag}")
    digest = str(headers.get("docker-content-digest") or "")
    if not re.match(r"^sha256:[0-9a-f]{64}\Z", digest):
        raise PinError(f"{DCGM_IMAGE}:{tag}: no digest in the registry's answer")
    platforms = sorted(
        {
            f"{(m.get('platform') or {}).get('os')}/{(m.get('platform') or {}).get('architecture')}"
            for m in manifest.get("manifests") or []
        }
        & {"linux/amd64", "linux/arm64"}
    )
    if "linux/amd64" not in platforms:
        raise PinError(f"{DCGM_IMAGE}:{tag} has no linux/amd64 image")
    notes = [
        f"newest release tag of {len(releases)} on nvcr.io; {versions_url}: "
        f"EXPORTER_VERSION={tag}, DCGM_VERSION={env.get('DCGM_VERSION', 'not named')}",
    ]
    return ImagePin(DCGM_IMAGE, tag, digest, platforms, notes)


# --- the Incus base images ----------------------------------------------------------------------


@dataclass
class BaseImagePin:
    """The newest build of one pinned base image.

    Attributes:
        name: The key under ``incus_base_images.images``.
        build: The build's date.
        rootfs: ``{arch: {url, sha256, size}}``.
        fingerprints: ``{arch: fingerprint}``.
        notes: Lines for the review.
    """

    name: str
    build: str
    rootfs: dict[str, dict[str, Any]]
    fingerprints: dict[str, str]
    notes: list[str]


def pin_base_image(network: Network, name: str, entry: Mapping[str, Any]) -> BaseImagePin:
    """The newest build of a base image, checked against Canonical's signed sums.

    Raises:
        PinError: If the builds, the signature or a root file system are
            missing or do not check out.
    """
    server = CLOUD_IMAGES[str(entry["variant"])].format(release=entry["release"])
    listing = network.download(server).decode(errors="replace")
    builds = sorted(
        set(CLOUD_BUILD_RE.findall(listing)), key=lambda b: [int(part) for part in b.split(".")]
    )
    if not builds:
        raise PinError(f"{name}: no dated build on {server}")
    build = builds[-1]
    base = f"{server}release-{build}/"
    sums = network.download(base + "SHA256SUMS")
    try:
        keyring = network.read_file(CLOUD_KEYRING)
    except OSError as exc:
        raise PinError(
            f"the cloud image keyring {CLOUD_KEYRING} cannot be read ({exc}); install it"
            " (Ubuntu's package ubuntu-keyring)"
        ) from exc
    try:
        network.verify_detached(keyring, network.download(base + "SHA256SUMS.gpg"), sums)
    except rpmindex.RpmIndexError as exc:
        raise PinError(f"{base}SHA256SUMS: {exc}") from exc
    listed = {
        file.lstrip("*"): sha256
        for sha256, _, file in (line.partition(" ") for line in sums.decode().splitlines())
    }
    newest = {**entry, "build": build, "rootfs": {}}
    pin = BaseImagePin(name, build, {}, {}, [])
    for arch in entry["fingerprints"]:
        suffix = f"-{entry['variant']}-cloudimg-{APT_ARCHES[arch]}.squashfs"
        files = [file for file in listed if file.endswith(suffix)]
        if len(files) != 1:
            raise PinError(f"{name}: {len(files)} files *{suffix} in {base}SHA256SUMS")
        url = base + files[0]
        found = baseimage.measure(url, baseimage.describe(name, newest, arch), network.stream)
        if found.sha256 != listed[files[0]]:
            raise PinError(
                f"{url}: its sha256 is {found.sha256}, SHA256SUMS says {listed[files[0]]}"
            )
        pin.rootfs[arch] = {"url": url, "sha256": found.sha256, "size": found.size}
        pin.fingerprints[arch] = found.fingerprint
    pin.notes.append(
        f"build {build}, the newest of {len(builds)} on {server} (the oldest: {builds[0]}); "
        "SHA256SUMS signed by the cloud image keyring, each sha256 computed from the download"
    )
    return pin


# --- GitHub's SSH host keys ---------------------------------------------------------------------


def ssh_fingerprint(public_key: str) -> str:
    """OpenSSH's SHA256 fingerprint of a base64 public key blob."""
    blob = base64.b64decode(public_key, validate=True)
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def _key_lines(text: str) -> dict[str, str]:
    keys = {}
    for line in text.splitlines():
        parts = line.split()
        for index, part in enumerate(parts[:-1]):
            if part in SSH_KEY_TYPES and parts[index + 1].startswith("AAAA"):
                keys[part] = parts[index + 1]
    return keys


def _source_meta(network: Network) -> dict[str, str]:
    meta = json.loads(network.download(GITHUB_META))
    keys = _key_lines("\n".join(str(k) for k in meta.get("ssh_keys") or []))
    published = meta.get("ssh_key_fingerprints") or {}
    for kind, key in keys.items():
        if published.get(META_FINGERPRINTS[kind]) != ssh_fingerprint(key):
            raise PinError(
                f"{GITHUB_META}: the published fingerprint of {kind} does not match its key"
            )
    return keys


def _source_docs(network: Network) -> dict[str, str]:
    keys = _key_lines(network.download(GITHUB_DOCS.format(name="known_hosts")).decode())
    listed = network.download(GITHUB_DOCS.format(name="fingerprints")).decode()
    published = {
        DOCS_FINGERPRINTS[m.group(2)]: m.group(1)
        for m in re.finditer(r"`(SHA256:[0-9A-Za-z+/]{43})` \((Ed25519|ECDSA|RSA)\)", listed)
    }
    for kind, key in keys.items():
        if published.get(kind) != ssh_fingerprint(key):
            raise PinError(
                f"GitHub's documentation: the fingerprint of {kind} does not match its key"
            )
    return keys


def pin_github_keys(network: Network) -> tuple[dict[str, str], list[str]]:
    """GitHub's SSH host keys, agreed by at least two sources.

    Returns:
        ``{type: public key}`` and one line per source.

    Raises:
        PinError: If sources disagree, fewer than two are reachable, or a type is missing.
    """
    sources: dict[str, dict[str, str]] = {}
    lines = []
    readers: list[tuple[str, Callable[[], dict[str, str]]]] = [
        ("GitHub's meta API (api.github.com/meta)", lambda: _source_meta(network)),
        ("GitHub's documentation (github/docs, data/reusables/ssh)", lambda: _source_docs(network)),
        (
            "the server (ssh-keyscan github.com)",
            lambda: _key_lines(network.keyscan("github.com") or ""),
        ),
    ]
    for label, read in readers:
        try:
            keys = read()
        except (net.FetchError, ValueError) as exc:
            lines.append(f"not reachable: {label}: {exc}")
            continue
        if not keys:
            lines.append(f"not reachable: {label}: no keys")
            continue
        sources[label] = keys
        lines.append(f"read: {label}")
    if len(sources) < MIN_SSH_SOURCES:
        raise PinError(
            f"GitHub's SSH host keys need at least {MIN_SSH_SOURCES} agreeing sources, "
            f"{len(sources)} reachable ({'; '.join(lines)})"
        )
    agreed = next(iter(sources.values()))
    for label, keys in sources.items():
        for kind in SSH_KEY_TYPES:
            if keys.get(kind) != agreed.get(kind):
                raise PinError(f"{kind}: {label} differs from {next(iter(sources))}")
    missing = [k for k in SSH_KEY_TYPES if k not in agreed]
    if missing:
        raise PinError(f"no source has a key of type {', '.join(missing)}")
    return {k: agreed[k] for k in SSH_KEY_TYPES}, lines


# --- the run ------------------------------------------------------------------------------------


# --- NVIDIA driver GPU lists -----------------------------------------------------------------

UBUNTU_ARCHIVE = "https://archive.ubuntu.com/ubuntu"
# Ubuntu's archives per apt architecture, both signed with the archive key
# (checks.DISTRO_ARCHIVES, which lock-check reads too).
UBUNTU_ARCHIVES = checks.DISTRO_ARCHIVES["ubuntu"].uris
UBUNTU_KEYRING = "/usr/share/keyrings/ubuntu-archive-keyring.gpg"


@dataclass
class GpuPin:
    """The pinned GPU list of one driver release.

    Attributes:
        version: The driver release (``580.178.04``).
        source: The package the list was read from.
        package_sha256: Its sha256.
        path: The list's path inside the package.
        sha256: The list's sha256.
        gpus: The device IDs.
        notes: Where everything came from and what it was checked against.
    """

    version: str
    source: str
    package_sha256: str
    path: str
    sha256: str
    gpus: nvidia_gpus.GpuList
    notes: list[str] = field(default_factory=list)


def _ubuntu_keyring(network: Network) -> bytes:
    try:
        return network.read_file(UBUNTU_KEYRING)
    except OSError as exc:
        raise PinError(
            f"the Ubuntu archive keyring {UBUNTU_KEYRING} cannot be read ({exc}); install it"
            " (Ubuntu's package ubuntu-keyring)"
        ) from exc


def _ubuntu_restricted(
    network: Network, suite: str, keyring: bytes | None = None, apt_arch: str = "amd64"
) -> tuple[str, list[dict[str, str]]]:
    """One architecture's restricted index of a suite of Ubuntu's archive.

    amd64 from Ubuntu's archive, arm64 from its ports archive; the release
    file's signature and date and the index's hash checked.
    """
    ring = keyring if keyring is not None else _ubuntu_keyring(network)
    uri = UBUNTU_ARCHIVES[apt_arch]
    base = f"{uri}/dists/{suite}"
    repository = aptindex.Repository.of(uri, suite, "restricted", apt_arch)
    read = _index(network, _release(network, ring, base), repository)
    name = read.url.rsplit("/", 1)[1]
    where = "" if apt_arch == "amd64" else f" ({apt_arch}, {uri})"
    note = (
        f"{suite} restricted{where}: InRelease signed by the Ubuntu archive keyring; "
        f"{name} {read.field.lower()} {read.digest}"
    )
    return note, aptindex.of_arch(read.packages, apt_arch)


# Where the NVIDIA driver's pins are looked for in Ubuntu's archive, newest first.
DRIVER_SUITES = ("{codename}-updates", "{codename}-security", "{codename}")


def pin_driver(
    network: Network, release: str, codename: str, packages: Sequence[str]
) -> PackagePin:
    """The newest versions of the NVIDIA driver's packages in Ubuntu's restricted pocket.

    The suites of :data:`DRIVER_SUITES` are read for amd64 (Ubuntu's archive)
    and arm64 (its ports archive), through the machine's Ubuntu archive
    keyring. The lock pins one driver version for every architecture, so each
    package's pin is the newest version both list.

    Raises:
        PinError: If a suite does not check out, or a package is in none of
            an architecture's suites or has no version both list.
    """
    keyring = _ubuntu_keyring(network)
    index = []
    found: dict[str, dict[str, list[str]]] = {}
    for arch, apt_arch in APT_ARCHES.items():
        listed = found.setdefault(arch, {})
        for template in DRIVER_SUITES:
            suite = template.format(codename=codename)
            note, paragraphs = _ubuntu_restricted(network, suite, keyring, apt_arch)
            index.append(note)
            for paragraph in paragraphs:
                listed.setdefault(paragraph.get("Package", ""), []).append(
                    paragraph.get("Version", "")
                )
        missing = [p for p in packages if p not in listed]
        if missing:
            raise PinError(
                f"Ubuntu's restricted pocket for {codename} ({apt_arch}) has no package"
                f" {', '.join(missing)}"
            )
    versions: dict[str, str] = {}
    for package in packages:
        both = set(found["x86_64"][package]) & set(found["aarch64"][package])
        if not both:
            raise PinError(
                f"{package} has no version Ubuntu lists for both amd64 and arm64 in {codename};"
                " the lock pins one driver version for every architecture"
            )
        versions[package] = newest(list(both))
    available = {arch: {p: set(v) for p, v in listed.items()} for arch, listed in found.items()}
    return PackagePin(
        "nvidia_driver",
        release,
        {arch: dict(versions) for arch in APT_ARCHES},
        "ubuntu",
        index,
        available,
    )


def _package(paragraphs: Iterable[Mapping[str, str]], name: str, version: str) -> Mapping[str, str]:
    for paragraph in paragraphs:
        if paragraph.get("Package") == name and paragraph.get("Version") == version:
            return paragraph
    raise PinError(f"the index has no {name} {version}")


def pin_nvidia_gpus(
    network: Network, lock: Mapping[str, Any], codenames: Mapping[str, str]
) -> list[GpuPin]:
    """Pin the GPU list of every NVIDIA driver release the lock pins for an Ubuntu release.

    Raises:
        PinError: If an index, a package, the list or a cross-check does not check out.
    """
    pins: dict[str, GpuPin] = {}
    readmes: dict[str, set[str]] = {}
    for release, packages in lock["packages"]["nvidia_driver"].items():
        if not release.startswith("ubuntu-") or not isinstance(packages, Mapping):
            continue
        for package, package_version in packages.items():
            branch = nvidia_gpus.branch_of(str(package))
            if branch is None or checks.MARKER_RE.search(str(package_version)):
                continue
            version = nvidia_gpus.upstream_version(str(package_version))
            if release not in codenames:
                raise PinError(f"no codename for {release} in platform_facts")
            note, paragraphs = _ubuntu_restricted(network, f"{codenames[release]}-updates")
            common = _package(
                paragraphs, nvidia_gpus.COMMON_PACKAGE.format(branch=branch), str(package_version)
            )
            source = f"{UBUNTU_ARCHIVE}/{common['Filename']}"
            deb = network.download(source)
            package_sha256 = hashlib.sha256(deb).hexdigest()
            if package_sha256 != common.get("SHA256"):
                raise PinError(f"{source} has sha256 {package_sha256}, the index says otherwise")
            path = nvidia_gpus.JSON_PATH.format(branch=branch)
            try:
                data = network.extract(deb, path)
                gpus = nvidia_gpus.parse_supported_gpus(data)
                if version not in readmes:
                    readme = network.download(nvidia_gpus.README_URL.format(version=version))
                    readmes[version] = nvidia_gpus.parse_readme(readme.decode("utf-8"))
            except nvidia_gpus.GpuListError as exc:
                raise PinError(f"{source}: {exc}") from exc
            open_pkg = _package(
                paragraphs, nvidia_gpus.OPEN_PACKAGE.format(branch=branch), str(package_version)
            )
            proprietary = _package(
                paragraphs,
                nvidia_gpus.PROPRIETARY_PACKAGE.format(branch=branch),
                str(package_version),
            )
            problems = nvidia_gpus.cross_check(
                gpus,
                readme=readmes[version],
                open_aliases=nvidia_gpus.parse_modaliases(open_pkg.get("Modaliases", "")),
                aliases=nvidia_gpus.parse_modaliases(proprietary.get("Modaliases", "")),
            )
            if problems:
                raise PinError(f"{release} {version}: " + "; ".join(problems))
            sha256 = hashlib.sha256(data).hexdigest()
            if version in pins:
                if pins[version].sha256 != sha256:
                    raise PinError(f"{release}: another supported-gpus.json for {version}")
                pins[version].notes.append(f"the same file in {release} ({package_version})")
                continue
            pins[version] = GpuPin(
                version,
                source,
                package_sha256,
                path,
                sha256,
                gpus,
                [
                    f"supported-gpus.json of NVIDIA driver {version}, from Ubuntu's "
                    f"{common['Package']} {package_version} ({note})",
                    f"cross-checked: the {len(gpus.open_module)} open-module IDs equal NVIDIA's "
                    f"open-gpu-kernel-modules README at tag {version} and the Modaliases of "
                    f"{open_pkg['Package']}; the {len(gpus.current)} current IDs equal the "
                    f"Modaliases of {proprietary['Package']}",
                ],
            )
    return list(pins.values())


def _id_lines(ids: Sequence[str], indent: str, per_line: int = 12) -> list[str]:
    quoted = [f'"{i}"' for i in ids]
    rows = [", ".join(quoted[n : n + per_line]) for n in range(0, len(quoted), per_line)]
    return [f"{indent}{row}," for row in rows[:-1]] + [f"{indent}{rows[-1]}"] if rows else []


def _comment(lines: Iterable[str], indent: str = "") -> list[str]:
    return [f"{indent}# {line}" for line in lines]


def render_gpu_pins(pins: Iterable[GpuPin], indent: str = "") -> list[str]:
    """The entries of ``nvidia_driver_gpus.releases`` in the lock's format."""
    out: list[str] = []
    for pin in pins:
        notes = [
            part for note in pin.notes for part in textwrap.wrap(note, 80, break_on_hyphens=False)
        ]
        out += [f'{indent}"{pin.version}":', *_comment(notes, indent + "  ")]
        out += [
            f"{indent}  source: {pin.source}",
            f"{indent}  package_sha256: {pin.package_sha256}",
            f"{indent}  path: {pin.path}",
            f"{indent}  sha256: {pin.sha256}",
            f"{indent}  open_module: [",
            *_id_lines(pin.gpus.open_module, indent + "    "),
            f"{indent}  ]",
            f"{indent}  proprietary_only: [",
            *_id_lines(pin.gpus.proprietary_only, indent + "    "),
            f"{indent}  ]",
        ]
    return out


# What marks a pin gone from its index among the run's problems.
GONE = " is no longer in its index; "


def _manager(release: str) -> str:
    rpm = checks.rpm_release(release)
    if rpm is None:
        return "apt"
    return "zypper" if rpm[0] == "opensuse" else "dnf"


def _gone(lock: Mapping[str, Any], pin: PackagePin, gone: list[str]) -> list[str]:
    """Report every version the lock pins for the release that its indexes no longer list.

    A package's one version is looked up in what every architecture's indexes
    list (it installs on each), a version per architecture in what its
    architecture's list.

    Args:
        lock: The lock.
        pin: What the indexes list now, per architecture.
        gone: Receives one line per version gone.

    Returns:
        A comment line per version gone, to print before the new pin.
    """
    pinned = lock["packages"][pin.component].get(pin.release)
    if not isinstance(pinned, Mapping):
        return []
    lines = []
    for package, version in pinned.items():
        per_arch = isinstance(version, Mapping)
        pairs = version.items() if per_arch else [(arch, version) for arch in APT_ARCHES]
        for arch, value in pairs:
            listed = pin.available.get(str(arch), {}).get(str(package), set())
            if checks.MARKER_RE.search(str(value)) or str(value) in listed:
                continue
            label = f" ({arch})" if per_arch or arch != "x86_64" else ""
            message = (
                f"packages.{pin.component}.{pin.release}: the pinned {package}{label} {value}"
                f"{GONE}{_manager(pin.release)} cannot install it"
            )
            gone.append(message)
            lines.append(f"# NOT IN THE INDEX: {message}")
    return lines


def render_package_pins(versions: Mapping[str, Mapping[str, str]]) -> str:
    """A release's package pins in the lock's format, from the x86_64 and aarch64 versions.

    A package whose versions are the same gets one version, the others
    ``{x86_64: <version>, aarch64: <version>}``.

    Args:
        versions: ``{arch: {package: version}}`` for x86_64 and aarch64.

    Returns:
        The inside of the release's mapping (``incus: "1:6.0.7-..."``).
    """
    main, other = versions["x86_64"], versions["aarch64"]
    parts = []
    for package, version in main.items():
        if other[package] == version:
            parts.append(f'{package}: "{version}"')
        else:
            parts.append(f'{package}: {{x86_64: "{version}", aarch64: "{other[package]}"}}')
    return ", ".join(parts)


def run(  # noqa: PLR0912, PLR0915 - one block per section
    lock: Mapping[str, Any],
    sources: Mapping[str, Any],
    platform_facts_vars: Mapping[str, Any],
    network: Network,
    now: dt.datetime,
) -> tuple[str, list[str]]:
    """Pin every section.

    Returns:
        The output in the lock's format, and one line per section that could not be pinned
        and per pinned version gone from its index (those last, each with :data:`GONE`).
    """
    out = [
        f"# make lock-pins {now.strftime('%Y-%m-%dT%H:%M:%SZ')}: read from public URLs;",
        "# nothing was installed or changed. Review, then paste each block where its",
        "# header says.",
        f"verified_on: {now.date().isoformat()}",
    ]
    failed: list[str] = []
    gone: list[str] = []
    keys: dict[str, KeyPin] = {}
    out.append("# --- repository_keys.keys")
    for name in KEY_URLS:
        try:
            key_pin = keys[name] = pin_key(network, name)
        except (PinError, net.FetchError) as exc:
            failed.append(f"repository_keys.keys.{name}: {exc}")
            out.append(f"# {name}: NOT PINNED: {exc}")
            continue
        out += [f"{name}:", *_comment(key_pin.sources, "  ")]
        out.append("  urls:")
        out += [f"    - {url}" for url in key_pin.urls]
        out.append(f"  fingerprint: {key_pin.fingerprint}")
    codenames = _codenames(platform_facts_vars)
    by_component: dict[str, list[str]] = {}
    for source in apt_sources(lock, sources):
        component, release, repo_name = source.component, source.release, source.repo_name
        lines = by_component.setdefault(component, [])
        try:
            key = _key_of(network, lock, keys, str(source.repo["key"]))
            if release not in codenames:
                raise PinError(f"no codename for {release} in platform_facts")
            pin = pin_packages(network, source, codenames[release], key)
        except (PinError, net.FetchError, OSError, ValueError) as exc:
            failed.append(f"packages.{component}.{release}: {exc}")
            lines.append(f"# {release}: NOT PINNED: {exc}")
            continue
        lines += _gone(lock, pin, gone)
        lines.append(f"{release}: {{{render_package_pins(pin.versions)}}}")
        lines += _comment(
            [f"InRelease of {repo_name} signed by {key.fingerprint}; {i}" for i in pin.index], "  "
        )
        main, other = pin.versions["x86_64"], pin.versions["aarch64"]
        differ = [p for p, v in main.items() if other[p] != v]
        lines += _comment(
            [
                f"a version per architecture for {', '.join(differ)}: the builds differ"
                if differ
                else "the same versions on x86_64 and aarch64"
            ],
            "  ",
        )
    driver_lines: list[str] = []
    driver_versions: set[str] = set()
    for release, pinned in lock["packages"]["nvidia_driver"].items():
        if not str(release).startswith("ubuntu-") or not isinstance(pinned, Mapping):
            continue
        try:
            if release not in codenames:
                raise PinError(f"no codename for {release} in platform_facts")
            driver = pin_driver(network, str(release), codenames[release], list(pinned))
        except (PinError, net.FetchError, OSError, ValueError) as exc:
            failed.append(f"packages.nvidia_driver.{release}: {exc}")
            driver_lines.append(f"# {release}: NOT PINNED: {exc}")
            continue
        driver_lines += _gone(lock, driver, gone)
        rendered = ", ".join(f'{p}: "{v}"' for p, v in driver.versions["x86_64"].items())
        driver_lines.append(f"{release}: {{{rendered}}}")
        driver_lines += _comment(
            [
                *driver.index,
                "one version for amd64 and arm64, the newest both list, as the lock pins it",
            ],
            "  ",
        )
        driver_versions |= {
            nvidia_gpus.upstream_version(v) for v in driver.versions["x86_64"].values()
        }
    key_of = functools.partial(_key_of, network, lock, keys)
    primaries: PrimaryCache = {}
    symbols = checks.kernel_symbol_query(sources)
    kernel_lines: list[str] = []
    still: list[str] = []
    for rpm_source in rpm_sources(lock, sources):
        component, release = rpm_source.component, rpm_source.release
        lines = by_component.setdefault(component, [])
        try:
            upstream = ""
            if component == "nvidia_driver":
                if len(driver_versions) != 1:
                    raise PinError(
                        "the rpm releases take the upstream release of the Ubuntu pins, and"
                        f" those pinned {sorted(driver_versions) or 'none'}"
                    )
                (upstream,) = driver_versions
            pin = pin_rpm_packages(
                network, rpm_source, key_of, driver=upstream, cache=primaries, symbols=symbols
            )
        except (PinError, net.FetchError, OSError, ValueError) as exc:
            if rpm_source.marked and isinstance(exc, NotBuiltError):
                still.append(f"packages.{component}.{release}: {exc}")
                lines.append(
                    f"# {release}: STILL NOT PINNABLE (the lock keeps its TODO(verify)): {exc}"
                )
                continue
            failed.append(f"packages.{component}.{release}: {exc}")
            lines.append(f"# {release}: NOT PINNED: {exc}")
            continue
        lines += _gone(lock, pin, gone)
        lines.append(f"{release}: {{{render_package_pins(pin.versions)}}}")
        notes = [*pin.index]
        if upstream:
            notes.append(
                f"the driver {upstream}, the Ubuntu pins' release, newest build;"
                f" {', '.join(sorted(nvidia_gpus.DRIVER_INDEPENDENT_PACKAGES))}, which no"
                " driver release names, at its newest"
            )
        main, other = pin.versions["x86_64"], pin.versions["aarch64"]
        differ = [p for p, v in main.items() if other[p] != v]
        notes.append(
            f"a version per architecture for {', '.join(differ)}: the builds differ"
            if differ
            else "the same versions on x86_64 and aarch64"
        )
        lines += _comment(notes, "  ")
        if component == "nvidia_driver" and checks.kernel_symbols_of(sources, release):
            try:
                kernel, floors = pin_kernel_floor(
                    network,
                    pin,
                    sources=sources,
                    key_of=key_of,
                    cache=primaries,
                    symbols=symbols,
                )
            except (PinError, net.FetchError) as exc:
                failed.append(f"{checks.KERNEL_FLOORS}.releases.{release}: {exc}")
                kernel_lines.append(f"# {release}: NOT PINNED: {exc}")
                continue
            rendered = ", ".join(f'{arch}: "{v}"' for arch, v in floors.items())
            kernel_lines.append(f"{release}: {{{kernel}: {{{rendered}}}}}")
            kernel_lines += _comment(
                [
                    f"the oldest {kernel} build in the release's own repositories from which on"
                    " every build provides every kernel symbol the pinned module requires, at"
                    " its value"
                ],
                "  ",
            )
    for component in COMPONENTS:
        out.append(
            f"# --- packages.{component} (apt and rpm releases;"
            " layout: ansible/component-sources.yml)"
        )
        out += by_component.get(component) or [
            "# no release of this component uses a vendor repository"
        ]
    out.append(
        "# --- packages.nvidia_driver (Ubuntu releases: Ubuntu's restricted pocket; rpm"
        " releases: ansible/component-sources.yml, at the Ubuntu pins' release)"
    )
    out += driver_lines + by_component.get("nvidia_driver", [])
    out.append(f"# --- {checks.KERNEL_FLOORS}.releases")
    if not kernel_lines:
        kernel_lines = [
            "# no driver source names kernel_symbols"
            if not symbols.modules
            else "# none: no release whose driver source names kernel_symbols got its driver"
            " pins in this run"
        ]
    out += kernel_lines
    out.append("# --- containers.images.dcgm_exporter")
    try:
        image = pin_dcgm(network)
    except (PinError, net.FetchError, ValueError) as exc:
        failed.append(f"containers.images.dcgm_exporter: {exc}")
        out.append(f"# NOT PINNED: {exc}")
    else:
        out += [
            "dcgm_exporter:",
            *_comment(image.notes, "  "),
            f"  image: {image.image}",
            f'  tag: "{image.tag}"',
            f"  digest: {image.digest}",
            f"  platforms: [{', '.join(image.platforms)}]",
        ]
    out.append("# --- containers.images.<name>.sizes (compressed bytes per platform)")
    for name, entry in lock["containers"]["images"].items():
        try:
            sizes = net.image_sizes(entry["image"], entry["digest"], network.registry_json)
        except (net.FetchError, KeyError, ValueError) as exc:
            failed.append(f"containers.images.{name}.sizes: {exc}")
            out.append(f"# {name}: NOT PINNED: {exc}")
            continue
        rendered = ", ".join(f"{platform}: {size}" for platform, size in sorted(sizes.items()))
        out.append(f"{name}: {{sizes: {{{rendered}}}}}")
    out.append("# --- incus_base_images.images.<name>")
    for name, entry in lock["incus_base_images"]["images"].items():
        try:
            base = pin_base_image(network, name, entry)
        except (PinError, net.FetchError, ValueError, KeyError) as exc:
            failed.append(f"incus_base_images.images.{name}: {exc}")
            out.append(f"# {name}: NOT PINNED: {exc}")
            continue
        out += [f"{name}:", *_comment(base.notes, "  "), f'  build: "{base.build}"', "  rootfs:"]
        for arch, root in base.rootfs.items():
            out += [f"    {arch}:", f'      url: "{root["url"]}"']
            out += [f'      sha256: "{root["sha256"]}"', f"      size: {root['size']}"]
        out += ["  fingerprints:"]
        out += [f'    {arch}: "{fp}"' for arch, fp in base.fingerprints.items()]
    out.append("# --- nvidia_driver_gpus.releases")
    try:
        gpu_pins = pin_nvidia_gpus(network, lock, codenames)
    except (PinError, net.FetchError, OSError, ValueError) as exc:
        failed.append(f"nvidia_driver_gpus: {exc}")
        out.append(f"# NOT PINNED: {exc}")
    else:
        out += render_gpu_pins(gpu_pins)
    out.append("# --- github_ssh_host_keys.keys")
    try:
        ssh_keys, ssh_sources = pin_github_keys(network)
    except PinError as exc:
        failed.append(f"github_ssh_host_keys: {exc}")
        out.append(f"# NOT PINNED: {exc}")
    else:
        out += _comment(ssh_sources)
        out += _comment(["every fingerprint computed from its key; every reachable source agrees"])
        for kind, public_key in ssh_keys.items():
            fingerprint = ssh_fingerprint(public_key)
            out.append(f'{kind}: {{public_key: "{public_key}", fingerprint: "{fingerprint}"}}')
    if failed:
        out.append(f"# {len(failed)} section(s) not pinned; see the NOT PINNED lines")
    if gone:
        out.append(
            f"# {len(gone)} pinned version(s) not in their index; see the NOT IN THE INDEX lines"
        )
    if still:
        out.append(
            f"# {len(still)} release(s) the lock leaves as TODO(verify) still cannot be pinned;"
            " see the STILL NOT PINNABLE lines"
        )
    return "\n".join(out) + "\n", [*failed, *gone]


def main(argv: Sequence[str] | None = None) -> int:
    """Print the pins; 1 when any section cannot be pinned or a pinned version left its index."""
    parser = argparse.ArgumentParser(prog="lock-pins", description=__doc__.splitlines()[0])
    parser.add_argument("--lock", type=Path, default=Path("versions.lock.yml"))
    parser.add_argument("--sources", type=Path, default=Path("ansible/component-sources.yml"))
    parser.add_argument(
        "--codenames",
        type=Path,
        default=Path("ansible/roles/platform_facts/vars/debian.yml"),
        help="the Debian-family codename table",
    )
    args = parser.parse_args(argv)
    try:
        lock = checks.load(args.lock)
        sources = yaml.safe_load(args.sources.read_text(encoding="utf-8"))
        facts = yaml.safe_load(args.codenames.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"lock-pins: {exc}\n")
        return 1
    text, failed = run(lock, sources, facts, Network(), dt.datetime.now(dt.UTC))
    sys.stdout.write(text)
    for line in failed:
        label = "not in the index" if GONE in line else "not pinned"
        sys.stderr.write(f"lock-pins: {label}: {line}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
