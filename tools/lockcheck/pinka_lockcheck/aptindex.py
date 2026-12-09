"""Signed apt package indexes: the release file's signature, then the index's hash.

An apt repository publishes a release file (``InRelease``), signed with the
repository's key, which states the hash of every package index. A package
index read here is trusted only when the release file's signature verifies
with the given keyring alone (``gpgv``: a vendor's pinned key, or a
distribution's archive keyring) and the index has the hash the release file
states (SHA256, or SHA512 where a repository states only that). What is read
of the release file is the text gpgv verified (its output), never the file
as downloaded: gpgv accepts unsigned text before and after the signed block.
A release file whose ``Valid-Until`` has passed is refused: a mirror (or an
attacker) can serve an old, validly signed release file, and its date is
the only thing that says so. A release file that says ``Acquire-By-Hash``
(:func:`by_hash`) also serves each index under its hash
(``<directory>/by-hash/<field>/<digest>``), a name no update of the
repository gives to other content: the index is fetched there first, as apt
does, so that it is the index the release file names, whichever server of a
mirror pool in the middle of an update answers. When that copy cannot be
fetched (a server that does not have it yet), the index is fetched by its
name, as apt does too, and that one can still be of another generation. An
index whose hash differs is an error either way, never fetched again another
way. Two layouts: ``<uri>/dists/<suite>/InRelease``
with the indexes below ``<component>/binary-<arch>/``, and a flat
repository (suite ``/``) with ``<uri>/InRelease`` and the indexes next to
it, one index for every architecture unless its URI names one: an index
read for an architecture keeps only the packages of that architecture (or
``all``).

Network and ``gpgv`` are parameters, so the tests run without either.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import gzip
import hashlib
import lzma
import re
import shutil
import subprocess
import tempfile
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from pinka_lockcheck import net

# The index files a release file may list, in the order they are tried.
INDEX_FILES: tuple[tuple[str, Callable[[bytes], bytes]], ...] = (
    ("Packages.xz", lzma.decompress),
    ("Packages.gz", gzip.decompress),
    ("Packages", bytes),
)
# The hash fields of a release file, in the order they are preferred.
HASHES = (("SHA256", hashlib.sha256), ("SHA512", hashlib.sha512))
# The values of Acquire-By-Hash read as yes, without case: apt's StringToBool words and 1.
# (apt also reads an integer such as 01 or 0x1 as 1; here it is no: the index by its name.)
BY_HASH_YES = ("1", "yes", "true", "with", "on", "enable")


class AptIndexError(RuntimeError):
    """A release file or an index cannot be trusted or read; the message says why."""


def verify_signature(keyring: bytes, signed: bytes) -> str:
    """Check a clear-signed release file with ``gpgv`` and the given keyring alone.

    Args:
        keyring: The keyring's packets, binary (not armored).
        signed: The release file (``InRelease``).

    Returns:
        The signed text as gpgv verified it (its output): what lies outside
        the signed block, which gpgv ignores, is not in it.

    Raises:
        AptIndexError: If gpgv is missing, the signature does not verify or the
            signed text is not UTF-8.
    """
    command = shutil.which("gpgv")
    if command is None:
        raise AptIndexError("gpgv is not installed (Debian and Ubuntu package gpgv)")
    with tempfile.TemporaryDirectory() as tmp:
        ring = Path(tmp, "keyring.gpg")
        ring.write_bytes(keyring)
        done = subprocess.run(  # noqa: S603 - fixed arguments
            [command, "--keyring", str(ring), "--output", "-", "-"],
            input=signed,
            capture_output=True,
            check=False,
        )
    if done.returncode != 0:
        detail = done.stderr.decode(errors="replace").strip().splitlines()
        raise AptIndexError(f"the signature does not verify with the key: {' / '.join(detail)}")
    try:
        return done.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AptIndexError(f"the signed text is not UTF-8: {exc}") from exc


def field(paragraph: Mapping[str, str], name: str) -> str | None:
    """A field of a paragraph, its name compared without case, as apt does.

    Args:
        paragraph: A paragraph of :func:`paragraphs`.
        name: The field's name.

    Returns:
        The field's value, or None without it.
    """
    wanted = name.lower()
    for key, value in paragraph.items():
        if key.lower() == wanted:
            return value
    return None


def paragraphs(text: str) -> Iterable[dict[str, str]]:
    """The paragraphs of a Debian control file (a release file, a package index).

    Args:
        text: The file's text.

    Yields:
        One mapping per paragraph; a continued field's lines joined with newlines.

    Raises:
        AptIndexError: If a paragraph names a field twice, its names compared
            without case (dpkg refuses such a file; which value counts would
            be a guess).
    """
    for block in re.split(r"\n\s*\n", text):
        fields: dict[str, str] = {}
        names: set[str] = set()
        key = ""
        for line in block.splitlines():
            if line.startswith((" ", "\t")) and key:
                fields[key] += "\n" + line.strip()
            elif ":" in line:
                key, _, value = line.partition(":")
                key = key.rstrip()  # "Valid-Until :" names Valid-Until too
                if key.lower() in names:
                    raise AptIndexError(f"a paragraph names the field {key!r} twice")
                names.add(key.lower())
                fields[key] = value.strip()
        if fields:
            yield fields


def release_hash(release: str, path: str) -> tuple[str, str] | None:
    """The hash a release file states for one of its files.

    Args:
        release: The release file's signed text.
        path: The file's path relative to the release file.

    Returns:
        ``(field, hex digest)`` from the first hash field that names the file
        (SHA256 before SHA512), or None when none does.
    """
    head = next(iter(paragraphs(release)), {})
    for name, _ in HASHES:
        for line in head.get(name, "").splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[2] == path:  # noqa: PLR2004 - hash size path
                return name, parts[0]
    return None


def by_hash(release: str) -> bool:
    """Whether a release file says its indexes are also served by their hash.

    Args:
        release: The release file's signed text.

    Returns:
        True when its ``Acquire-By-Hash`` (the name compared without case) is
        one of :data:`BY_HASH_YES`.
    """
    value = field(next(iter(paragraphs(release)), {}), "Acquire-By-Hash")
    return value is not None and value.lower() in BY_HASH_YES


@dataclass(frozen=True)
class Index:
    """One package index, read through its signed release file.

    Attributes:
        url: The index's URL by its name, also when it was fetched by its hash.
        versions: ``{package: {version, ...}}``, every version the index lists.
    """

    url: str
    versions: dict[str, set[str]]


@dataclass(frozen=True)
class Repository:
    """Where a release file is and where its indexes are, relative to it.

    Attributes:
        base: The directory of the release file (``.../dists/<suite>``, or the
            flat repository's URI).
        prefix: The indexes' directory below ``base`` (``main/binary-amd64/``,
            or empty in a flat repository).
        component: The component the release file must name, or empty.
    """

    base: str
    prefix: str
    component: str = ""

    @classmethod
    def of(cls, uri: str, suite: str, component: str, apt_arch: str) -> Repository:
        """The repository of a ``uri``/``suite``/``component`` line, for one architecture."""
        uri = uri.rstrip("/")
        if suite == "/":
            return cls(uri, "")
        return cls(f"{uri}/dists/{suite}", f"{component}/binary-{apt_arch}/", component)


def utc_now() -> dt.datetime:
    """The current time, aware (UTC)."""
    return dt.datetime.now(dt.UTC)


def valid_until_problem(release: str, now: dt.datetime) -> str | None:
    """Why a release file is out of date, from its ``Valid-Until`` field.

    Args:
        release: The release file's signed text.
        now: The current time (aware).

    Returns:
        None when the release file has no ``Valid-Until`` or it lies ahead;
        otherwise what is wrong, naming the date (or the field named twice).
    """
    try:
        head = next(iter(paragraphs(release)), {})
    except AptIndexError as exc:
        return str(exc)
    value = field(head, "Valid-Until")
    if value is None:
        return None
    try:
        until = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return f"Valid-Until {value!r} is not a date (refused: its age cannot be checked)"
    if until.tzinfo is None:
        until = until.replace(tzinfo=dt.UTC)
    if until <= now:
        return (
            f"Valid-Until {value} has passed: a stale release file (a mirror out of date,"
            " or an old one served again)"
        )
    return None


def read_release(
    fetch: Callable[[str], bytes],
    verify: Callable[[bytes, bytes], str],
    keyring: bytes,
    base: str,
    now: Callable[[], dt.datetime] = utc_now,
) -> str:
    """Download a release file and check its signature and its ``Valid-Until``.

    Args:
        fetch: ``url -> content``.
        verify: ``(keyring, signed) -> signed text`` (:func:`verify_signature`),
            raising on a bad signature.
        keyring: The keyring to check it with, binary.
        base: The release file's directory.
        now: The current time (aware), for ``Valid-Until``.

    Returns:
        The release file's text as the signature check verified it.

    Raises:
        AptIndexError: If the signature does not verify, or ``Valid-Until``
            has passed or is not a date.
    """
    url = f"{base}/InRelease"
    signed = fetch(url)
    try:
        text = verify(keyring, signed)
    except AptIndexError as exc:
        raise AptIndexError(f"{url}: {exc}") from exc
    problem = valid_until_problem(text, now())
    if problem:
        raise AptIndexError(f"{url}: {problem}")
    return text


@dataclass(frozen=True)
class IndexFile:
    """One package index as read, its hash checked against the release file.

    Attributes:
        url: The index's URL by its name, also when it was fetched by its hash.
        field: The release file's hash field it was checked with (``SHA256``).
        digest: Its hash.
        packages: Its paragraphs, one per package version.
    """

    url: str
    field: str
    digest: str
    packages: list[dict[str, str]]


def _is_digest(field: str, value: str) -> bool:
    """Whether a stated hash is a digest of its field: lowercase hex of the field's length."""
    size = dict(HASHES)[field]().digest_size * 2
    return len(value) == size and all(c in "0123456789abcdef" for c in value)


