"""Fake signed rpm repositories for the lock tools' tests (no network, no gpg)."""

from __future__ import annotations

import bz2
import gzip
import hashlib
import lzma
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from xml.sax.saxutils import quoteattr

from pinka_lockcheck import rpmindex

REPO_NS = "http://linux.duke.edu/metadata/repo"
COMMON_NS = "http://linux.duke.edu/metadata/common"


def signature(keyring: bytes, data: bytes) -> bytes:
    """The fake detached signature of ``data`` by the key ``keyring``."""
    return b"test signature " + hashlib.sha256(keyring + b"\0" + data).hexdigest().encode()


def verify_detached(keyring: bytes, sig: bytes, data: bytes) -> None:
    """As gpgv with a detached signature: only the key that made it verifies it."""
    assert not keyring.lstrip().startswith(b"-----"), "gpgv gets a binary keyring"
    if sig != signature(keyring, data):
        raise rpmindex.RpmIndexError("the signature does not verify with the key: BAD")


def zstd(data: bytes) -> bytes:
    """Compress with the zstd command (the tests that use it need it)."""
    command = shutil.which("zstd")
    assert command is not None, "zstd is not installed"
    return subprocess.run(  # noqa: S603 - fixed arguments
        [command, "--compress", "--stdout", "--quiet"], input=data, capture_output=True, check=True
    ).stdout


COMPRESS: dict[str, tuple[str, Callable[[bytes], bytes]]] = {
    "gz": (".xml.gz", gzip.compress),
    "xz": (".xml.xz", lzma.compress),
    "bz2": (".xml.bz2", bz2.compress),
    "zst": (".xml.zst", zstd),
    "none": (".xml", bytes),
}


def primary_xml(packages: Mapping[str, Any], arch: str) -> bytes:
    """A primary index: each package's versions for ``arch``, or ``{arch: [versions]}``."""
    entries = []
    for name, listed in packages.items():
        by_arch = listed if isinstance(listed, Mapping) else {arch: listed}
        for each, versions in by_arch.items():
            for version in versions:
                epoch, ver, rel = rpmindex.split_evr(version)
                entries.append(
                    f'<package type="rpm"><name>{name}</name><arch>{each}</arch>'
                    f'<version epoch="{epoch}" ver={quoteattr(ver)} rel={quoteattr(rel)}/>'
                    "</package>"
                )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<metadata xmlns="{COMMON_NS}" packages="{len(entries)}">\n'
        + "\n".join(entries)
        + "\n</metadata>\n"
    ).encode()


def rpm_repo(
    keyring: bytes,
    base: str,
    packages: Mapping[str, Any],
    arch: str,
    *,
    compress: str = "gz",
    checksum: str = "sha256",
    open_checksum: str | None = "sha256",
    href: str | None = None,
    extra_data: Sequence[str] = (),
    signed: bool = True,
) -> dict[str, bytes]:
    """The files of a signed rpm repository at ``base``: repomd.xml, its signature, the index.

    Args:
        keyring: The key that signs ``repomd.xml``.
        base: The repository's base URL.
        packages: ``{name: [versions]}`` of ``arch``, or ``{name: {arch: [versions]}}``.
        arch: The architecture of the packages.
        compress: The primary index's compression (a key of :data:`COMPRESS`).
        checksum: The hash ``repomd.xml`` states for it.
        open_checksum: The hash it states decompressed, or None for none.
        href: The index's path below ``base`` (computed when None).
        extra_data: More ``<data>`` elements of ``repomd.xml``, verbatim.
        signed: Whether ``repomd.xml.asc`` is served.
    """
    suffix, compressor = COMPRESS[compress]
    raw = primary_xml(packages, arch)
    data = compressor(raw)
    # createrepo's old name for sha1 is "sha".
    digest = hashlib.new({"sha": "sha1"}.get(checksum, checksum), data).hexdigest()
    path = href or f"repodata/{digest}-primary{suffix}"
    opened = (
        f'<open-checksum type="{open_checksum}">{hashlib.new(open_checksum, raw).hexdigest()}'
        "</open-checksum>"
        if open_checksum
        else ""
    )
    repomd = (
        f'<?xml version="1.0" encoding="UTF-8"?>\n<repomd xmlns="{REPO_NS}">\n'
        "<revision>1</revision>\n"
        f'<data type="primary"><checksum type="{checksum}">{digest}</checksum>{opened}'
        f"<location href={quoteattr(path)}/><size>{len(data)}</size></data>\n"
        + "".join(extra_data)
        + "</repomd>\n"
    ).encode()
    files = {f"{base}/repodata/repomd.xml": repomd, f"{base}/{path}": data}
    if signed:
        files[f"{base}/repodata/repomd.xml.asc"] = signature(keyring, repomd)
    return files
