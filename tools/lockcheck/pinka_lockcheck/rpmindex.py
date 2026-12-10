"""Signed rpm package indexes: the repository metadata's signature, then the index's hash.

An rpm repository publishes ``repodata/repomd.xml``, which states the hash of
each metadata file, among them the primary index (every package with its
name, architecture and version). A vendor that signs its repository
(``repo_gpgcheck=1``) publishes ``repodata/repomd.xml.asc``, a detached
signature of ``repomd.xml`` by the repository's key. A primary index read
here is trusted only when that signature verifies with the pinned key alone
(``gpgv``), the index has the hash ``repomd.xml`` states (SHA256 or SHA512;
a weaker hash is refused) and, decompressed, the hash it states for the
decompressed file where it states one. Such a repository without its
signature is refused, and so is an index location that dnf could read elsewhere (an
``xml:base``, a percent-encoded or backslashed path). ``repomd.xml``
carries no date after which it is out of date (apt's ``Valid-Until``), so
an old, validly signed ``repomd.xml`` served again cannot be told from a
current one; dnf and zypper cannot tell either.

Fedora's and EPEL's repositories publish no signature of ``repomd.xml``:
dnf trusts the hashes of ``repomd.xml`` that Fedora's metalink states,
fetched over HTTPS from mirrors.fedoraproject.org, and the packages'
signatures. :func:`read_metalink_repomd` does the same: it reads the
metalink's sha256 values of ``repomd.xml`` (the current one and the
alternates it still accepts) and the HTTPS mirrors it lists, and takes
``repomd.xml`` from the first mirror whose copy has one of those hashes
(of the first :data:`METALINK_MIRRORS`). Only Fedora's metalink service is
read (:data:`pinka_lockcheck.checks.METALINK_SERVICE`).
This is weaker than a signature: it trusts the metalink service and the
HTTPS certificate of mirrors.fedoraproject.org (and of any HTTPS host it
redirects to; a redirect to plain HTTP is refused), not a key.

The primary index is parsed incrementally: openSUSE Leap 16.0's lists every
architecture and update in one file of more than a gigabyte.

A kernel module package built for one kernel (openSUSE's kmp) requires each
kernel symbol it uses at the value of that kernel's build
(``ksym(default:<symbol>) = <crc>``), and each kernel build provides its
symbols so. Asked for (:class:`SymbolQuery`), the index's ``ksym(...)``
requirements of the module packages are read with the packages, then, in a
second pass, the kernel packages' provides of those symbols, so
:func:`kernel_floor` can name the oldest kernel build from which on every
build provides them all, so the module loads into each.

The primary index is compressed with gzip, xz, bzip2 or zstd, as its name
says. zstd is decompressed with the ``zstd`` command, as the signature is
checked with ``gpgv``: the Python of the tooling has no zstd module.

Versions are compared as rpm compares them (:func:`compare_versions`).

Network, ``gpgv`` and ``zstd`` are parameters, so the tests run without them.
"""

from __future__ import annotations

import bz2
import functools
import gzip
import hashlib
import io
import itertools
import lzma
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from urllib.parse import urlsplit

from pinka_lockcheck import aptindex, net

REPOMD = "repodata/repomd.xml"
SIGNATURE = "repodata/repomd.xml.asc"
REPO_NS = "{http://linux.duke.edu/metadata/repo}"
COMMON_NS = "{http://linux.duke.edu/metadata/common}"
RPM_NS = "{http://linux.duke.edu/metadata/rpm}"
# The capabilities of kernel symbols (openSUSE's kernels and kmps).
SYMBOL_PREFIX = "ksym("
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


METALINK_NS = "{http://www.metalinker.org/}"
# How many of the mirrors a metalink lists are tried, in its order.
METALINK_MIRRORS = 5