def read_packages(fetch: Callable[[str], bytes], release: str, repository: Repository) -> IndexFile:
    """Download a package index and check it against its signed release file.

    When the release file says ``Acquire-By-Hash`` (:func:`by_hash`), the
    index is fetched by its hash first, with the hash field it is checked
    with, and by its name only when that copy cannot be fetched. A stated
    hash that is not the field's lowercase hex digest is never put into a
    URL: the index is then fetched by its name, and its hash cannot match.

    Args:
        fetch: ``url -> content``.
        release: The release file's signed text (:func:`read_release`).
        repository: Where the index is.

    Returns:
        The index with its paragraphs.

    Raises:
        AptIndexError: If the release file does not name the component or the
            index, the index's hash differs from the one it states (fetched by
            its hash or by its name), or the index cannot be decompressed or
            decoded.
        net.FetchError: If the index cannot be fetched by its name (and, where
            its copy by hash was tried first, that copy could not be either,
            which the message then names).
    """
    head = next(iter(paragraphs(release)), {})
    component = repository.component
    if component and component not in head.get("Components", "").split():
        raise AptIndexError(f"{repository.base}/InRelease names no component {component!r}")
    hashed = by_hash(release)
    for name, opener in INDEX_FILES:
        path = f"{repository.prefix}{name}"
        stated = release_hash(release, path)
        if stated is None:
            continue
        field, expected = stated
        url = f"{repository.base}/{path}"
        data: bytes | None = None
        source, missed = url, ""
        if hashed and _is_digest(field, expected):
            copy = f"{repository.base}/{repository.prefix}by-hash/{field}/{expected}"
            try:
                data, source = fetch(copy), f"{url} (its copy by hash {copy})"
            except net.FetchError as exc:
                missed = f" (its copy by hash cannot be fetched: {exc})"
        if data is None:
            try:
                data = fetch(url)
            except net.FetchError as exc:
                if not missed:
                    raise
                raise net.FetchError(f"{exc}{missed}", transient=exc.transient) from exc
        actual = dict(HASHES)[field](data).hexdigest()
        if actual != expected:
            raise AptIndexError(f"{source} has {field} {actual}, InRelease says {expected}{missed}")
        try:
            text = opener(data).decode("utf-8")
        except (OSError, EOFError, lzma.LZMAError, zlib.error, UnicodeDecodeError) as exc:
            raise AptIndexError(f"{source} cannot be read: {exc}") from exc
        try:
            return IndexFile(url, field, actual, list(paragraphs(text)))
        except AptIndexError as exc:
            raise AptIndexError(f"{source}: {exc}") from exc
    raise AptIndexError(
        f"{repository.base}/InRelease lists no package index in {repository.prefix or './'}"
    )


