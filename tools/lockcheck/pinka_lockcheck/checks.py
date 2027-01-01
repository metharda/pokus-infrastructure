"""Checks of ``versions.lock.yml`` (``make lock-check``).

* ``schema_findings``: structure (``tools/lockcheck/schema/versions-lock.schema.json``).
* ``marker_findings``: every remaining ``TODO(verify)`` or ``<verify>`` marker.
* ``collection_findings``: every locked collection has exactly one pinned
  artifact (``ansible_collections.artifacts``), transitive dependencies
  included, and no artifact pins a collection that is not locked.
* ``container_findings``: every image digest resolves in its registry; a tag
  that has moved to another digest is a warning (only the digest is used).
* ``binary_findings``: every binary asset downloads and has the pinned sha256.
* ``galaxy_findings``: every collection's artifact on Galaxy has the pinned
  sha256; Galaxy not answering is a warning, because nothing installs from
  there.
* ``key_findings``: every repository key URL serves a key whose primary
  fingerprint is the pinned one.
* ``base_image_findings``: the root file system of every base image of the
  golden images downloads with its pinned sha256 and size, and makes the
  pinned fingerprint with the metadata the images role writes.
* ``gpu_coverage_findings``: every verified open NVIDIA driver pin has its
  release's GPU list (``nvidia_driver_gpus``), without which no driver would
  be installed automatically.
* ``gpu_list_findings``: every pinned GPU list's package downloads with its
  sha256, and the list recomputed from it equals the pinned one; a package
  that has left the archive is a warning (the pin stays valid by its sha256).
* ``package_findings``: every package version of an apt or rpm release is
  still in the index apt, dnf or zypper installs it from
  (:mod:`pinka_lockcheck.aptindex`, :mod:`pinka_lockcheck.rpmindex`); one
  that has left it is an error, since the package manager cannot install it.

Network functions are parameters, so the tests run without a network.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import os
import platform
import re
import tarfile
import tempfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

import jsonschema
import yaml

from pinka_lockcheck import aptindex, baseimage, net, nvidia_gpus, openpgp, retry, rpmindex

MARKER = "TODO(verify)"
MARKER_RE = re.compile(r"TODO\(verify\)|<verify>")
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schema" / "versions-lock.schema.json"
ERROR = "error"
WARNING = "warning"

Resolver = Callable[[str, str], str | None]
Hasher = Callable[[str], str]
Fetcher = Callable[[str], bytes]
Downloader = Callable[[str, BinaryIO], str]
# platform.machine() names of the lock's architectures.
MACHINES = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}


@dataclass(frozen=True)
class Finding:
    """One problem found in the lock file.

    Attributes:
        severity: ``error`` or ``warning``.
        where: Dotted path of the value, or ``line N`` for markers.
        message: What is wrong.
    """

    severity: str
    where: str
    message: str

    def __str__(self) -> str:
        """Render as ``severity: where: message``."""
        return f"{self.severity}: {self.where}: {self.message}"


def _jsonable(value: Any) -> Any:  # noqa: ANN401 - YAML value
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def load(path: Path) -> dict[str, Any]:
    """Read the lock file with dates as ISO strings.

    Args:
        path: Path of ``versions.lock.yml``.

    Returns:
        The document.

    Raises:
        ValueError: If it is not a mapping.
    """
    data = _jsonable(yaml.safe_load(path.read_text(encoding="utf-8")))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: not a mapping")
    return data


def end_anchored(pattern: str) -> str:
    r"""A schema pattern for Python's ``re`` with JSON Schema's ``$``.

    JSON Schema reads a pattern as ECMA 262 does, where ``$`` (without the
    multiline flag) matches only at the end of the value; Python's ``$`` also
    matches before a final newline, so ``^[a-z]+$`` would accept ``"ab\n"``.
    Each ``$`` outside a character class becomes ``\Z``.

    Args:
        pattern: The schema's pattern.

    Returns:
        The pattern for ``re.search``.
    """
    out: list[str] = []
    i = 0
    in_class = False
    while i < len(pattern):
        char = pattern[i]
        if char == "\\" and i + 1 < len(pattern):
            out.append(pattern[i : i + 2])
            i += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
            out.append(char)
            i += 1
            # A "]" first in the class (after an optional "^") is a literal.
            if pattern[i : i + 1] == "^":
                out.append("^")
                i += 1
            if pattern[i : i + 1] == "]":
                out.append("]")
                i += 1
            continue
        elif char == "$":
            out.append(r"\Z")
            i += 1
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _pattern(
    validator: Any,  # noqa: ANN401 - jsonschema's validator; its protocol has no descend
    pattern: str,
    instance: object,
    schema: Mapping[str, Any],
) -> Iterator[jsonschema.ValidationError]:
    if isinstance(instance, str) and not re.search(end_anchored(pattern), instance):
        yield jsonschema.ValidationError(f"{instance!r} does not match {pattern!r}")


def _pattern_properties(
    validator: Any,  # noqa: ANN401 - jsonschema's validator; its protocol has no descend
    patterns: Mapping[str, Any],
    instance: object,
    schema: Mapping[str, Any],
) -> Iterator[jsonschema.ValidationError]:
    if not isinstance(instance, Mapping):
        return
    for pattern, subschema in patterns.items():
        for key, value in instance.items():
            if re.search(end_anchored(pattern), key):
                yield from validator.descend(value, subschema, path=key, schema_path=pattern)


def _additional_properties(
    validator: Any,  # noqa: ANN401 - jsonschema's validator; its protocol has no descend
    additional: object,
    instance: object,
    schema: Mapping[str, Any],
) -> Iterator[jsonschema.ValidationError]:
    if not isinstance(instance, Mapping):
        return
    properties = schema.get("properties", {})
    patterns = [end_anchored(p) for p in schema.get("patternProperties", {})]
    extras = {
        key
        for key in instance
        if key not in properties and not any(re.search(p, key) for p in patterns)
    }
    if isinstance(additional, Mapping):
        for extra in extras:
            yield from validator.descend(instance[extra], additional, path=extra)
    elif not additional and extras:
        # jsonschema's own messages, with the patterns as the schema writes them.
        if "patternProperties" in schema:
            verb = "does" if len(extras) == 1 else "do"
            joined = ", ".join(repr(each) for each in sorted(extras))
            regexes = ", ".join(repr(each) for each in sorted(schema["patternProperties"]))
            yield jsonschema.ValidationError(
                f"{joined} {verb} not match any of the regexes: {regexes}"
            )
        else:
            listed = sorted(extras, key=str)
            verb = "was" if len(listed) == 1 else "were"
            names = ", ".join(repr(each) for each in listed)
            yield jsonschema.ValidationError(
                f"Additional properties are not allowed ({names} {verb} unexpected)"
            )


# Draft 2020-12 with JSON Schema's "$" in pattern, patternProperties and
# additionalProperties (end_anchored).
Validator = jsonschema.validators.extend(  # type: ignore[no-untyped-call]
    jsonschema.Draft202012Validator,
    {
        "pattern": _pattern,
        "patternProperties": _pattern_properties,
        "additionalProperties": _additional_properties,
    },
)


def schema_findings(doc: Mapping[str, Any], schema_path: Path = SCHEMA_PATH) -> list[Finding]:
    """Validate the document against the JSON Schema.

    Args:
        doc: Lock document.
        schema_path: Schema file.

    Returns:
        One error per violation.
    """
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Validator(schema)
    return [
        Finding(ERROR, ".".join(str(p) for p in e.absolute_path) or "(root)", e.message)
        for e in sorted(validator.iter_errors(doc), key=lambda e: list(map(str, e.absolute_path)))
    ]


def marker_findings(text: str) -> list[Finding]:
    """Report every unverified marker.

    Args:
        text: Lock file text.

    Returns:
        One error per line with a marker.
    """
    return [
        Finding(ERROR, f"line {n}", f"unverified value: {line.strip()}")
        for n, line in enumerate(text.splitlines(), start=1)
        if MARKER_RE.search(line)
    ]


def collection_findings(doc: Mapping[str, Any]) -> list[Finding]:
    """Every locked collection has one pinned artifact, and every artifact a locked version.

    Args:
        doc: Lock document.

    Returns:
        One error per collection without an artifact and per artifact without
        a locked collection.
    """
    section = mapping(doc.get("ansible_collections"))
    locked = set(mapping(section.get("collections")))
    pinned = set(mapping(section.get("artifacts")))
    return [
        Finding(
            ERROR, f"ansible_collections.artifacts.{name}", "a locked collection has no artifact"
        )
        for name in sorted(locked - pinned)
    ] + [
        Finding(
            ERROR, f"ansible_collections.artifacts.{name}", "an artifact of a collection not locked"
        )
        for name in sorted(pinned - locked)
    ]


def mapping(value: Any) -> Mapping[str, Any]:  # noqa: ANN401 - YAML values
    """A section of the lock, empty when it is no mapping (the schema reports that)."""
    return value if isinstance(value, Mapping) else {}


def _verified(*values: Any) -> bool:  # noqa: ANN401 - YAML values
    return all(isinstance(v, str) and not MARKER_RE.search(v) for v in values)


def container_findings(
    doc: Mapping[str, Any], resolve: Resolver = net.manifest_digest
) -> list[Finding]:
    """Check that every pinned image digest exists.

    Args:
        doc: Lock document.
        resolve: ``(image, tag_or_digest) -> digest or None``.

    Returns:
        Errors for missing digests, warnings for moved tags.
    """
    findings: list[Finding] = []
    pinned = [
        (f"containers.{group}.{name}", entry)
        for group in ("images", "target_images", "ci_images")
        for name, entry in doc["containers"].get(group, {}).items()
    ]
    for where, entry in pinned:
        image, tag, digest = entry["image"], entry["tag"], entry["digest"]
        if not _verified(tag, digest):
            continue
        try:
            found = resolve(image, digest)
            if found is None:
                findings.append(Finding(ERROR, where, f"{image}@{digest} does not exist"))
                continue
            if found != digest:
                findings.append(Finding(ERROR, where, f"{image}@{digest} resolves to {found}"))
                continue
            current = resolve(image, tag)
        except net.FetchError as exc:
            findings.append(Finding(ERROR, where, f"registry request failed: {exc}"))
            continue
        if current != digest:
            findings.append(
                Finding(
                    WARNING, where, f"tag {tag} now points to {current}; the pin stays {digest}"
                )
            )
    return findings


def size_findings(
    doc: Mapping[str, Any], sizes: Callable[[str, str], dict[str, int]] = net.image_sizes
) -> list[Finding]:
    """Check every lab image's recorded compressed sizes against its manifests.

    Args:
        doc: Lock document.
        sizes: ``(image, digest) -> {platform: bytes}``.

    Returns:
        Errors for a size that differs from the registry or a platform without one.
    """
    findings: list[Finding] = []
    for name, entry in doc["containers"]["images"].items():
        where = f"containers.images.{name}.sizes"
        if not _verified(entry["digest"]):
            continue
        try:
            found = sizes(entry["image"], entry["digest"])
        except net.FetchError as exc:
            findings.append(Finding(ERROR, where, f"registry request failed: {exc}"))
            continue
        recorded = dict(entry.get("sizes") or {})
        for target in entry["platforms"]:
            if target not in found:
                findings.append(Finding(ERROR, where, f"the index has no {target} image"))
            elif recorded.get(target) != found[target]:
                findings.append(
                    Finding(
                        ERROR,
                        where,
                        f"{target}: recorded {recorded.get(target)}, "
                        f"the manifest says {found[target]}",
                    )
                )
    return findings


def _binary_assets(doc: Mapping[str, Any]) -> Iterator[tuple[str, str, str]]:
    for name, entry in doc["binaries"].items():
        for arch, asset in entry["assets"].items():
            yield f"binaries.{name}.assets.{arch}", asset["url"], asset["sha256"]


def galaxy_findings(
    doc: Mapping[str, Any],
    hasher: Hasher = net.sha256_of_url,
    policy: retry.Policy = retry.DEFAULT,
) -> list[Finding]:
    """Download every collection's artifact from Galaxy and compare its sha256.

    Nothing installs these downloads: the repository has its own copy of each
    artifact (``bundle.collection_problems`` checks it). So Galaxy not
    answering, after another attempt for each transport error
    (:mod:`pinka_lockcheck.retry`), is a warning. Another sha256 is an error,
    never retried, and so is any other failed download.

    Args:
        doc: Lock document.
        hasher: ``url -> sha256``.
        policy: How often to try an artifact.

    Returns:
        One finding per artifact that Galaxy does not serve as pinned.
    """
    findings: list[Finding] = []
    for name, entry in mapping(mapping(doc.get("ansible_collections")).get("artifacts")).items():
        asset = mapping(entry)
        where, url = f"ansible_collections.artifacts.{name}", asset.get("url")
        if not isinstance(url, str) or not _verified(url, asset.get("sha256")):
            continue
        try:
            actual = policy.run(functools.partial(hasher, url), f"download {url}")
        except net.FetchError as exc:
            if exc.transient:
                text = f"Galaxy does not answer, so its artifact was not compared: {exc}"
                findings.append(Finding(WARNING, where, text))
            else:
                findings.append(Finding(ERROR, where, f"download failed: {exc}"))
            continue
        if actual != asset["sha256"]:
            findings.append(
                Finding(ERROR, where, f"sha256 is {actual} on Galaxy, pinned {asset['sha256']}")
            )
    return findings


def binary_findings(doc: Mapping[str, Any], hasher: Hasher = net.sha256_of_url) -> list[Finding]:
    """Download every binary asset and compare its sha256.

    Args:
        doc: Lock document.
        hasher: ``url -> sha256``.

    Returns:
        One error per unreachable or mismatching asset.
    """
    findings: list[Finding] = []
    for where, url, sha256 in _binary_assets(doc):
        if not _verified(url, sha256):
            continue
        try:
            actual = hasher(url)
        except net.FetchError as exc:
            findings.append(Finding(ERROR, where, f"download failed: {exc}"))
            continue
        if actual != sha256:
            findings.append(Finding(ERROR, where, f"sha256 is {actual}, pinned {sha256}"))
    return findings


class FetchRefusedError(RuntimeError):
    """A pinned binary cannot be fetched (unknown, unverified, unsupported or mismatching)."""


def _archive_member(archive: Path, member: str, where: str) -> bytes:
    """The one regular file named ``member`` in a verified tar.gz archive."""
    with tarfile.open(archive, "r:gz") as tar:
        named = [m for m in tar.getmembers() if PurePosixPath(m.name).name == member]
        files = [m for m in named if m.isfile()]
        if len(named) != 1 or len(files) != 1:
            kinds = ", ".join(
                sorted({"file" if m.isfile() else "link or directory" for m in named})
            )
            raise FetchRefusedError(
                f"{where}: the archive has {len(named)} member(s) named {member!r}"
                + (f" ({kinds})" if named else "")
                + ", not exactly one regular file"
            )
        handle = tar.extractfile(files[0])
        if handle is None:  # pragma: no cover - isfile() members always have content
            raise FetchRefusedError(f"{where}: cannot read {member!r}")
        with handle:
            return handle.read()


def fetch_binary(
    doc: Mapping[str, Any],
    name: str,
    dest: Path,
    *,
    member: str | None = None,
    machine: str | None = None,
    downloader: Downloader = net.sha256_of_url,
) -> str:
    """Download a pinned binary, verify its sha256 and install it.

    A ``binary`` entry is the executable itself; from a ``tar.gz`` entry the
    one regular file named ``member`` is installed (uv, for one). The
    download is written next to ``dest`` and the executable is renamed into
    place only after the checksum matched, so ``dest`` never holds unverified
    content.

    Args:
        doc: Lock document.
        name: Entry under ``binaries`` with ``format: binary`` or ``tar.gz``.
        dest: Path of the executable to write.
        member: For a ``tar.gz`` entry: the file name of the executable in the
            archive (required).
        machine: ``platform.machine()`` value; the running machine by default.
        downloader: ``(url, file) -> sha256`` that writes the content to ``file``.

    Returns:
        The verified sha256 (of the download).

    Raises:
        FetchRefusedError: If the entry is unknown, unverified, of another
            format, has no asset for the machine, or the checksum differs; for
            an archive, if no member is named or the archive does not hold
            exactly one regular file of that name.
    """
    entry = doc["binaries"].get(name)
    if entry is None:
        raise FetchRefusedError(f"no binary {name!r} in the lock")
    if entry["format"] not in ("binary", "tar.gz"):
        raise FetchRefusedError(
            f"binaries.{name} is {entry['format']}, not a single binary or a tar.gz archive"
        )
    if entry["format"] == "tar.gz" and not member:
        raise FetchRefusedError(f"binaries.{name} is a tar.gz archive: name its executable")
    arch = MACHINES.get(machine or platform.machine())
    asset = entry["assets"].get(arch or "")
    if asset is None:
        raise FetchRefusedError(f"binaries.{name} has no asset for {machine or platform.machine()}")
    if not _verified(asset["url"], asset["sha256"]):
        raise FetchRefusedError(f"binaries.{name}.assets.{arch} is not verified")
    where = f"binaries.{name}.assets.{arch}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
    temp = Path(temp_name)
    download = temp.with_name(temp.name + ".download")
    try:
        with os.fdopen(handle, "wb") as out:
            if entry["format"] == "binary":
                actual = downloader(asset["url"], out)
            else:
                with download.open("wb") as archive:
                    actual = downloader(asset["url"], archive)
        if actual != asset["sha256"]:
            raise FetchRefusedError(f"{where}: sha256 is {actual}, pinned {asset['sha256']}")
        if entry["format"] == "tar.gz":
            temp.write_bytes(_archive_member(download, str(member), where))
        temp.chmod(0o755)
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)
        download.unlink(missing_ok=True)
    return actual


def key_findings(doc: Mapping[str, Any], fetch: Fetcher = net.download) -> list[Finding]:
    """Download every repository key and compare its primary fingerprint.

    Args:
        doc: Lock document.
        fetch: ``url -> content``.

    Returns:
        One error per unreachable, unparsable or mismatching key.
    """
    findings: list[Finding] = []
    for name, entry in doc["repository_keys"]["keys"].items():
        where = f"repository_keys.keys.{name}"
        wanted = entry["fingerprint"]
        for url in entry["urls"]:
            if not _verified(url, wanted):
                continue
            try:
                found = openpgp.primary_fingerprints(fetch(url))
            except net.FetchError as exc:
                findings.append(Finding(ERROR, where, f"download failed: {exc}"))
                continue
            except openpgp.OpenPGPError as exc:
                findings.append(Finding(ERROR, where, f"{url}: {exc}"))
                continue
            if found != [wanted]:
                findings.append(
                    Finding(
                        ERROR,
                        where,
                        f"{url} has primary key(s) {', '.join(found)}, pinned {wanted}",
                    )
                )
    return findings


def base_image_findings(
    doc: Mapping[str, Any], stream: baseimage.Stream = net.sha256_of_url
) -> list[Finding]:
    """Download the root file system of every pinned base image and check its pin.

    A lab without its own export of the base cannot build a golden image when
    the file is gone, so that is an error, like a download that differs.

    Args:
        doc: Lock document.
        stream: Downloads a file, also into a sink, and returns its sha256.

    Returns:
        One error per architecture whose root file system or fingerprint is
        missing, cannot be downloaded or differs from its pin; none for one whose
        fingerprint is a TODO(verify) marker.
    """
    findings: list[Finding] = []
    for name, entry in doc["incus_base_images"]["images"].items():
        for arch in sorted(set(entry["fingerprints"]) | set(entry["rootfs"])):
            where = f"incus_base_images.images.{name}.{arch}"
            root, fingerprint = entry["rootfs"].get(arch), entry["fingerprints"].get(arch)
            if root is None or fingerprint is None:
                findings.append(Finding(ERROR, where, "no root file system or no fingerprint"))
                continue
            if not _verified(fingerprint):
                continue  # a TODO(verify) marker, which the marker check counts
            try:
                found = baseimage.measure(
                    root["url"], baseimage.describe(name, entry, arch), stream
                )
            except (net.FetchError, ValueError) as exc:
                findings.append(Finding(ERROR, where, f"download failed: {exc}"))
                continue
            pinned = (
                ("sha256", found.sha256, root["sha256"]),
                ("size", found.size, root["size"]),
                ("fingerprint", found.fingerprint, fingerprint),
            )
            findings += [
                Finding(ERROR, where, f"{what} is {actual}, pinned {pin}")
                for what, actual, pin in pinned
                if actual != pin
            ]
    return findings


def gpu_coverage_findings(doc: Mapping[str, Any]) -> list[Finding]:
    """Every verified NVIDIA driver pin has the GPU list of its release.

    The play installs a driver automatically only when the upstream version of
    one of the release's pinned packages has a GPU list and that list names
    the GPU (``pinka_driver_supports_gpu``); a verified pin without a list
    would never install anything, whatever the package names.

    Args:
        doc: Lock document.

    Returns:
        One error per verified driver pin none of whose versions has a list.
    """
    releases = (doc.get("nvidia_driver_gpus") or {}).get("releases") or {}
    pins = (doc.get("packages") or {}).get("nvidia_driver") or {}
    findings: list[Finding] = []
    for release, packages in pins.items():
        if not isinstance(packages, Mapping) or not _verified(*packages.values()):
            continue
        upstream = sorted(
            {
                nvidia_gpus.driver_release(str(v))
                for name, v in packages.items()
                if name not in nvidia_gpus.DRIVER_INDEPENDENT_PACKAGES
            }
        )
        if not any(version in releases for version in upstream):
            findings.append(
                Finding(
                    ERROR,
                    f"packages.nvidia_driver.{release}",
                    f"no GPU list for {', '.join(upstream)} in nvidia_driver_gpus.releases;"
                    " pin it with make lock-pins",
                )
            )
    return findings


def gpu_list_findings(
    doc: Mapping[str, Any],
    fetch: Fetcher = net.download,
    extract: Callable[[bytes, str], bytes] = nvidia_gpus.extract_member,
) -> list[Finding]:
    """Download every pinned GPU list's package again and recompute the list.

    Args:
        doc: Lock document.
        fetch: ``url -> content``.
        extract: Reads a file out of a Debian package.

    Returns:
        Errors for a changed package or list, warnings for a package that has
        left the archive.
    """
    findings: list[Finding] = []
    for version, entry in doc["nvidia_driver_gpus"]["releases"].items():
        where = f"nvidia_driver_gpus.releases.{version}"
        try:
            problems = nvidia_gpus.verify_entry(str(version), entry, fetch, extract)
        except net.FetchError as exc:
            findings.append(
                Finding(
                    WARNING,
                    where,
                    f"{entry['source']} cannot be read ({exc}); the pin stays valid by its "
                    "sha256, renew it with make lock-pins when the driver pin changes",
                )
            )
            continue
        findings += [Finding(ERROR, where, problem) for problem in problems]
    return findings


# --- package pins in their indexes ---------------------------------------------------------------

# The lock's architectures and their apt names. A package's one version holds
# for every architecture, so it is looked up in the indexes of each; a version
# per architecture in the indexes of its architecture.
APT_ARCHES = {"x86_64": "amd64", "aarch64": "arm64"}


@dataclass(frozen=True)
class DistroArchive:
    """A distribution's own archive, for a component that comes from the distribution.

    Attributes:
        uris: The archive's URI for each apt architecture it serves.
        suites: The suites searched, in order (``{codename}`` is replaced).
        components: The components searched in each suite, in order.
        keyring: The archive's keyring on the machine (binary).
    """

    uris: Mapping[str, str]
    suites: tuple[str, ...]
    components: tuple[str, ...]
    keyring: str


DISTRO_ARCHIVES = {
    # Ubuntu serves amd64 from its archive and arm64 from its ports archive,
    # both signed with the archive key (read on 2026-11-28: the ports
    # archive's release files list binary-arm64 indexes and serve them; the
    # main archive's list them but do not serve them).
    "ubuntu": DistroArchive(
        {
            "amd64": "https://archive.ubuntu.com/ubuntu",
            "arm64": "https://ports.ubuntu.com/ubuntu-ports",
        },
        ("{codename}-updates", "{codename}-security", "{codename}"),
        ("main", "restricted", "universe", "multiverse"),
        "/usr/share/keyrings/ubuntu-archive-keyring.gpg",
    ),
}


def apt_codenames(platform_facts_vars: Mapping[str, Any]) -> dict[str, str]:
    """The lock's apt release keys and their codenames (``ubuntu-24.04`` -> ``noble``).

    Args:
        platform_facts_vars: ``ansible/roles/platform_facts/vars/debian.yml``.

    Returns:
        Release key -> codename.
    """
    table = platform_facts_vars["platform_facts_family"]["codenames"]
    return {f"{v['distro']}-{v['version']}": str(name) for name, v in table.items()}


def rpm_release(release: str) -> tuple[str, dict[str, str]] | None:
    """The source group and URL placeholder values of an rpm release key of the lock.

    Args:
        release: A release key (``fedora-43``, ``el-9``, ``opensuse-leap-15.6``).

    Returns:
        The source group of ``ansible/component-sources.yml`` and the values of
        ``{major}`` and ``{opensuse_release}`` (``leap/<version>`` on
        openSUSE Leap, empty elsewhere), as the play fills them in; None for
        a release key that is not of an rpm release.
    """
    if release.startswith("opensuse-leap-"):
        version = release.removeprefix("opensuse-leap-")
        return "opensuse", {"major": version.split(".")[0], "opensuse_release": f"leap/{version}"}
    group, _, version = release.partition("-")
    groups = {"fedora": "fedora", "el": "rhel_like"}
    if group in groups and version.isdigit():
        return groups[group], {"major": version, "opensuse_release": ""}
    return None


# NVIDIA's CUDA repositories name the 64-bit Arm server architecture sbsa
# (cuda-rhel<major>.repo: .../rhel<major>/sbsa); the pkg role's
# pkg_cuda_arches is the same table.
CUDA_ARCHES = {"x86_64": "x86_64", "aarch64": "sbsa"}

OPENSUSE = "https://download.opensuse.org"
# The one metalink service whose stated hashes stand in for a signature of
# repomd.xml (Fedora's and EPEL's repositories, which sign only packages).
METALINK_SERVICE = "https://mirrors.fedoraproject.org/metalink?"
FEDORA_METALINK = METALINK_SERVICE + "repo={repo}&arch={arch}"

# The default repositories of each openSUSE Leap release the lock pins, by the
# key that signs each one's repomd.xml (repository_keys.keys), updates first
# (read on 2026-12-09: Leap 15.6 enables these four by default
# (openSUSE-repos-Leap), update/leap/15.6/sle signed by SUSE's key and
# update/leap/15.6/backports by openSUSE Backports'; Leap 16.0 has one
# repository, which holds its updates too; update/leap/16.0 does not exist).
OPENSUSE_REPOSITORIES: dict[str, tuple[tuple[str, str], ...]] = {
    "15.6": (
        ("update/leap/15.6/sle", "suse"),
        ("update/leap/15.6/backports", "opensuse-backports"),
        ("update/leap/15.6/oss", "opensuse"),
        ("distribution/leap/15.6/repo/oss", "opensuse"),
    ),
    "16.0": (("distribution/leap/16.0/repo/oss", "opensuse"),),
}


@dataclass(frozen=True)
class RpmRepository:
    """An rpm repository the lock tools read, for one architecture.

    Attributes:
        name: What the messages call it (a ``component-sources.yml``
            repository, or the distribution's).
        base: Its base URL (where ``repodata/`` is), for a signed repository.
        key: The ``repository_keys.keys`` entry whose key must sign its
            ``repomd.xml``; empty for a metalink repository.
        metalink: Fedora's metalink for it, for a repository without a
            signature (:func:`pinka_lockcheck.rpmindex.read_metalink_repomd`).
        include: The only packages dnf takes from it (``includepkgs``);
            empty for every package.
    """

    name: str
    base: str = ""
    key: str = ""
    metalink: str = ""
    include: tuple[str, ...] = ()

    def packages_of(self, packages: Mapping[str, set[str]]) -> dict[str, set[str]]:
        """Of an index's ``{name: versions}``, those dnf takes from this repository."""
        return {n: v for n, v in packages.items() if not self.include or n in self.include}


def rpm_values(release: str, arch: str) -> dict[str, str]:
    """The placeholder values of an rpm release's repository URLs and key names, per architecture.

    Args:
        release: An rpm release key (:func:`rpm_release`).
        arch: ``x86_64`` or ``aarch64``.

    Raises:
        ValueError: For a release key that is not of an rpm release.
    """
    rpm = rpm_release(release)
    if rpm is None:
        raise ValueError(f"{release} is not an rpm release key")
    return {**rpm[1], "cuda_arch": CUDA_ARCHES.get(arch, arch)}


def vendor_rpm_repository(
    name: str, repo: Mapping[str, Any], release: str, arch: str
) -> RpmRepository:
    """A ``component-sources.yml`` rpm repository for one release and architecture.

    ``{major}``, ``{opensuse_release}`` and ``{cuda_arch}`` are filled in its
    ``baseurl`` or ``metalink`` and its ``key`` name, ``$basearch`` with the
    architecture, as dnf and zypper do.

    Raises:
        rpmindex.RpmIndexError: If it is not an rpm repository or has neither a
            ``baseurl`` nor a ``metalink``.
        KeyError: For a placeholder without a value.
    """
    if repo.get("type") != "rpm":
        raise rpmindex.RpmIndexError(f"repository {name} is not an rpm repository")
    values = rpm_values(release, arch)
    key = str(repo["key"]).format(**values)
    include = tuple(str(p) for p in repo.get("includepkgs") or ())
    if repo.get("metalink"):
        url = str(repo["metalink"]).format(**values).replace("$basearch", arch)
        if not url.startswith(METALINK_SERVICE):
            raise rpmindex.RpmIndexError(
                f"repository {name}: a metalink is read only from {METALINK_SERVICE}, not {url}"
            )
        return RpmRepository(name, key=key, metalink=url, include=include)
    if not repo.get("baseurl"):
        raise rpmindex.RpmIndexError(f"repository {name} has neither a baseurl nor a metalink")
    base = str(repo["baseurl"]).format(**values).replace("$basearch", arch).rstrip("/")
    return RpmRepository(name, base=base, key=key, include=include)


def distro_rpm_repositories(release: str, arch: str) -> tuple[RpmRepository, ...]:
    """The distribution's own repositories of an rpm release, updates first.

    openSUSE Leap's are signed with the keys the lock pins
    (:data:`OPENSUSE_REPOSITORIES`); Fedora's are not signed and are read
    through Fedora's metalink: ``updates-released-f<n>``, then ``fedora-<n>``.
    The RHEL-compatible releases' own repositories are not read (no
    component of theirs comes from them).

    Args:
        release: An rpm release key.
        arch: ``x86_64`` or ``aarch64``.

    Returns:
        The repositories, none for a release whose are not known.
    """
    rpm = rpm_release(release)
    if rpm is None:
        return ()
    group, values = rpm
    if group == "opensuse":
        version = values["opensuse_release"].removeprefix("leap/")
        return tuple(
            RpmRepository(f"openSUSE {path}", base=f"{OPENSUSE}/{path}", key=key)
            for path, key in OPENSUSE_REPOSITORIES.get(version, ())
        )
    if group == "fedora":
        major = values["major"]
        return tuple(
            RpmRepository(f"Fedora {repo}", metalink=FEDORA_METALINK.format(repo=repo, arch=arch))
            for repo in (f"updates-released-f{major}", f"fedora-{major}")
        )
    return ()


def rpm_repositories(
    sources: Mapping[str, Any], component: str, release: str, arch: str
) -> list[RpmRepository]:
    """The repositories an rpm release installs a component's pinned versions from.

    A component from the distribution: the release's own repositories. One
    from a vendor: its vendor repositories (``repo``, then ``extra_repos``),
    and the release's own too where the entry names ``distro_packages``
    (openSUSE's signed kmp beside NVIDIA's userspace): dnf and zypper install
    a pinned version from any enabled repository.

    Raises:
        rpmindex.RpmIndexError: For a source the lock tools do not read (a community
            repository) or a distribution source on a release whose
            repositories are not known.
        KeyError: As :func:`vendor_rpm_repository`.
    """
    group, _ = rpm_release(release) or ("", {})
    entries = sources["components"].get(component) or {}
    entry = entries.get(group) or entries.get("default") or {}
    found: list[RpmRepository] = []
    if entry.get("source") == "vendor_repo":
        for name in [entry["repo"], *(entry.get("extra_repos") or [])]:
            if name not in sources["repositories"]:
                raise rpmindex.RpmIndexError(
                    f"{component}: no repository {name} in ansible/component-sources.yml"
                )
            found.append(
                vendor_rpm_repository(str(name), sources["repositories"][name], release, arch)
            )
    elif entry.get("source") != "distro":
        raise rpmindex.RpmIndexError(
            f"no package index is known for source {entry.get('source')!r} on {release}"
            " (ansible/component-sources.yml)"
        )
    if entry.get("source") == "vendor_repo" and not entry.get("distro_packages"):
        return found
    own = distro_rpm_repositories(release, arch)
    if not own:
        raise rpmindex.RpmIndexError(
            f"no package index is known for the distribution's repositories of {release}"
        )
    return found + list(own)


def _read_bytes(path: str) -> bytes:
    return Path(path).read_bytes()


@dataclass
class _Indexes:
    """Reads release files, keys and indexes once each, every download tried again."""

    doc: Mapping[str, Any]
    fetch: Fetcher
    verify: Callable[[bytes, bytes], str]
    read_file: Callable[[str], bytes]
    policy: retry.Policy
    keyrings: dict[str, bytes]
    releases: dict[tuple[str, bytes], str]
    indexes: dict[tuple[str, str, bytes, str], aptindex.Index]
    now: Callable[[], dt.datetime] = aptindex.utc_now
    verify_detached: Callable[[bytes, bytes, bytes], None] = rpmindex.verify_detached
    zstd: Callable[[bytes], bytes] = rpmindex.unzstd
    rpm_primaries: dict[tuple[str, bytes], rpmindex.PrimaryFile | Exception] = field(
        default_factory=dict
    )
    symbols: rpmindex.SymbolQuery | None = None

    def download(self, url: str) -> bytes:
        return self.policy.run(functools.partial(self.fetch, url), f"download {url}")

    def vendor_keyring(self, name: str) -> bytes:
        """The pinned vendor key, downloaded and its fingerprint checked."""
        if name not in self.keyrings:
            entry = self.doc["repository_keys"]["keys"][name]
            url = entry["urls"][0]
            data = self.download(url)
            found = openpgp.primary_fingerprints(data)
            if found != [entry["fingerprint"]]:
                raise aptindex.AptIndexError(
                    f"{url} has primary key(s) {', '.join(found)}, pinned {entry['fingerprint']}"
                )
            self.keyrings[name] = openpgp.key_bytes(data)
        return self.keyrings[name]

    def file_keyring(self, path: str) -> bytes:
        """A keyring of the machine (a distribution's archive key)."""
        if path not in self.keyrings:
            try:
                self.keyrings[path] = self.read_file(path)
            except OSError as exc:
                raise aptindex.AptIndexError(
                    f"the archive keyring {path} cannot be read ({exc}); install it"
                    " (Ubuntu's package ubuntu-keyring)"
                ) from exc
        return self.keyrings[path]

    def index(
        self, keyring: bytes, repository: aptindex.Repository, apt_arch: str
    ) -> aptindex.Index:
        """One architecture's packages of an index, checked through its release file.

        The release file's signature and ``Valid-Until`` and the index's hash
        are checked (the index fetched by its hash where the release file says
        ``Acquire-By-Hash``).

        Both are kept per keyring too, so a release file is never trusted on
        another key's check, and per architecture, so a flat repository's one
        index never answers for another architecture.
        """
        release = (repository.base, keyring)
        if release not in self.releases:
            self.releases[release] = aptindex.read_release(
                self.download, self.verify, keyring, repository.base, self.now
            )
        key = (repository.base, repository.prefix, keyring, apt_arch)
        if key not in self.indexes:
            self.indexes[key] = aptindex.read_index(
                self.download, self.releases[release], repository, apt_arch
            )
        return self.indexes[key]

    def rpm_index(self, repo: RpmRepository, arch: str) -> aptindex.Index:
        """One architecture's packages of an rpm repository, checked through ``repomd.xml``.

        A signed repository's ``repomd.xml`` must verify with the pinned key
        alone, a metalink repository's have a sha256 Fedora's metalink states;
        then the primary index has the hashes ``repomd.xml`` states
        (:mod:`pinka_lockcheck.rpmindex`). The primary index is read once per
        repository and key and kept, so a repository that serves every
        architecture (openSUSE's) is read once.
        """
        primary = self.rpm_primary(repo)
        return aptindex.Index(
            primary.url, repo.packages_of(rpmindex.of_arch(primary.packages, arch))
        )

    def rpm_primary(self, repo: RpmRepository) -> rpmindex.PrimaryFile:
        """An rpm repository's primary index, checked as :meth:`rpm_index` says, read once.

        A read that failed is not tried again in the same run: its error is
        raised again for every component and architecture that shares it.
        """
        if repo.metalink:
            cache: tuple[str, bytes] = (repo.metalink, b"")
        else:
            cache = (repo.base, self.vendor_keyring(repo.key))
        if cache not in self.rpm_primaries:
            try:
                if repo.metalink:
                    repomd, base = rpmindex.read_metalink_repomd(self.download, repo.metalink)
                else:
                    base = repo.base
                    repomd = rpmindex.read_repomd(
                        self.download, self.verify_detached, cache[1], base
                    )
                self.rpm_primaries[cache] = rpmindex.read_primary(
                    self.download, repomd, base, self.zstd, self.symbols
                )
            except (rpmindex.RpmIndexError, net.FetchError) as exc:
                self.rpm_primaries[cache] = exc
        found = self.rpm_primaries[cache]
        if isinstance(found, Exception):
            raise found
        return found


# The lock's section of the oldest kernel from which on each kernel module package pin loads.
KERNEL_FLOORS = "nvidia_driver_kernels"


def kernel_symbol_query(sources: Mapping[str, Any]) -> rpmindex.SymbolQuery:
    """The module and kernel packages the sources name in ``kernel_symbols``."""
    pairs = [
        entry["kernel_symbols"]
        for groups in sources["components"].values()
        for entry in groups.values()
        if entry.get("kernel_symbols")
    ]
    return rpmindex.SymbolQuery(
        frozenset(str(p["module"]) for p in pairs), frozenset(str(p["kernel"]) for p in pairs)
    )


def _kernel_floors(doc: Mapping[str, Any]) -> Mapping[str, Any]:
    """``nvidia_driver_kernels.releases``, empty when absent or not a mapping (the schema says)."""
    section = doc.get(KERNEL_FLOORS)
    releases = section.get("releases") if isinstance(section, Mapping) else None
    return releases if isinstance(releases, Mapping) else {}


def kernel_symbols_of(sources: Mapping[str, Any], release: str) -> Mapping[str, Any] | None:
    """The NVIDIA driver source's ``kernel_symbols`` on an rpm release, None without."""
    rpm = rpm_release(release)
    if rpm is None:
        return None
    entries = sources["components"].get("nvidia_driver") or {}
    entry = entries.get(rpm[0]) or entries.get("default") or {}
    found = entry.get("kernel_symbols")
    return found if isinstance(found, Mapping) else None


def _kernel_floor_releases(
    doc: Mapping[str, Any], sources: Mapping[str, Any]
) -> dict[str, Mapping[str, Any]]:
    """The rpm releases whose verified driver pins need the oldest kernel, with their pair."""
    found: dict[str, Mapping[str, Any]] = {}
    packages = doc.get("packages")
    pins = packages.get("nvidia_driver") if isinstance(packages, Mapping) else None
    for release, pin in (pins if isinstance(pins, Mapping) else {}).items():
        if not isinstance(pin, Mapping) or MARKER_RE.search(json.dumps(pin)):
            continue
        pair = kernel_symbols_of(sources, str(release))
        if pair:
            found[str(release)] = pair
    return found


def kernel_floor_coverage_findings(
    doc: Mapping[str, Any], sources: Mapping[str, Any]
) -> list[Finding]:
    """The lock names the oldest kernel exactly where a driver pin needs it.

    Every rpm release whose verified NVIDIA driver pins come from a source
    naming ``kernel_symbols`` (openSUSE's kmp, built for one kernel) needs the
    oldest build of that kernel package from which on the module loads into
    every build, for x86_64
    and aarch64 (``nvidia_driver_kernels.releases``), which the play
    compares the running kernel with; no other release may have one.

    Returns:
        One error per release missing, superfluous or of the wrong shape.
    """
    floors = _kernel_floors(doc)
    wanted = _kernel_floor_releases(doc, sources)
    findings = []
    for release in sorted(set(wanted) | set(floors)):
        where = f"{KERNEL_FLOORS}.releases.{release}"
        if release not in wanted:
            findings.append(
                Finding(
                    ERROR,
                    where,
                    "no verified NVIDIA driver pin of this release comes from a source with"
                    " kernel_symbols (ansible/component-sources.yml); remove it",
                )
            )
            continue
        kernel = str(wanted[release]["kernel"])
        entry = floors.get(release)
        if not isinstance(entry, Mapping):
            findings.append(
                Finding(
                    ERROR,
                    where,
                    f"missing: the oldest {kernel} build from which on every build provides"
                    " every kernel symbol the pinned module requires, for x86_64 and aarch64"
                    " (make lock-pins)",
                )
            )
        elif (
            set(entry) != {kernel}
            or not isinstance(entry[kernel], Mapping)
            or (set(entry[kernel]) != set(APT_ARCHES))
        ):
            findings.append(
                Finding(
                    ERROR,
                    where,
                    f"must name {kernel} with a version for x86_64 and aarch64, not"
                    f" {json.dumps(entry, sort_keys=True)}",
                )
            )
    return findings


def kernel_floor_findings(
    doc: Mapping[str, Any], sources: Mapping[str, Any], reader: _Indexes
) -> list[Finding]:
    """Recompute each oldest kernel of ``nvidia_driver_kernels`` from the signed indexes.

    The module package's pinned build and the kernel package's builds are read
    in the distribution's repositories of the release (their ``repomd.xml``
    signed with the pinned keys, the primary index's hash checked); the
    oldest kernel build from which on every build provides every kernel symbol
    the module requires, at its value (:func:`rpmindex.kernel_floor`), must be
    the one the lock names.

    Returns:
        One error per release and architecture that differs or cannot be checked.
    """
    floors = _kernel_floors(doc)
    findings = []
    for release, pair in _kernel_floor_releases(doc, sources).items():
        entry = floors.get(release)
        module, kernel = str(pair["module"]), str(pair["kernel"])
        if not isinstance(entry, Mapping) or not isinstance(entry.get(kernel), Mapping):
            continue  # kernel_floor_coverage_findings reports it
        pin = doc["packages"]["nvidia_driver"][release]
        for arch in APT_ARCHES:
            where = f"{KERNEL_FLOORS}.releases.{release}.{kernel}.{arch}"
            version = pin.get(module)
            version = version.get(arch) if isinstance(version, Mapping) else version
            try:
                if not version:
                    raise rpmindex.RpmIndexError(
                        f"packages.nvidia_driver.{release} has no {module}"
                    )
                symbols: dict[rpmindex.PackageKey, dict[str, str]] = {}
                for repo in distro_rpm_repositories(release, arch):
                    primary = reader.rpm_primary(repo)
                    rpmindex.merge_symbols(symbols, primary.symbols, primary.url)
                floor = rpmindex.kernel_floor(symbols, (module, arch, str(version)), kernel)
            except (rpmindex.RpmIndexError, aptindex.AptIndexError, net.FetchError) as exc:
                findings.append(Finding(ERROR, where, f"cannot check the oldest kernel: {exc}"))
                continue
            locked = str(entry[kernel].get(arch))
            if floor != locked:
                findings.append(
                    Finding(
                        ERROR,
                        where,
                        f"the lock names {locked}; the oldest {kernel} build from which on every"
                        f" build provides every kernel symbol {module} {version} requires is"
                        f" {floor or 'none (the newest build lacks one)'}",
                    )
                )
    return findings


def _candidates(
    reader: _Indexes,
    sources: Mapping[str, Any],
    component: str,
    release: str,
    codename: str,
    *,
    arch: str,
) -> Iterator[aptindex.Index]:
    """The indexes a release's component is installed from for one architecture, one by one."""
    apt_arch = APT_ARCHES[arch]
    group, _, version = release.partition("-")
    if rpm_release(release) is not None:
        for repo in rpm_repositories(sources, component, release, arch):
            yield reader.rpm_index(repo, arch)
        return
    entries = sources["components"].get(component) or {}
    entry = entries.get(group) or entries.get("default") or {}
    if entry.get("source") == "vendor_repo":
        repo = sources["repositories"][entry["repo"]]
        if repo.get("type") != "apt":
            raise aptindex.AptIndexError(f"repository {entry['repo']} is not an apt repository")
        values = {
            "distro": group,
            "codename": codename,
            "major": version.split(".")[0],
            "deb_arch": apt_arch,
        }
        keyring = reader.vendor_keyring(str(repo["key"]))
        for part in repo.get("components") or [""]:
            repository = aptindex.Repository.of(
                str(repo["uri"]).format(**values),
                str(repo["suite"]).format(**values),
                str(part),
                apt_arch,
            )
            yield reader.index(keyring, repository, apt_arch)
        return
    archive = DISTRO_ARCHIVES.get(group)
    if entry.get("source") == "distro" and archive is not None:
        uri = archive.uris.get(apt_arch)
        if uri is None:
            raise aptindex.AptIndexError(
                f"no {apt_arch} index is known for the distribution's archive of {release}"
            )
        keyring = reader.file_keyring(archive.keyring)
        for suite in archive.suites:
            for part in archive.components:
                yield reader.index(
                    keyring,
                    aptindex.Repository.of(uri, suite.format(codename=codename), part, apt_arch),
                    apt_arch,
                )
        return
    raise aptindex.AptIndexError(
        f"no package index is known for source {entry.get('source')!r} on {release}"
        " (ansible/component-sources.yml)"
    )


def _wanted_by_arch(pin: Mapping[str, Any]) -> dict[str, dict[str, tuple[str, str]]]:
    """A release's verified package versions by architecture.

    Returns:
        ``{arch: {package: (version, label)}}``: a version per architecture
        under its architecture with the label `` (<arch>)``; a package's one
        version under every architecture of the lock, as it installs on
        each, with an empty label under x86_64 and `` (<arch>)`` elsewhere.
    """
    wanted: dict[str, dict[str, tuple[str, str]]] = {}
    for package, version in pin.items():
        if isinstance(version, Mapping):
            for arch, value in version.items():
                if _verified(value):
                    wanted.setdefault(str(arch), {})[str(package)] = (value, f" ({arch})")
        elif _verified(version):
            for arch in APT_ARCHES:
                label = "" if arch == "x86_64" else f" ({arch})"
                wanted.setdefault(arch, {})[str(package)] = (version, label)
    return wanted


def _missing_from_indexes(
    reader: _Indexes,
    sources: Mapping[str, Any],
    *,
    place: tuple[str, str, str],
    arch: str,
    wanted: dict[str, tuple[str, str]],
    where: str,
) -> list[Finding]:
    """One architecture's versions of a release looked up in their indexes.

    Args:
        reader: The index reader.
        sources: ``ansible/component-sources.yml``.
        place: The component, the release and its codename.
        arch: The architecture (a key of :data:`APT_ARCHES`).
        wanted: ``{package: (version, label)}`` (:func:`_wanted_by_arch`).
        where: The pin's place in the lock, for the findings.

    Returns:
        One error per version no index lists, or one for indexes that cannot
        be read or trusted or for an architecture the lock does not have.
    """
    component, release, codename = place
    # A version per architecture names its architecture; a package's one version does not.
    tag = f" ({arch})" if any(label for _, label in wanted.values()) else ""
    if arch not in APT_ARCHES:
        return [
            Finding(
                ERROR,
                where,
                f"cannot check the pin{tag}: {arch} is not an architecture of the lock"
                f" ({', '.join(APT_ARCHES)})",
            )
        ]
    manager = "apt"
    rpm = rpm_release(release)
    if rpm is not None:
        manager = "zypper" if rpm[0] == "opensuse" else "dnf"
    read: list[str] = []
    try:
        for index in _candidates(reader, sources, component, release, codename, arch=arch):
            read.append(index.url)
            wanted = {
                p: (v, label)
                for p, (v, label) in wanted.items()
                if v not in index.versions.get(p, set())
            }
            if not wanted:
                break
    except (
        aptindex.AptIndexError,
        rpmindex.RpmIndexError,
        net.FetchError,
        openpgp.OpenPGPError,
    ) as exc:
        return [Finding(ERROR, where, f"cannot check the pin{tag}: {exc}")]
    except (KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
        # The lock or component-sources.yml lacks what the lookup needs
        # (a key, a repository, a placeholder's value) or has another shape.
        return [Finding(ERROR, where, f"cannot check the pin{tag}: {type(exc).__name__}: {exc}")]
    absent = f"is not in {read[0]}" if len(read) == 1 else f"is in none of {', '.join(read)}"
    return [
        Finding(
            ERROR,
            where,
            f"{package}{label} {version} {absent}, so {manager} cannot install it;"
            " renew the pin (docs/how-to/update-versions.md)",
        )
        for package, (version, label) in wanted.items()
    ]


CANNOT_CHECK_ARCH = re.compile(r"^cannot check the pin(?: \([^)]*\))?: ")


def _merged(found: list[tuple[str, Finding]], where: str) -> list[Finding]:
    """A pin's findings, the same failure of several architectures as one.

    One release file, key or source that cannot be read fails for each
    architecture alike; its finding is reported once, naming the
    architectures it failed for, or none when it failed for every one.

    Args:
        found: Each architecture's findings, as ``(arch, finding)``.
        where: The pin's dotted path.

    Returns:
        The findings in order, each failure once.
    """
    order: list[Finding | str] = []
    arches: dict[str, list[str]] = {}
    for arch, finding in found:
        match = CANNOT_CHECK_ARCH.match(finding.message)
        if match is None:
            order.append(finding)
            continue
        text = finding.message[match.end() :]
        if text not in arches:
            arches[text] = []
            order.append(text)
        if arch not in arches[text]:
            arches[text].append(arch)
    merged = []
    for item in order:
        if isinstance(item, Finding):
            merged.append(item)
            continue
        got = arches[item]
        failed = [a for a in APT_ARCHES if a in got] + [a for a in got if a not in APT_ARCHES]
        tag = "" if failed == list(APT_ARCHES) else f" ({', '.join(failed)})"
        merged.append(Finding(ERROR, where, f"cannot check the pin{tag}: {item}"))
    return merged


def package_findings(
    doc: Mapping[str, Any],
    sources: Mapping[str, Any],
    codenames: Mapping[str, str],
    *,
    fetch: Fetcher = net.download,
    verify: Callable[[bytes, bytes], str] = aptindex.verify_signature,
    read_file: Callable[[str], bytes] = _read_bytes,
    policy: retry.Policy = retry.DEFAULT,
    now: Callable[[], dt.datetime] = aptindex.utc_now,
    verify_detached: Callable[[bytes, bytes, bytes], None] = rpmindex.verify_detached,
    zstd: Callable[[bytes], bytes] = rpmindex.unzstd,
) -> list[Finding]:
    """Check that every verified package pin is still in its signed index.

    apt installs only versions an index lists, and some repositories list only
    their newest builds (Zabbly) or the newest version of a pocket (Ubuntu's
    archive), so a pin can stop being installable without changing. For every
    apt release of the lock (a codename of the Debian family's
    ``platform_facts``), each verified package version is looked up in the
    index ``ansible/component-sources.yml`` installs it from: a vendor
    repository's, read through its release file signed with the pinned key, or
    the distribution's own archive (every suite and component, through the
    archive keyring of the machine). A package's one version is looked up in
    the indexes of every architecture (amd64 and arm64; Ubuntu's arm64 from
    its ports archive), a version per architecture in the indexes of its
    architecture; a flat repository's one index answers only with the
    packages of the architecture asked. A release file whose ``Valid-Until``
    has passed is refused. An index is fetched by its hash where its release
    file says ``Acquire-By-Hash``, as apt does, and by its name when that copy
    cannot be fetched. Every rpm release of the lock (``fedora-<n>``,
    ``el-<n>``, ``opensuse-leap-<version>``) is looked up in the primary
    indexes of the repositories it installs the component from
    (:func:`rpm_repositories`: the component's vendor repositories, then the
    release's own), for the architecture (``$basearch``): a signed
    repository through its ``repomd.xml``, whose detached signature
    (``repomd.xml.asc``) must verify with the pinned key (vendors', openSUSE's
    and SUSE's), an unsigned one (Fedora's, EPEL's) through the sha256 of
    ``repomd.xml`` that Fedora's metalink states over HTTPS, which is weaker.
    A pin from a source the check does not read (a community repository, the
    distribution of an RHEL-compatible release) is an error, and so is a
    verified pin of a release that is neither apt nor rpm (``sles-<n>``). A
    download is tried again after a transport error.

    Args:
        doc: Lock document.
        sources: ``ansible/component-sources.yml``.
        codenames: Release key -> codename (:func:`apt_codenames`).
        fetch: ``url -> content``.
        verify: ``(keyring, signed) -> signed text``, raising on a bad signature.
        read_file: ``path -> content`` of a keyring on the machine.
        policy: How often to try a download.
        now: The current time (aware), for the release files' ``Valid-Until``.
        verify_detached: ``(keyring, signature, data)``, raising on a bad
            signature of ``repomd.xml``.
        zstd: Decompresses a zstd primary index.

    Returns:
        One error per package version no index lists, naming the pin, the
        architecture of a version per architecture and the indexes read, and
        one per pin and architecture whose indexes cannot be read or trusted.
    """
    reader = _Indexes(doc, fetch, verify, read_file, policy, {}, {}, {}, now, verify_detached, zstd)
    reader.symbols = kernel_symbol_query(sources)
    findings: list[Finding] = []
    for component, releases in doc["packages"].items():
        if not isinstance(releases, Mapping):
            continue
        for release, pin in releases.items():
            if not isinstance(pin, Mapping):
                continue
            where = f"packages.{component}.{release}"
            codename = codenames.get(str(release))
            if codename is None and rpm_release(str(release)) is not None:
                codename = ""
            if codename is None:
                if _wanted_by_arch(pin):
                    findings.append(
                        Finding(
                            ERROR,
                            where,
                            f"cannot check the pin: {release} is neither an apt release of"
                            " platform_facts nor an rpm release the check reads",
                        )
                    )
                continue
            found = [
                (arch, finding)
                for arch, wanted in _wanted_by_arch(pin).items()
                for finding in _missing_from_indexes(
                    reader,
                    sources,
                    place=(str(component), str(release), codename),
                    arch=arch,
                    wanted=wanted,
                    where=where,
                )
            ]
            findings += _merged(found, where)
    return findings + kernel_floor_findings(doc, sources, reader)