def metalink_hashes(metalink: bytes, where: str) -> tuple[set[str], list[str]]:
    """The sha256 values of ``repomd.xml`` and the HTTPS repository bases a metalink states.

    Args:
        metalink: Fedora's metalink for one repository and architecture.
        where: Its URL, for the messages.

    Returns:
        The sha256 values (the current ``repomd.xml`` and the alternates the
        metalink still accepts) and the bases of the HTTPS mirrors, in the
        metalink's order (each mirror's ``.../repodata/repomd.xml`` without
        ``/repodata/repomd.xml``).

    Raises:
        RpmIndexError: If it is not a metalink for ``repomd.xml``, states no
            sha256 or lists no HTTPS mirror.
    """
    try:
        root = ET.fromstring(metalink)  # noqa: S314 - fetched over HTTPS from Fedora
    except ET.ParseError as exc:
        raise RpmIndexError(f"{where} is not XML: {exc}") from exc
    files = [
        f for f in root.iter(f"{METALINK_NS}file") if f.get("name") == REPOMD.rsplit("/", 1)[1]
    ]
    if root.tag != f"{METALINK_NS}metalink" or len(files) != 1:
        raise RpmIndexError(f"{where} is not a metalink for one repomd.xml")
    hashes = {
        (node.text or "").strip().lower()
        for node in files[0].iter(f"{METALINK_NS}hash")
        if node.get("type") == "sha256"
    }
    size = hashlib.sha256().digest_size * 2
    hashes = {h for h in hashes if len(h) == size and all(c in "0123456789abcdef" for c in h)}
    suffix = f"/{REPOMD}"
    bases = [
        text[: -len(suffix)]
        for node in files[0].iter(f"{METALINK_NS}url")
        if node.get("protocol") == "https"
        for text in [(node.text or "").strip()]
        if text.startswith("https://") and text.endswith(suffix)
    ]
    if not hashes:
        raise RpmIndexError(f"{where} states no sha256 of repomd.xml")
    if not bases:
        raise RpmIndexError(f"{where} lists no HTTPS mirror")
    return hashes, bases


def read_metalink_repomd(fetch: Callable[[str], bytes], metalink: str) -> tuple[bytes, str]:
    """``repomd.xml`` of an unsigned repository, checked against Fedora's metalink.

    The metalink is fetched over HTTPS; the first of its HTTPS mirrors (at
    most :data:`METALINK_MIRRORS`, in its order) that serves a ``repomd.xml``
    with one of its sha256 values is the repository read. Weaker than a
    signature (module docstring).

    Args:
        fetch: ``url -> content``.
        metalink: The metalink's URL (``https://mirrors.fedoraproject.org/metalink?...``).

    Returns:
        ``repomd.xml`` and the base URL of the mirror it came from.

    Raises:
        RpmIndexError: If the metalink cannot be read or no mirror tried
            serves a ``repomd.xml`` it states.
        net.FetchError: If the metalink cannot be downloaded.
    """
    hashes, bases = metalink_hashes(fetch(metalink), metalink)
    tried = []
    for base in bases[:METALINK_MIRRORS]:
        url = f"{base}/{REPOMD}"
        try:
            data = fetch(url)
        except net.FetchError as exc:
            tried.append(f"{url}: {exc}")
            continue
        actual = hashlib.sha256(data).hexdigest()
        if actual in hashes:
            return data, base
        tried.append(f"{url}: sha256 {actual}, which the metalink does not state")
    raise RpmIndexError(
        f"{metalink}: no mirror tried serves a repomd.xml the metalink states ({'; '.join(tried)})"
    )


# (name, arch, version) of a package in an index.
PackageKey = tuple[str, str, str]


@dataclass(frozen=True)
class SymbolQuery:
    """The kernel symbols to read from a primary index.

    Attributes:
        modules: The packages whose ``ksym(...)`` requirements are read
            (kernel module packages built for one kernel).
        kernels: The packages whose ``ksym(...)`` provides are read, only of
            the symbols some module requires (the kernel packages).
    """

    modules: frozenset[str]
    kernels: frozenset[str]