def of_arch(packages: Iterable[dict[str, str]], apt_arch: str) -> list[dict[str, str]]:
    """The paragraphs of an index that install on one architecture.

    A flat repository's one index lists every architecture's packages; a
    paragraph of another architecture is not installable here.

    Args:
        packages: An index's paragraphs.
        apt_arch: The architecture (``amd64``, ``arm64``).

    Returns:
        Those whose ``Architecture`` is ``apt_arch`` or ``all`` (a paragraph
        without the field, which an index never has, is kept).
    """
    kept = []
    for paragraph in packages:
        arch = field(paragraph, "Architecture")
        if arch is None or arch in (apt_arch, "all"):
            kept.append(paragraph)
    return kept


def read_index(
    fetch: Callable[[str], bytes], release: str, repository: Repository, apt_arch: str = ""
) -> Index:
    """The packages and versions of a package index (:func:`read_packages`).

    Args:
        fetch: ``url -> content``.
        release: The release file's signed text (:func:`read_release`).
        repository: Where the index is.
        apt_arch: Only this architecture's packages (:func:`of_arch`); every
            package when empty.

    Returns:
        The index's packages and versions.

    Raises:
        AptIndexError: As :func:`read_packages`.
    """
    index = read_packages(fetch, release, repository)
    listed = of_arch(index.packages, apt_arch) if apt_arch else index.packages
    versions: dict[str, set[str]] = {}
    for paragraph in listed:
        versions.setdefault(paragraph.get("Package", ""), set()).add(paragraph.get("Version", ""))
    return Index(index.url, versions)
