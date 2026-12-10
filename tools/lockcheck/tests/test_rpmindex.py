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
from rpm_testlib import metalink, rpm_repo, signature, verify_detached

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


def test_every_package_of_a_large_primary_index_is_read_in_order() -> None:
    # Parsed element by element (Leap 16.0's index is more than a gigabyte of
    # XML); a source package is not an rpm to install.
    xml = (
        b'<metadata xmlns="http://linux.duke.edu/metadata/common">'
        + b"".join(
            b'<package type="rpm"><name>p%d</name><arch>noarch</arch>'
            b'<version epoch="0" ver="1" rel="%d"/></package>' % (i, i)
            for i in range(3000)
        )
        + b'<package type="srpm"><name>s</name></package></metadata>'
    )
    found, symbols = rpmindex._packages(xml, "u")
    assert symbols == {}
    assert len(found) == 3000
    assert found[0] == ("p0", "noarch", "1-0")
    assert found[-1] == ("p2999", "noarch", "1-2999")


@pytest.mark.parametrize("xml", [b"", b"<metadata", b"not xml"])
def test_a_primary_index_that_is_not_xml_is_refused(xml: bytes) -> None:
    with pytest.raises(rpmindex.RpmIndexError, match="is not XML"):
        rpmindex._packages(xml, "u")


# --- Fedora's metalink --------------------------------------------------------------------------

METALINK = "https://mirrors.example/metalink?repo=updates-released-f44&arch=x86_64"
MIRROR = "https://mirror{}.example/fedora/updates/44/Everything/x86_64"


def fedora(n_mirrors: int = 3) -> tuple[dict[str, bytes], bytes]:
    """The same repository on ``n_mirrors`` mirrors, and its repomd.xml."""
    files: dict[str, bytes] = {}
    for i in range(n_mirrors):
        files.update(rpm_repo(KEY, MIRROR.format(i), {"incus": ["6.23-3.fc44"]}, "x86_64"))
    repomd = files[f"{MIRROR.format(0)}/repodata/repomd.xml"]
    return files, repomd


def test_the_metalink_states_sha256_of_the_current_repomd_and_its_alternates() -> None:
    data = metalink(
        [b"current", b"older"],
        [f"{MIRROR.format(0)}/repodata/repomd.xml", "http://plain.example/repodata/repomd.xml"],
    )
    hashes, bases = rpmindex.metalink_hashes(data, METALINK)
    assert hashes == {hashlib.sha256(b"current").hexdigest(), hashlib.sha256(b"older").hexdigest()}
    # Only HTTPS mirrors count.
    assert bases == [MIRROR.format(0)]


def test_repomd_is_taken_from_the_first_mirror_whose_copy_the_metalink_states() -> None:
    files, repomd = fedora()
    files[f"{MIRROR.format(0)}/repodata/repomd.xml"] = b"<repomd>stale</repomd>"
    del files[f"{MIRROR.format(1)}/repodata/repomd.xml"]
    files[METALINK] = metalink(
        [repomd], [f"{MIRROR.format(i)}/repodata/repomd.xml" for i in range(3)]
    )
    fetched: list[str] = []
    data, base = rpmindex.read_metalink_repomd(fetcher(files, fetched), METALINK)
    assert (data, base) == (repomd, MIRROR.format(2))
    assert fetched == [METALINK] + [f"{MIRROR.format(i)}/repodata/repomd.xml" for i in range(3)]
    primary = rpmindex.read_primary(fetcher(files), data, base)
    assert rpmindex.of_arch(primary.packages, "x86_64") == {"incus": {"6.23-3.fc44"}}


def test_an_alternate_the_metalink_still_states_is_accepted() -> None:
    files, repomd = fedora(1)
    files[METALINK] = metalink([b"newer", repomd], [f"{MIRROR.format(0)}/repodata/repomd.xml"])
    assert rpmindex.read_metalink_repomd(fetcher(files), METALINK)[1] == MIRROR.format(0)


def test_no_mirror_with_a_stated_repomd_is_refused_naming_each_mirror_tried() -> None:
    files, _ = fedora(rpmindex.METALINK_MIRRORS + 1)
    urls = [f"{MIRROR.format(i)}/repodata/repomd.xml" for i in range(rpmindex.METALINK_MIRRORS + 1)]
    files[METALINK] = metalink([b"what the metalink states"], urls)
    fetched: list[str] = []
    with pytest.raises(rpmindex.RpmIndexError, match="no mirror tried serves") as caught:
        rpmindex.read_metalink_repomd(fetcher(files, fetched), METALINK)
    # At most METALINK_MIRRORS mirrors are tried, each named with what it served.
    assert fetched == [METALINK, *urls[: rpmindex.METALINK_MIRRORS]]
    assert str(caught.value).count("which the metalink does not state") == len(urls) - 1


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"not xml", "is not XML"),
        (b'<metalink xmlns="http://www.metalinker.org/"/>', "not a metalink for one repomd.xml"),
        (
            metalink([b"x"], ["https://m.example/repodata/repomd.xml"], sha512_only=True),
            "no sha256",
        ),
        (metalink([b"x"], ["http://m.example/repodata/repomd.xml"]), "no HTTPS mirror"),
    ],
)
def test_a_metalink_without_a_sha256_or_an_https_mirror_is_refused(
    data: bytes, message: str
) -> None:
    with pytest.raises(rpmindex.RpmIndexError, match=message):
        rpmindex.read_metalink_repomd(fetcher({METALINK: data}), METALINK)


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


