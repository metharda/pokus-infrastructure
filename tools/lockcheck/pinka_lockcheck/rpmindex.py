"""Signed rpm package indexes: the repository metadata's signature, then the index's hash.

An rpm repository publishes ``repodata/repomd.xml``, which states the hash of
each metadata file, among them the primary index (every package with its
name, architecture and version). A vendor that signs its repository
(``repo_gpgcheck=1``) publishes ``repodata/repomd.xml.asc``, a detached
signature of ``repomd.xml`` by the repository's key. A primary index read
here is trusted only when that signature verifies with the pinned key alone
(``gpgv``), the index has the hash ``repomd.xml`` states (SHA256 or SHA512;
a weaker hash is refused) and, decompressed, the hash it states for the
decompressed file where it states one. A repository without a signature is
refused, and so is an index location that dnf could read elsewhere (an
``xml:base``, a percent-encoded or backslashed path). ``repomd.xml``
carries no date after which it is out of date (apt's ``Valid-Until``), so
an old, validly signed ``repomd.xml`` served again cannot be told from a
current one; dnf and zypper cannot tell either.

The primary index is compressed with gzip, xz, bzip2 or zstd, as its name
says. zstd is decompressed with the ``zstd`` command, as the signature is
checked with ``gpgv``: the Python of the tooling has no zstd module.

Versions are compared as rpm compares them (:func:`compare_versions`).

Network, ``gpgv`` and ``zstd`` are parameters, so the tests run without them.
"""

from __future__ import annotations

import bz2
import gzip
import hashlib
import lzma
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from pinka_lockcheck import aptindex, net

REPOMD = "repodata/repomd.xml"
SIGNATURE = "repodata/repomd.xml.asc"
REPO_NS = "{http://linux.duke.edu/metadata/repo}"
COMMON_NS = "{http://linux.duke.edu/metadata/common}"
# The hashes trusted, by the name repomd.xml gives them (sha1 and md5 are not).
HASHES = {"sha256": hashlib.sha256, "sha512": hashlib.sha512}


class RpmIndexError(RuntimeError):
    """Repository metadata or an index cannot be trusted or read; the message says why."""


def verify_detached(keyring: bytes, signature: bytes, data: bytes) -> None:
    """Check a detached signature with ``gpgv`` and the given keyring alone.

    Args:
        keyring: The keyring's packets, binary (not armored).
        signature: The detached signature (armored or binary).
        data: The signed file.

    Raises:
        RpmIndexError: If gpgv is missing or the signature does not verify.
    """
    command = shutil.which("gpgv")
    if command is None:
        raise RpmIndexError("gpgv is not installed (Debian and Ubuntu package gpgv)")
    with tempfile.TemporaryDirectory() as tmp:
        ring, sig, signed = Path(tmp, "keyring.gpg"), Path(tmp, "data.asc"), Path(tmp, "data")
        ring.write_bytes(keyring)
        sig.write_bytes(signature)
        signed.write_bytes(data)
        done = subprocess.run(  # noqa: S603 - fixed arguments
            [command, "--keyring", str(ring), str(sig), str(signed)],
            capture_output=True,
            check=False,
        )
    if done.returncode != 0:
        detail = done.stderr.decode(errors="replace").strip().splitlines()
        raise RpmIndexError(f"the signature does not verify with the key: {' / '.join(detail)}")


