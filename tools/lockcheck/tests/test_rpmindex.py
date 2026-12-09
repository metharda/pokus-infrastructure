"""Signed rpm repository metadata, its primary index and rpm's version order (no network)."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import zlib
from collections.abc import Callable
from pathlib import Path

import pytest
from rpm_testlib import rpm_repo, signature, verify_detached

from pinka_lockcheck import net, rpmindex

KEY = b"\x99 the repository key"
OTHER = b"\x99 someone else's key"
BASE = "https://rpm.example/stable/el/9/x86_64"


def fetcher(files: dict[str, bytes], fetched: list[str] | None = None) -> Callable[[str], bytes]:
    def fetch(url: str) -> bytes:
        if fetched is not None:
            fetched.append(url)
        if url not in files:
            raise net.FetchError(f"{url}: HTTP 404")
        return files[url]

    return fetch


def read(files: dict[str, bytes], arch: str = "x86_64", key: bytes = KEY) -> dict[str, set[str]]:
    return rpmindex.read_index(fetcher(files), verify_detached, key, BASE, arch).versions


# --- rpm's version order ------------------------------------------------------------------------


# rpm's own cases (rpm, tests/rpmvercmp.at), and the lock's.
@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("1.0", "1.0", 0),
        ("1.0", "2.0", -1),
        ("2.0.1", "2.0", 1),
        ("2.0.1a", "2.0.1", 1),
        ("5.5p1", "5.5p2", -1),
        ("5.5p10", "5.5p1", 1),
        ("10xyz", "10.1xyz", -1),
        ("xyz10", "xyz10.1", -1),
        ("xyz.4", "8", -1),  # a number is newer than letters
        ("1b.fc17", "1.fc17", -1),
        ("1.01", "1.1", 0),  # leading zeros do not count
        ("a+", "a_", 0),  # separators only separate
        ("2.0", "2_0", 0),
        ("1.0~rc1", "1.0", -1),  # a tilde sorts before the end
        ("1.0~rc1", "1.0~rc2", -1),
        ("1.0~rc1~git123", "1.0~rc1", -1),
        ("1.0^", "1.0", 1),  # a caret sorts after the end
        ("1.0^git1", "1.01", -1),  # but before anything else
        ("1.0^20160101^git1", "1.0^20160101", 1),
        ("1.0^git1~pre", "1.0^git1", -1),
        ("29.10.1", "29.8.2", 1),
        ("1.106.4", "1.104.1", 1),
    ],
)
def test_versions_compare_as_rpm_compares_them(left: str, right: str, expected: int) -> None:
    assert rpmindex.vercmp(left, right) == expected
    assert rpmindex.vercmp(right, left) == -expected


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("1:1.0-1", "2.0-1", 1),  # the epoch first
        ("0:2.0-1", "2.0-1", 0),  # no epoch is 0
        ("2.0-1", "2.0-2", -1),  # then the version, then the release
        ("3:29.8.2-1.fc43", "3:29.10.1-1.fc43", -1),
        ("1.20.1-1", "1.20.1-1", 0),
    ],
)
def test_epoch_version_release_compare_in_that_order(left: str, right: str, expected: int) -> None:
    assert rpmindex.compare_versions(left, right) == expected


def test_versions_are_written_as_the_lock_writes_them() -> None:
    assert rpmindex.evr("3", "29.8.2", "1.fc43") == "3:29.8.2-1.fc43"
    assert rpmindex.evr("0", "1.20.1", "1") == "1.20.1-1"
    assert rpmindex.evr(None, "1.104.1", "1") == "1.104.1-1"
    assert rpmindex.split_evr("3:29.8.2-1.fc43") == (3, "29.8.2", "1.fc43")
    assert rpmindex.split_evr("1.104.1") == (0, "1.104.1", "")
    assert rpmindex.newest(["1.104.1-1", "1.106.4-1", "1.99.0-1"]) == "1.106.4-1"
    with pytest.raises(ValueError, match="no version"):
        rpmindex.newest([])


# --- a signed repository ------------------------------------------------------------------------


def test_the_packages_of_the_architecture_and_noarch_are_read() -> None:
    files = rpm_repo(
        KEY,
        BASE,
        {
            "tailscale": {"x86_64": ["1.104.1-1"], "aarch64": ["1.106.4-1"]},
            "docs": {"noarch": ["2-1"]},
            "src": {"src": ["9-9"]},
        },
        "x86_64",
    )
    assert read(files) == {"tailscale": {"1.104.1-1"}, "docs": {"2-1"}}
    assert read(files, "aarch64") == {"tailscale": {"1.106.4-1"}, "docs": {"2-1"}}


@pytest.mark.parametrize("compress", ["gz", "xz", "bz2", "none"])
def test_every_compression_is_read(compress: str) -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64", compress=compress)
    assert read(files) == {"x": {"1-1"}}


@pytest.mark.skipif(shutil.which("zstd") is None, reason="needs zstd")
def test_a_zstd_index_is_read_with_the_zstd_command() -> None:
    files = rpm_repo(KEY, BASE, {"docker-ce": ["3:29.8.2-1.el9"]}, "x86_64", compress="zst")
    assert read(files) == {"docker-ce": {"3:29.8.2-1.el9"}}
    with pytest.raises(rpmindex.RpmIndexError, match="zstd cannot decompress it"):
        rpmindex.unzstd(b"not zstd")


def test_sha512_is_trusted_and_the_index_url_is_the_primary_index() -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64", checksum="sha512", open_checksum=None)
    index = rpmindex.read_index(fetcher(files), verify_detached, KEY, BASE, "x86_64")
    (href,) = [u for u in files if "primary" in u]
    assert index.url == href
    primary = rpmindex.read_primary(fetcher(files), files[f"{BASE}/repodata/repomd.xml"], BASE)
    assert (primary.field, primary.digest) == ("sha512", hashlib.sha512(files[href]).hexdigest())


def test_repomd_signed_with_another_key_is_refused() -> None:
    files = rpm_repo(OTHER, BASE, {"x": ["1-1"]}, "x86_64")
    with pytest.raises(rpmindex.RpmIndexError) as caught:
        read(files)
    assert str(caught.value) == (
        f"{BASE}/repodata/repomd.xml: the signature does not verify with the key: BAD"
    )


def test_repomd_changed_after_signing_is_refused() -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64")
    url = f"{BASE}/repodata/repomd.xml"
    files[url] = files[url].replace(b"<revision>1", b"<revision>2")
    with pytest.raises(rpmindex.RpmIndexError, match="does not verify"):
        read(files)


def test_a_repository_without_a_signature_is_refused_and_nothing_else_is_read() -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64", signed=False)
    fetched: list[str] = []
    refused = (
        r"its signature cannot be fetched, and the repository is not read without one: "
        r".*asc: HTTP 404"
    )
    with pytest.raises(rpmindex.RpmIndexError, match=refused):
        rpmindex.read_index(fetcher(files, fetched), verify_detached, KEY, BASE, "x86_64")
    assert fetched == [f"{BASE}/repodata/repomd.xml", f"{BASE}/repodata/repomd.xml.asc"]


def test_an_index_whose_hash_differs_is_refused() -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64")
    (href,) = [u for u in files if "primary" in u]
    files[href] = files[href] + b"\0"
    with pytest.raises(rpmindex.RpmIndexError) as caught:
        read(files)
    actual = hashlib.sha256(files[href]).hexdigest()
    assert str(caught.value).startswith(f"{href} has sha256 {actual}, repodata/repomd.xml says ")


def test_an_index_whose_decompressed_hash_differs_is_refused() -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64")
    url = f"{BASE}/repodata/repomd.xml"
    good = hashlib.sha256(b"x").hexdigest()
    text = files[url].decode()
    start = text.index('<open-checksum type="sha256">') + len('<open-checksum type="sha256">')
    files[url] = (text[:start] + good + text[start + 64 :]).encode()
    files[f"{BASE}/repodata/repomd.xml.asc"] = signature(KEY, files[url])
    with pytest.raises(rpmindex.RpmIndexError, match=f"decompressed has sha256 .*, .* says {good}"):
        read(files)


@pytest.mark.parametrize("weak", ["sha1", "sha", "md5"])
def test_a_weak_hash_is_refused(weak: str) -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64", checksum=weak)
    name = "sha1" if weak == "sha" else weak
    with pytest.raises(
        rpmindex.RpmIndexError, match=f"checksum as {name} \\(trusted: sha256, sha512\\)"
    ):
        read(files)


def test_a_stated_hash_that_is_not_one_is_refused() -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64", open_checksum=None)
    url = f"{BASE}/repodata/repomd.xml"
    text = files[url].decode()
    start = text.index('<checksum type="sha256">') + len('<checksum type="sha256">')
    files[url] = (text[:start] + "../../x" + text[start + 64 :]).encode()
    files[f"{BASE}/repodata/repomd.xml.asc"] = signature(KEY, files[url])
    with pytest.raises(rpmindex.RpmIndexError, match="states a sha256 checksum that is not one"):
        read(files)


@pytest.mark.parametrize(
    "href",
    [
        "../other/repodata/primary.xml.gz",
        "repodata/../../x/primary.xml.gz",
        "/abs/primary.xml.gz",
        "https://elsewhere.example/primary.xml.gz",
        "//elsewhere.example/primary.xml.gz",
        "repodata/primary.xml.gz?x=1",
        "repodata/%2e%2e/%2e%2e/x/primary.xml.gz",
        "repodata\\..\\..\\x\\primary.xml.gz",
    ],
)
def test_an_index_outside_the_repository_is_refused_before_it_is_fetched(href: str) -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64", href=href)
    fetched: list[str] = []
    with pytest.raises(rpmindex.RpmIndexError, match="not below the repository"):
        rpmindex.read_index(fetcher(files, fetched), verify_detached, KEY, BASE, "x86_64")
    assert len(fetched) == 2  # repomd.xml and its signature


def test_an_index_location_with_a_base_of_its_own_is_refused() -> None:
    # dnf follows xml:base elsewhere; the check would read another index than dnf.
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64")
    url = f"{BASE}/repodata/repomd.xml"
    files[url] = files[url].replace(
        b"<location ", b'<location xml:base="https://elsewhere.example/" '
    )
    files[f"{BASE}/repodata/repomd.xml.asc"] = signature(KEY, files[url])
    with pytest.raises(rpmindex.RpmIndexError, match="with a base of its own"):
        read(files)


def test_a_corrupt_index_with_the_stated_hash_is_refused_not_a_crash() -> None:
    href = "repodata/primary.xml.gz"
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64", open_checksum=None, href=href)
    good = files[f"{BASE}/{href}"]
    # The gzip header kept, the first deflate block of a type that does not exist: zlib.error.
    corrupt = good[:10] + b"\xff" + good[11:]
    files[f"{BASE}/{href}"] = corrupt
    url = f"{BASE}/repodata/repomd.xml"
    files[url] = files[url].replace(
        hashlib.sha256(good).hexdigest().encode(), hashlib.sha256(corrupt).hexdigest().encode()
    )
    files[f"{BASE}/repodata/repomd.xml.asc"] = signature(KEY, files[url])
    with pytest.raises(rpmindex.RpmIndexError, match="cannot be decompressed as gzip") as caught:
        read(files)
    assert isinstance(caught.value.__cause__, zlib.error)
    for suffix, kind, junk in (
        (".xz", "xz", b"not xz"),
        (".bz2", "bzip2", b"not bzip2"),
        (".gz", "gzip", b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03junk"),
        (".gz", "gzip", b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03\xff"),
    ):
        with pytest.raises(rpmindex.RpmIndexError, match=f"cannot be decompressed as {kind}"):
            rpmindex._decompress(f"p.xml{suffix}", junk, rpmindex.unzstd)


def test_repomd_with_two_primary_indexes_or_none_is_refused() -> None:
    second = '<data type="primary"><checksum type="sha256">' + "0" * 64 + "</checksum></data>"
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64", extra_data=[second])
    with pytest.raises(rpmindex.RpmIndexError, match="names 2 primary indexes, expected one"):
        read(files)
    with pytest.raises(rpmindex.RpmIndexError, match="is not rpm repository metadata"):
        rpmindex.primary_of(b"<other/>", "u")
    with pytest.raises(rpmindex.RpmIndexError, match="is not XML"):
        rpmindex.primary_of(b"<repomd", "u")
    with pytest.raises(rpmindex.RpmIndexError, match="states no checksum"):
        rpmindex.primary_of(
            b'<repomd xmlns="http://linux.duke.edu/metadata/repo"><data type="primary">'
            b'<location href="repodata/p.xml"/></data></repomd>',
            "u",
        )


def test_an_unknown_compression_is_refused() -> None:
    files = rpm_repo(KEY, BASE, {"x": ["1-1"]}, "x86_64", href="repodata/primary.xml.lz4")
    with pytest.raises(rpmindex.RpmIndexError, match="unknown compression"):
        read(files)


def test_a_primary_index_that_is_not_one_is_refused() -> None:
    with pytest.raises(rpmindex.RpmIndexError, match="is not a primary index"):
        rpmindex._packages(b"<metadata/>", "u")
    with pytest.raises(rpmindex.RpmIndexError, match="without a name, arch or version"):
        rpmindex._packages(
            b'<metadata xmlns="http://linux.duke.edu/metadata/common">'
            b'<package type="rpm"><name>x</name></package></metadata>',
            "u",
        )


# --- gpgv, for real -----------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("gpg") is None or shutil.which("gpgv") is None, reason="needs gpg")
def test_the_detached_signature_check_runs_gpgv_with_only_the_given_key(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    env = {**os.environ, "GNUPGHOME": str(tmp_path)}
    tmp_path.chmod(0o700)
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
    keyring = gpg("--export")
    repomd = b"<repomd/>\n"
    armored = gpg("--armor", "--detach-sign", data=repomd)
    rpmindex.verify_detached(keyring, armored, repomd)
    rpmindex.verify_detached(keyring, gpg("--detach-sign", data=repomd), repomd)
    with pytest.raises(rpmindex.RpmIndexError, match="does not verify"):
        rpmindex.verify_detached(keyring, armored, repomd + b"evil")
    # A whole signed message by the key (an old release file, say) is no
    # detached signature of repomd.xml: gpgv refuses it in every form.
    for form in (("--sign",), ("--armor", "--sign"), ("--clearsign",)):
        message = gpg(*form, data=b"an old signed file\n")
        with pytest.raises(rpmindex.RpmIndexError, match="does not verify"):
            rpmindex.verify_detached(keyring, message, b"<repomd>evil</repomd>\n")
    gpg("--quick-gen-key", "Another <other@example.com>", "ed25519", "sign", "never")
    other = gpg("--local-user", "other@example.com", "--armor", "--detach-sign", data=repomd)
    with pytest.raises(rpmindex.RpmIndexError, match="does not verify"):
        rpmindex.verify_detached(keyring, other, repomd)