# --- kernel symbols -----------------------------------------------------------------------------

KMP = "nvidia-open-driver-G06-signed-kmp-default"
KERNEL = "kernel-default"
QUERY = rpmindex.SymbolQuery(frozenset({KMP}), frozenset({KERNEL}))
NEEDS = {"ksym(default:a)": "11111111", "ksym(default:b)": "22222222", "ksym(default:c)": ""}


def kernel_repo(query: rpmindex.SymbolQuery | None = QUERY) -> rpmindex.PrimaryFile:
    """A module build and kernel builds: .3.1 has all, .5.1 lacks b, .6.1 has b at another
    value, .7.1 on has all."""
    every = {**NEEDS, "ksym(default:c)": "33333333", "ksym(default:z)": "99999999"}
    symbols = {
        (KMP, "x86_64", "580.1_k6.12-1.1"): ("requires", {**NEEDS, "kernel-uname-r": ""}),
        (KMP, "aarch64", "580.1_k6.12-1.1"): ("requires", {"ksym(default:b)": "22222222"}),
        (KERNEL, "x86_64", "6.12.0-160000.3.1"): ("provides", every),
        (KERNEL, "x86_64", "6.12.0-160000.5.1"): ("provides", {"ksym(default:a)": "11111111"}),
        (KERNEL, "x86_64", "6.12.0-160000.6.1"): ("provides", {**every, "ksym(default:b)": "0"}),
        (KERNEL, "x86_64", "6.12.0-160000.42.1"): ("provides", every),
        (KERNEL, "x86_64", "6.12.0-160000.7.1"): ("provides", every),
        (KERNEL, "aarch64", "6.12.0-160000.5.1"): ("provides", every),
        ("unrelated", "x86_64", "1-1"): ("provides", every),
    }
    packages = {
        KMP: {"x86_64": ["580.1_k6.12-1.1"], "aarch64": ["580.1_k6.12-1.1"]},
        KERNEL: {
            "x86_64": [
                "6.12.0-160000.3.1",
                "6.12.0-160000.5.1",
                "6.12.0-160000.6.1",
                "6.12.0-160000.42.1",
                "6.12.0-160000.7.1",
            ],
            "aarch64": ["6.12.0-160000.5.1"],
        },
        "unrelated": ["1-1"],
    }
    files = rpm_repo(KEY, BASE, packages, "x86_64", symbols=symbols)
    repomd = rpmindex.read_repomd(fetcher(files), verify_detached, KEY, BASE)
    return rpmindex.read_primary(fetcher(files), repomd, BASE, symbols=query)


def test_the_oldest_kernel_from_which_on_every_build_provides_the_modules_symbols() -> None:
    primary = kernel_repo()
    module = (KMP, "x86_64", "580.1_k6.12-1.1")
    # The module's kernel-symbol requirements only; the kernels' provides only of those.
    assert primary.symbols[module] == NEEDS
    assert primary.symbols[(KERNEL, "x86_64", "6.12.0-160000.42.1")] == {
        "ksym(default:a)": "11111111",
        "ksym(default:b)": "22222222",
        "ksym(default:c)": "33333333",
    }
    assert ("unrelated", "x86_64", "1-1") not in primary.symbols
    # .5.1 lacks a symbol, .6.1 has one at another value; .7.1 is older than .42.1
    # in rpm's order. .3.1 provides them all, but a newer build does not.
    # A requirement without a value takes any.
    assert rpmindex.kernel_floor(primary.symbols, module, KERNEL) == "6.12.0-160000.7.1"
    # Only the module's architecture counts: x86_64's .6.1 has b at another value.
    aarch64 = (KMP, "aarch64", "580.1_k6.12-1.1")
    assert rpmindex.kernel_floor(primary.symbols, aarch64, KERNEL) == "6.12.0-160000.5.1"