@dataclass(frozen=True)
class PrimaryFile:
    """One primary index as read, its hashes checked against ``repomd.xml``.

    Attributes:
        url: Where it was read.
        field: The hash checked (``sha256``).
        digest: Its value.
        packages: ``(name, arch, version)`` of every package it lists.
        symbols: With a :class:`SymbolQuery`: per module package build, the
            kernel symbols it requires, and per kernel package build, those of
            them it provides, each with its value (``""`` for none).
    """

    url: str
    field: str
    digest: str
    packages: list[PackageKey]
    symbols: dict[PackageKey, dict[str, str]] = dataclass_field(default_factory=dict)


def _elements(xml: bytes, url: str) -> Iterator[ET.Element]:
    """Every rpm ``<package>`` of a primary index, parsed element by element.

    Only a ``<package>`` directly below ``<metadata>`` counts, as for dnf and
    zypper (libsolv); one nested deeper is not a package. Each is given when
    it ends and cleared after, so memory holds the document's bytes and what
    the caller keeps, never the whole tree (openSUSE Leap 16.0's index is more
    than a gigabyte of XML).
    """
    root: ET.Element | None = None
    depth = 0
    try:
        for event, element in ET.iterparse(  # noqa: S314 - hash-checked metadata
            io.BytesIO(xml), events=("start", "end")
        ):
            if event == "start":
                depth += 1
                if root is None:
                    root = element
                    if root.tag != f"{COMMON_NS}metadata":
                        raise RpmIndexError(f"{url} is not a primary index (root {root.tag})")
                continue
            depth -= 1
            if depth != 1 or element.tag != f"{COMMON_NS}package" or root is None:
                continue
            if element.get("type") == "rpm":
                yield element
            element.clear()
            root.clear()
    except ET.ParseError as exc:
        raise RpmIndexError(f"{url} is not XML: {exc}") from exc
    if root is None:
        raise RpmIndexError(f"{url} is not XML: it is empty")


def _symbols(package: ET.Element, kind: str, wanted: Callable[[str], bool]) -> dict[str, str]:
    """A package's ``ksym(...)`` requirements or provides (``kind``) that ``wanted`` keeps.

    Every ``<rpm:entry>`` of every ``<rpm:requires>`` (or ``provides``) block
    of the package's ``<format>`` counts, as for libsolv.
    """
    found: dict[str, str] = {}
    for entries in package.findall(f"{COMMON_NS}format/{RPM_NS}{kind}"):
        for entry in entries.findall(f"{RPM_NS}entry"):
            name = entry.get("name") or ""
            if name.startswith(SYMBOL_PREFIX) and wanted(name):
                found[name] = entry.get("ver") or ""
    return found


def merge_symbols(
    into: dict[PackageKey, dict[str, str]],
    more: Mapping[PackageKey, Mapping[str, str]],
    url: str,
) -> None:
    """Add one index's kernel symbols to those of the release's other indexes.

    Raises:
        RpmIndexError: If a build another index lists has other symbols here.
    """
    for key, found in more.items():
        _keep_symbols(into, key, dict(found), url)


def _keep_symbols(
    symbols: dict[PackageKey, dict[str, str]], key: PackageKey, found: dict[str, str], url: str
) -> None:
    """Keep a build's symbols; a build listed twice must list the same ones."""
    if key in symbols and symbols[key] != found:
        raise RpmIndexError(
            f"{url} lists {key[0]} {key[2]} ({key[1]}) twice with different kernel symbols"
        )
    symbols[key] = found