def unzstd(data: bytes) -> bytes:
    """Decompress zstd data with the ``zstd`` command.

    Raises:
        RpmIndexError: If zstd is missing or the data is not zstd.
    """
    command = shutil.which("zstd")
    if command is None:
        raise RpmIndexError("zstd is not installed (Debian and Ubuntu package zstd)")
    done = subprocess.run(  # noqa: S603 - fixed arguments
        [command, "--decompress", "--stdout", "--quiet"],
        input=data,
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        detail = done.stderr.decode(errors="replace").strip().splitlines()
        raise RpmIndexError(f"zstd cannot decompress it: {' / '.join(detail)}")
    return done.stdout


# The primary index's compression, by the end of its name.
DECOMPRESS: tuple[tuple[str, str], ...] = (
    (".gz", "gzip"),
    (".xz", "xz"),
    (".bz2", "bzip2"),
    (".zst", "zstd"),
    (".xml", "none"),
)


def _decompress(name: str, data: bytes, zstd: Callable[[bytes], bytes]) -> bytes:
    kind = next((k for suffix, k in DECOMPRESS if name.endswith(suffix)), None)
    try:
        if kind == "gzip":
            return gzip.decompress(data)
        if kind == "xz":
            return lzma.decompress(data)
        if kind == "bzip2":
            return bz2.decompress(data)
    except (OSError, EOFError, lzma.LZMAError, zlib.error, ValueError) as exc:
        raise RpmIndexError(f"{name} cannot be decompressed as {kind}: {exc}") from exc
    if kind == "zstd":
        return zstd(data)
    if kind == "none":
        return data
    raise RpmIndexError(
        f"{name}: unknown compression (known: {', '.join(s for s, _ in DECOMPRESS)})"
    )


# --- versions -----------------------------------------------------------------------------------


def _alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _segment(text: str, start: int, digits: bool) -> int:
    end = start
    while (
        end < len(text)
        and text[end].isascii()
        and (text[end].isdigit() if digits else text[end].isalpha())
    ):
        end += 1
    return end


def vercmp(left: str, right: str) -> int:  # noqa: PLR0911, PLR0912 - rpm's rpmvercmp
    """Compare two version or release strings as rpm's ``rpmvercmp`` does.

    Separators (anything but ASCII letters, digits, ``~`` and ``^``) only
    split segments; a numeric segment is newer than an alphabetic one, numbers
    compare as numbers, letters as strings; ``~`` sorts before anything, even
    the end, and ``^`` after the end but before anything else.

    Returns:
        -1, 0 or 1.
    """
    if left == right:
        return 0
    i = j = 0
    while i < len(left) or j < len(right):
        while i < len(left) and not _alnum(left[i]) and left[i] not in "~^":
            i += 1
        while j < len(right) and not _alnum(right[j]) and right[j] not in "~^":
            j += 1
        a = left[i] if i < len(left) else ""
        b = right[j] if j < len(right) else ""
        if a == "~" or b == "~":
            if a != "~":
                return 1
            if b != "~":
                return -1
            i, j = i + 1, j + 1
            continue
        if a == "^" or b == "^":
            if not a:
                return -1
            if not b:
                return 1
            if a != "^":
                return 1
            if b != "^":
                return -1
            i, j = i + 1, j + 1
            continue
        if not (a and b):
            break
        digits = a.isdigit()
        end_i, end_j = _segment(left, i, digits), _segment(right, j, digits)
        one, two = left[i:end_i], right[j:end_j]
        i, j = end_i, end_j
        if not two:
            return 1 if digits else -1
        if digits:
            one, two = one.lstrip("0"), two.lstrip("0")
            if len(one) != len(two):
                return 1 if len(one) > len(two) else -1
        if one != two:
            return 1 if one > two else -1
    if i >= len(left) and j >= len(right):
        return 0
    return -1 if i >= len(left) else 1


def split_evr(text: str) -> tuple[int, str, str]:
    """``[epoch:]version[-release]`` as ``(epoch, version, release)``; no epoch is 0."""
    epoch, colon, rest = text.partition(":")
    if not colon:
        epoch, rest = "0", text
    version, _, release = rest.rpartition("-") if "-" in rest else (rest, "", "")
    return int(epoch or "0"), version, release


def compare_versions(left: str, right: str) -> int:
    """Compare two ``[epoch:]version-release`` strings as rpm does: epoch, version, release."""
    one, two = split_evr(left), split_evr(right)
    if one[0] != two[0]:
        return 1 if one[0] > two[0] else -1
    return vercmp(one[1], two[1]) or vercmp(one[2], two[2])


def newest(versions: Iterable[str]) -> str:
    """The newest of some ``[epoch:]version-release`` strings, as rpm orders them.

    Raises:
        ValueError: If there are none.
    """
    found = ""
    for version in versions:
        if not found or compare_versions(version, found) > 0:
            found = version
    if not found:
        raise ValueError("no version")
    return found


def evr(epoch: str | None, version: str, release: str) -> str:
    """The version as the lock writes it: ``version-release``, ``epoch:`` before it unless 0."""
    text = f"{version}-{release}" if release else version
    return f"{epoch}:{text}" if epoch and epoch != "0" else text


# --- repository metadata ------------------------------------------------------------------------


@dataclass(frozen=True)
class Primary:
    """The primary index as ``repomd.xml`` names it.

    Attributes:
        href: Its path below the repository's base.
        field: Its hash's name (``sha256``).
        digest: Its hash, compressed.
        open_digest: Its hash decompressed, or empty where not stated.
        open_field: The name of that hash.
    """

    href: str
    field: str
    digest: str
    open_digest: str = ""
    open_field: str = ""


def _checksum(data: ET.Element, tag: str, where: str) -> tuple[str, str]:
    node = data.find(f"{REPO_NS}{tag}")
    if node is None:
        return "", ""
    kind = (node.get("type") or "").lower()
    if kind == "sha":  # createrepo's old name for sha1
        kind = "sha1"
    value = (node.text or "").strip().lower()
    if kind not in HASHES:
        raise RpmIndexError(
            f"{where} states the primary index's {tag} as {kind or 'no type'}"
            f" (trusted: {', '.join(HASHES)})"
        )
    if len(value) != HASHES[kind]().digest_size * 2 or any(
        c not in "0123456789abcdef" for c in value
    ):
        raise RpmIndexError(f"{where} states a {kind} {tag} that is not one: {value!r}")
    return kind, value


# An xml:base on <location>, which dnf follows to another place.
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"


def _safe_href(href: str, where: str) -> str:
    parts = urlsplit(href)
    if (
        not href
        or parts.scheme
        or parts.netloc
        or href.startswith("/")
        or ".." in href.split("/")
        or "%" in href
        or "\\" in href
        or parts.query
        or parts.fragment
    ):
        raise RpmIndexError(
            f"{where} names the primary index at {href!r}, not below the repository"
        )
    return href


def primary_of(repomd: bytes, where: str) -> Primary:
    """The primary index ``repomd.xml`` names, with its hashes.

    Args:
        repomd: ``repomd.xml``, its signature checked.
        where: Its URL, for the messages.

    Raises:
        RpmIndexError: If it is not repository metadata, names no primary
            index or one with a weak or no hash, or one outside the repository.
    """
    try:
        root = ET.fromstring(repomd)  # noqa: S314 - signed metadata
    except ET.ParseError as exc:
        raise RpmIndexError(f"{where} is not XML: {exc}") from exc
    if root.tag != f"{REPO_NS}repomd":
        raise RpmIndexError(f"{where} is not rpm repository metadata (root {root.tag})")
    found = [d for d in root.findall(f"{REPO_NS}data") if d.get("type") == "primary"]
    if len(found) != 1:
        raise RpmIndexError(f"{where} names {len(found)} primary indexes, expected one")
    data = found[0]
    location = data.find(f"{REPO_NS}location")
    if location is not None and (location.get(XML_BASE) or location.get("base")):
        raise RpmIndexError(
            f"{where} names the primary index with a base of its own"
            f" ({location.get(XML_BASE) or location.get('base')!r}), not below the repository"
        )
    href = _safe_href((location.get("href") or "") if location is not None else "", where)
    field, digest = _checksum(data, "checksum", where)
    if not digest:
        raise RpmIndexError(f"{where} states no checksum of the primary index")
    open_field, open_digest = _checksum(data, "open-checksum", where)
    return Primary(href, field, digest, open_digest, open_field)


def read_repomd(
    fetch: Callable[[str], bytes],
    verify: Callable[[bytes, bytes, bytes], None],
    keyring: bytes,
    base: str,
) -> bytes:
    """Download ``repomd.xml`` and check its detached signature.

    Args:
        fetch: ``url -> content``.
        verify: ``(keyring, signature, data)`` (:func:`verify_detached`),
            raising on a bad signature.
        keyring: The keyring to check it with, binary.
        base: The repository's base URL (where ``repodata/`` is).

    Returns:
        ``repomd.xml`` as downloaded, its signature checked.

    Raises:
        RpmIndexError: If the signature cannot be fetched or does not verify.
        net.FetchError: If ``repomd.xml`` cannot be downloaded.
    """
    url = f"{base}/{REPOMD}"
    data = fetch(url)
    try:
        signature = fetch(f"{base}/{SIGNATURE}")
    except net.FetchError as exc:
        raise RpmIndexError(
            f"{url}: its signature cannot be fetched, and the repository is not read"
            f" without one: {exc}"
        ) from exc
    try:
        verify(keyring, signature, data)
    except (RpmIndexError, aptindex.AptIndexError) as exc:
        raise RpmIndexError(f"{url}: {exc}") from exc
    return data


@dataclass(frozen=True)
class PrimaryFile:
    """One primary index as read, its hashes checked against ``repomd.xml``.

    Attributes:
        url: Where it was read.
        field: The hash checked (``sha256``).
        digest: Its value.
        packages: ``(name, arch, version)`` of every package it lists.
    """

    url: str
    field: str
    digest: str
    packages: list[tuple[str, str, str]]


def _packages(xml: bytes, url: str) -> list[tuple[str, str, str]]:
    packages = []
    try:
        root = ET.fromstring(xml)  # noqa: S314 - hash-checked metadata
    except ET.ParseError as exc:
        raise RpmIndexError(f"{url} is not XML: {exc}") from exc
    if root.tag != f"{COMMON_NS}metadata":
        raise RpmIndexError(f"{url} is not a primary index (root {root.tag})")
    for package in root.findall(f"{COMMON_NS}package"):
        if package.get("type") != "rpm":
            continue
        name = (package.findtext(f"{COMMON_NS}name") or "").strip()
        arch = (package.findtext(f"{COMMON_NS}arch") or "").strip()
        version = package.find(f"{COMMON_NS}version")
        if not name or not arch or version is None or not version.get("ver"):
            raise RpmIndexError(f"{url} lists a package without a name, arch or version")
        packages.append(
            (
                name,
                arch,
                evr(version.get("epoch"), version.get("ver") or "", version.get("rel") or ""),
            )
        )
    return packages


def read_primary(
    fetch: Callable[[str], bytes],
    repomd: bytes,
    base: str,
    zstd: Callable[[bytes], bytes] = unzstd,
) -> PrimaryFile:
    """Download the primary index ``repomd.xml`` names and check its hashes.

    Args:
        fetch: ``url -> content``.
        repomd: ``repomd.xml``, its signature checked (:func:`read_repomd`).
        base: The repository's base URL.
        zstd: Decompresses zstd data (:func:`unzstd`).

    Returns:
        The index and its packages.

    Raises:
        RpmIndexError: If a hash differs or the index cannot be read.
        net.FetchError: If it cannot be downloaded.
    """
    primary = primary_of(repomd, f"{base}/{REPOMD}")
    url = f"{base}/{primary.href}"
    data = fetch(url)
    actual = HASHES[primary.field](data).hexdigest()
    if actual != primary.digest:
        raise RpmIndexError(f"{url} has {primary.field} {actual}, {REPOMD} says {primary.digest}")
    xml = _decompress(primary.href, data, zstd)
    if primary.open_digest:
        opened = HASHES[primary.open_field](xml).hexdigest()
        if opened != primary.open_digest:
            raise RpmIndexError(
                f"{url} decompressed has {primary.open_field} {opened},"
                f" {REPOMD} says {primary.open_digest}"
            )
    return PrimaryFile(url, primary.field, actual, _packages(xml, url))


def of_arch(packages: Iterable[tuple[str, str, str]], arch: str) -> dict[str, set[str]]:
    """The versions of an index's packages that install on one architecture.

    Args:
        packages: ``(name, arch, version)`` (:attr:`PrimaryFile.packages`).
        arch: The architecture (``x86_64``, ``aarch64``).

    Returns:
        ``{package: {version, ...}}`` of the packages of ``arch`` or ``noarch``.
    """
    versions: dict[str, set[str]] = {}
    for name, package_arch, version in packages:
        if package_arch in (arch, "noarch"):
            versions.setdefault(name, set()).add(version)
    return versions


def read_index(
    fetch: Callable[[str], bytes],
    verify: Callable[[bytes, bytes, bytes], None],
    keyring: bytes,
    base: str,
    arch: str,
    *,
    zstd: Callable[[bytes], bytes] = unzstd,
) -> aptindex.Index:
    """One architecture's packages and versions of a signed rpm repository.

    Args:
        fetch: ``url -> content``.
        verify: ``(keyring, signature, data)``, raising on a bad signature.
        keyring: The repository's key, binary.
        base: The repository's base URL for that architecture.
        arch: The architecture.
        zstd: Decompresses zstd data.

    Returns:
        The index (its URL is the primary index's) and its versions.

    Raises:
        RpmIndexError: As :func:`read_repomd` and :func:`read_primary`.
    """
    primary = read_primary(fetch, read_repomd(fetch, verify, keyring, base), base, zstd)
    return aptindex.Index(primary.url, of_arch(primary.packages, arch))