def test_no_kernel_build_with_every_symbol_is_none_and_a_module_without_any_refused() -> None:
    primary = kernel_repo()
    module = (KMP, "x86_64", "580.1_k6.12-1.1")
    assert rpmindex.kernel_floor(primary.symbols, module, "kernel-64kb") is None
    # The newest build lacks one: no build from which on every build loads it.
    newest_lacks = {
        module: NEEDS,
        (KERNEL, "x86_64", "6.12.0-1.1"): NEEDS,
        (KERNEL, "x86_64", "6.12.0-2.1"): {"ksym(default:a)": "11111111"},
    }
    assert rpmindex.kernel_floor(newest_lacks, module, KERNEL) is None
    # Two listings that differ as text but are one version in rpm's order.
    twice = {
        module: NEEDS,
        (KERNEL, "x86_64", "6.12.0-1.1"): NEEDS,
        (KERNEL, "x86_64", "6.12.0-01.1"): {},
    }
    with pytest.raises(rpmindex.RpmIndexError, match="the same version in rpm's order"):
        rpmindex.kernel_floor(twice, module, KERNEL)
    unread = (KMP, "x86_64", "580.2_k6.12-1.1")
    with pytest.raises(rpmindex.RpmIndexError, match=r"580\.2_k6\.12-1\.1 \(x86_64\) requires no"):
        rpmindex.kernel_floor(primary.symbols, unread, KERNEL)
    # Without a query nothing is read.
    assert kernel_repo(None).symbols == {}


def test_the_indexes_of_a_release_must_agree_on_a_builds_symbols() -> None:
    build = (KERNEL, "x86_64", "6.12.0-1.1")
    into: dict[rpmindex.PackageKey, dict[str, str]] = {}
    rpmindex.merge_symbols(into, {build: {"ksym(default:a)": "1"}}, "first")
    rpmindex.merge_symbols(into, {build: {"ksym(default:a)": "1"}}, "second")
    assert into == {build: {"ksym(default:a)": "1"}}
    with pytest.raises(rpmindex.RpmIndexError, match=r"third lists kernel-default 6\.12\.0-1\.1"):
        rpmindex.merge_symbols(into, {build: {}}, "third")


def _hand_package(name: str, version: str, body: str = "") -> str:
    ver, rel = version.split("-")
    return (
        f'<package type="rpm"><name>{name}</name><arch>x86_64</arch>'
        f'<version epoch="0" ver="{ver}" rel="{rel}"/>{body}</package>'
    )


def _hand_index(*packages: str) -> bytes:
    return (
        '<metadata xmlns="http://linux.duke.edu/metadata/common"'
        ' xmlns:rpm="http://linux.duke.edu/metadata/rpm">' + "".join(packages) + "</metadata>"
    ).encode()


def _ksyms(kind: str, *names: str) -> str:
    entries = "".join(f'<rpm:entry name="ksym(default:{n})" flags="EQ" ver="1"/>' for n in names)
    return f"<rpm:{kind}>{entries}</rpm:{kind}>"


def test_a_kernels_requirements_and_a_nested_package_are_not_its_provides() -> None:
    # 6-1 requires b instead of providing it; inside 7-1's format sits a decoy
    # package 9-1 that provides nothing, which dnf and zypper never see.
    decoy = _hand_package(KERNEL, "9-1", f"<format>{_ksyms('provides', 'a')}</format>")
    xml = _hand_index(
        _hand_package(KMP, "1-1", f"<format>{_ksyms('requires', 'a', 'b')}</format>"),
        _hand_package(KERNEL, "5-1", f"<format>{_ksyms('provides', 'a', 'b')}</format>"),
        _hand_package(
            KERNEL, "6-1", f"<format>{_ksyms('provides', 'a')}{_ksyms('requires', 'b')}</format>"
        ),
        _hand_package(KERNEL, "7-1", f"<format>{_ksyms('provides', 'a', 'b')}{decoy}</format>"),
    )
    packages, symbols = rpmindex._packages(xml, "u", QUERY)
    assert (KERNEL, "x86_64", "9-1") not in packages
    assert (KERNEL, "x86_64", "9-1") not in symbols
    assert symbols[(KMP, "x86_64", "1-1")] == {"ksym(default:a)": "1", "ksym(default:b)": "1"}
    assert symbols[(KERNEL, "x86_64", "6-1")] == {"ksym(default:a)": "1"}
    assert rpmindex.kernel_floor(symbols, (KMP, "x86_64", "1-1"), KERNEL) == "7-1"


def test_a_build_listed_twice_with_other_symbols_is_refused() -> None:
    xml = _hand_index(
        _hand_package(KMP, "1-1", f"<format>{_ksyms('requires', 'a')}</format>"),
        _hand_package(KERNEL, "5-1", f"<format>{_ksyms('provides', 'a')}</format>"),
        _hand_package(KERNEL, "5-1", "<format></format>"),
    )
    with pytest.raises(rpmindex.RpmIndexError, match=r"lists kernel-default 5-1 \(x86_64\) twice"):
        rpmindex._packages(xml, "u", QUERY)
    # The same listing twice is one build.
    same = _hand_index(
        _hand_package(KMP, "1-1", f"<format>{_ksyms('requires', 'a')}</format>"),
        _hand_package(KERNEL, "5-1", f"<format>{_ksyms('provides', 'a')}</format>"),
        _hand_package(KERNEL, "5-1", f"<format>{_ksyms('provides', 'a')}</format>"),
    )
    _, symbols = rpmindex._packages(same, "u", QUERY)
    assert symbols[(KERNEL, "x86_64", "5-1")] == {"ksym(default:a)": "1"}
