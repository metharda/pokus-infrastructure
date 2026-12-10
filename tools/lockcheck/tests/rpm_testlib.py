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
RPM_NS = "http://linux.duke.edu/metadata/rpm"
# (name, arch, version) -> (``requires`` or ``provides``, {capability: value})
Symbols = Mapping[tuple[str, str, str], tuple[str, Mapping[str, str]]]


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


def _format(kind: str, capabilities: Mapping[str, str]) -> str:
    entries = [
        f'<rpm:entry name={quoteattr(name)} flags="EQ" ver={quoteattr(value)}/>'
        if value
        else f"<rpm:entry name={quoteattr(name)}/>"
        for name, value in capabilities.items()
    ]
    other = "provides" if kind == "requires" else "requires"
    # The other kind's ksym entries are not the ones asked for, nor an element
    # of the kind's that is not an entry. The entries come in two blocks.
    decoy = 'name="ksym(default:decoy)" flags="EQ" ver="00000000"'
    half = len(entries) // 2
    return (
        f"<format><rpm:{other}><rpm:entry {decoy}/></rpm:{other}>"
        f"<rpm:{kind}>{''.join(entries[:half])}<rpm:note {decoy}/></rpm:{kind}>"
        f"<rpm:{kind}>{''.join(entries[half:])}</rpm:{kind}></format>"
    )


def primary_xml(packages: Mapping[str, Any], arch: str, symbols: Symbols | None = None) -> bytes:
    """A primary index: each package's versions for ``arch``, or ``{arch: [versions]}``.

    ``symbols`` gives a package build its requirements or provides.
    """
    entries = []
    for name, listed in packages.items():
        by_arch = listed if isinstance(listed, Mapping) else {arch: listed}
        for each, versions in by_arch.items():
            for version in versions:
                epoch, ver, rel = rpmindex.split_evr(version)
                kind, capabilities = (symbols or {}).get((name, each, version), ("", {}))
                entries.append(
                    f'<package type="rpm"><name>{name}</name><arch>{each}</arch>'
                    f'<version epoch="{epoch}" ver={quoteattr(ver)} rel={quoteattr(rel)}/>'
                    + (_format(kind, capabilities) if kind else "")
                    + "</package>"
                )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<metadata xmlns="{COMMON_NS}" xmlns:rpm="{RPM_NS}" packages="{len(entries)}">\n'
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
    symbols: Symbols | None = None,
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
        symbols: Requirements or provides of package builds (:func:`primary_xml`).
    """
    suffix, compressor = COMPRESS[compress]
    raw = primary_xml(packages, arch, symbols)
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


METALINK_NS = "http://www.metalinker.org/"


def metalink(repomd: Sequence[bytes], urls: Sequence[str], *, sha512_only: bool = False) -> bytes:
    """Fedora's metalink for one repository: the hashes of each ``repomd.xml``, then mirrors.

    Args:
        repomd: The ``repomd.xml`` copies it states: the first as the current
            one, the others as alternates.
        urls: Each mirror's ``.../repodata/repomd.xml``, with its protocol
            (``https://`` or ``http://``) as listed.
        sha512_only: State sha512 alone, no sha256.
    """

    def verification(data: bytes) -> str:
        kinds = ("sha512",) if sha512_only else ("md5", "sha1", "sha256", "sha512")
        hashes = "".join(
            f'<hash type="{k}">{hashlib.new(k, data).hexdigest()}</hash>' for k in kinds
        )
        return f"<verification>{hashes}</verification>"

    alternates = "".join(
        f"<mm0:alternate><size>{len(d)}</size>{verification(d)}</mm0:alternate>" for d in repomd[1:]
    )
    resources = "".join(
        f'<url protocol="{u.split(":", 1)[0]}" type="{u.split(":", 1)[0]}" location="NL"'
        f' preference="{100 - i}">{u}</url>'
        for i, u in enumerate(urls)
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<metalink version="3.0" xmlns="{METALINK_NS}" type="dynamic"'
        ' xmlns:mm0="http://fedorahosted.org/mirrormanager">'
        f'<files><file name="repomd.xml"><mm0:timestamp>1</mm0:timestamp>'
        f"<size>{len(repomd[0])}</size>{verification(repomd[0])}"
        f"<mm0:alternates>{alternates}</mm0:alternates>"
        f'<resources maxconnections="1">{resources}</resources></file></files></metalink>\n'
    ).encode()