def _packages(
    xml: bytes, url: str, query: SymbolQuery | None = None
) -> tuple[list[PackageKey], dict[PackageKey, dict[str, str]]]:
    """Every package of a primary index and, with ``query``, the kernel symbols asked for.

    The modules' requirements are read with the packages; the kernels'
    provides of the symbols any module requires in a second pass, so only
    those are kept (a kernel build provides tens of thousands).
    """
    packages = []
    symbols: dict[PackageKey, dict[str, str]] = {}
    for element in _elements(xml, url):
        key = _package(element, url)
        packages.append(key)
        if query and key[0] in query.modules:
            _keep_symbols(symbols, key, _symbols(element, "requires", lambda _: True), url)
    needed = {name for required in symbols.values() for name in required}
    if query and needed and any(key[0] in query.kernels for key in packages):
        for element in _elements(xml, url):
            key = _package(element, url)
            if key[0] in query.kernels:
                _keep_symbols(symbols, key, _symbols(element, "provides", needed.__contains__), url)
    return packages, symbols


def _package(package: ET.Element, url: str) -> tuple[str, str, str]:
    name = (package.findtext(f"{COMMON_NS}name") or "").strip()
    arch = (package.findtext(f"{COMMON_NS}arch") or "").strip()
    version = package.find(f"{COMMON_NS}version")
    if not name or not arch or version is None or not version.get("ver"):
        raise RpmIndexError(f"{url} lists a package without a name, arch or version")
    return name, arch, evr(version.get("epoch"), version.get("ver") or "", version.get("rel") or "")


def read_primary(
    fetch: Callable[[str], bytes],
    repomd: bytes,
    base: str,
    zstd: Callable[[bytes], bytes] = unzstd,
    symbols: SymbolQuery | None = None,
) -> PrimaryFile:
    """Download the primary index ``repomd.xml`` names and check its hashes.

    Args:
        fetch: ``url -> content``.
        repomd: ``repomd.xml``, its signature checked (:func:`read_repomd`).
        base: The repository's base URL.
        zstd: Decompresses zstd data (:func:`unzstd`).
        symbols: The kernel symbols to read (:attr:`PrimaryFile.symbols`).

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
    packages, found = _packages(xml, url, symbols)
    return PrimaryFile(url, primary.field, actual, packages, found)


def kernel_floor(
    symbols: Mapping[PackageKey, Mapping[str, str]], module: PackageKey, kernel: str
) -> str | None:
    """The oldest build of a kernel package from which on the module loads into every build.

    That build and every newer build of the kernel package (rpm's order) each
    provide every kernel symbol the module package build requires, at the
    value it requires (any value where it names none): a running kernel at or
    above it can load the module. An older build that provides them below
    one that does not is not counted.

    Args:
        symbols: :attr:`PrimaryFile.symbols` of the indexes that list the
            module and the kernel.
        module: The module package build ``(name, arch, version)``.
        kernel: The kernel package's name; only its builds of the module's
            architecture count.

    Returns:
        The kernel's version, None when the newest build does not provide
        them all (or there is no build).

    Raises:
        RpmIndexError: If the module build requires no kernel symbol the
            indexes list (it was not read, or it is not built for one kernel),
            or two builds of the kernel differ as text but not in rpm's order.
    """
    needs = symbols.get(module)
    if not needs:
        raise RpmIndexError(
            f"{module[0]} {module[2]} ({module[1]}) requires no kernel symbol in the indexes read"
        )
    builds = sorted(
        (
            (version, provides)
            for (name, arch, version), provides in symbols.items()
            if name == kernel and arch == module[1]
        ),
        key=lambda build: functools.cmp_to_key(compare_versions)(build[0]),
        reverse=True,
    )
    order = functools.cmp_to_key(compare_versions)
    for (newer, _), (older, _) in itertools.pairwise(builds):
        if newer != older and order(newer) == order(older):
            raise RpmIndexError(
                f"{kernel} ({module[1]}) is listed as {newer} and as {older}, the same version"
                " in rpm's order"
            )
    floor = None
    for version, provides in builds:
        if not all(s in provides and (not v or provides[s] == v) for s, v in needs.items()):
            break
        floor = version
    return floor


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
