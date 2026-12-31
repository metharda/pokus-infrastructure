"""Tests for the lock checker (no network: every network function is replaced)."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any, BinaryIO

import collection_testlib
import pinka_image_files as image_files
import pytest
from retry_testlib import quick

from pinka_lockcheck import artifact, baseimage, checks, cli, devsetup, net, openpgp

INFRA = Path(__file__).resolve().parents[3]
KEYS = Path(__file__).resolve().parent / "test-keys"
ED25519 = "0C9588366CE49F1110F0765A2C8EF08BE65CD95B"
RSA2048 = "8B9D7CD7839090E0F289F83B6546D7A9D5156A80"
DIGEST = "sha256:" + "a" * 64


@pytest.fixture
def lock() -> dict[str, Any]:
    return checks.load(INFRA / "versions.lock.yml")


# --- OpenPGP ---------------------------------------------------------------------------


def test_fingerprints_of_armored_and_binary_keys() -> None:
    assert openpgp.primary_fingerprints((KEYS / "ed25519.asc").read_bytes()) == [ED25519]
    assert openpgp.primary_fingerprints((KEYS / "ed25519.gpg").read_bytes()) == [ED25519]
    assert openpgp.primary_fingerprints((KEYS / "rsa2048.asc").read_bytes()) == [RSA2048]


def test_several_keys_in_one_file() -> None:
    data = (KEYS / "ed25519.gpg").read_bytes() + openpgp.dearmor((KEYS / "rsa2048.asc").read_text())
    assert openpgp.primary_fingerprints(data) == [ED25519, RSA2048]
    armored = (KEYS / "ed25519.asc").read_bytes() + (KEYS / "rsa2048.asc").read_bytes()
    assert openpgp.primary_fingerprints(armored) == [ED25519, RSA2048]


def test_old_format_packet_headers() -> None:
    body = bytes([4]) + b"\x00" * 9
    old = bytes([0x80 | (6 << 2)]) + bytes([len(body)]) + body
    assert openpgp.primary_fingerprints(old) == [openpgp.fingerprint(body)]
    two_octet = bytes([0x80 | (6 << 2) | 1]) + len(body).to_bytes(2, "big") + body
    assert openpgp.primary_fingerprints(two_octet) == [openpgp.fingerprint(body)]


def test_v6_fingerprint_uses_sha256() -> None:
    body = bytes([6]) + b"\x00" * 4 + bytes([27]) + (32).to_bytes(4, "big") + b"\x01" * 32
    expected = hashlib.sha256(b"\x9b" + len(body).to_bytes(4, "big") + body).hexdigest().upper()
    assert openpgp.fingerprint(body) == expected


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not a key",
        (KEYS / "bad-base64.asc").read_bytes(),
        bytes([0xC6, 0x10, 4]),  # truncated body
        bytes([0xC6, 0x01, 3]),  # key version 3
    ],
)
def test_malformed_key_data(data: bytes) -> None:
    with pytest.raises(openpgp.OpenPGPError):
        openpgp.primary_fingerprints(data)


# --- schema and markers ------------------------------------------------------------------


def test_committed_lock_matches_its_schema(lock: dict[str, Any]) -> None:
    assert checks.schema_findings(lock) == []


@pytest.mark.parametrize(
    ("path", "value", "where"),
    [
        (("containers", "images", "grafana", "tag"), "latest", "containers.images.grafana.tag"),
        (
            ("containers", "images", "grafana", "digest"),
            "sha256:abc",
            "containers.images.grafana.digest",
        ),
        (
            ("binaries", "restic", "assets", "x86_64", "url"),
            "http://example.com/x",
            "binaries.restic.assets.x86_64.url",
        ),
        (
            ("containers", "target_images", "docker_host_web", "tag"),
            "latest",
            "containers.target_images.docker_host_web.tag",
        ),
        (
            ("repository_keys", "keys", "docker-deb", "fingerprint"),
            "9dc8",
            "repository_keys.keys.docker-deb.fingerprint",
        ),
        (
            ("ansible_collections", "collections", "community.general"),
            "13.x",
            "ansible_collections.collections.community.general",
        ),
    ],
)
def test_schema_rejects_bad_values(
    lock: dict[str, Any], path: tuple[str, ...], value: str, where: str
) -> None:
    node = lock
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    assert [f.where for f in checks.schema_findings(lock)] == [where]


PER_ARCH = {"x86_64": "1:6.0.7-ubuntu24.04-1", "aarch64": "1:6.0.7-ubuntu24.04-2"}


@pytest.mark.parametrize(
    ("component", "pin", "valid"),
    [
        ("incus", {"incus": PER_ARCH}, True),
        ("docker", {"docker-ce": PER_ARCH, "containerd.io": "2.3.6-1"}, True),
        ("incus", {"incus": {"x86_64": PER_ARCH["x86_64"]}}, False),  # one architecture
        (
            "incus",
            {"incus": {**PER_ARCH, "riscv64": "1"}},
            False,
        ),  # not an architecture of the lock
        ("incus", {"incus": {**PER_ARCH, "aarch64": "TODO(verify)"}}, False),
        ("incus", {"incus": {**PER_ARCH, "aarch64": "latest"}}, False),
        ("incus", {"incus": {}}, False),
        # The NVIDIA driver's GPU list belongs to one version: one for every architecture.
        (
            "nvidia_driver",
            {"nvidia-driver-580-open": {"x86_64": "580.1-0", "aarch64": "580.1-0"}},
            False,
        ),
        ("nvidia_driver", {"nvidia-driver-580-open": "580.1-0"}, True),
    ],
)
def test_schema_takes_a_version_per_architecture_except_for_the_driver(
    lock: dict[str, Any], component: str, pin: dict[str, Any], valid: bool
) -> None:
    lock["packages"][component]["ubuntu-24.04"] = pin
    expected = [] if valid else [f"packages.{component}.ubuntu-24.04"]
    assert [f.where for f in checks.schema_findings(lock)] == expected


@pytest.mark.parametrize(
    ("name", "valid"),
    [("nvidia-compute-G06", True), ("containerd.io", True), ("-x", False), ("a b", False)],
)
def test_schema_takes_rpm_package_names_with_capitals(
    lock: dict[str, Any], name: str, valid: bool
) -> None:
    for component in ("nvidia_driver", "docker"):
        lock["packages"][component]["el-9"] = {name: "1.0-1"}
    expected = [] if valid else ["packages.docker.el-9", "packages.nvidia_driver.el-9"]
    assert sorted(f.where for f in checks.schema_findings(lock)) == expected


def test_schema_rejects_unknown_keys(lock: dict[str, Any]) -> None:
    lock["containers"]["mirror"] = "x"
    lock["containers"]["images"]["grafana"]["pull_policy"] = "always"
    assert len(checks.schema_findings(lock)) == 2


def test_marker_findings() -> None:
    text = 'a: 1\nb: "TODO(verify)"\nc: <verify>\n# d\n'
    assert [f.where for f in checks.marker_findings(text)] == ["line 2", "line 3"]


def test_only_unverified_values_carry_the_marker() -> None:
    # lock-check counts a marker on any line; one in a comment would keep it red
    # after every value is verified.
    lines = (INFRA / "versions.lock.yml").read_text().splitlines()
    assert [
        n
        for n, line in enumerate(lines, 1)
        if line.lstrip().startswith("#") and checks.MARKER_RE.search(line)
    ] == []


# --- network checks with fakes -------------------------------------------------------------


def image_doc(**entry: str) -> dict[str, Any]:
    base = {
        "image": "docker.io/library/x",
        "tag": "1.0",
        "digest": DIGEST,
        "platforms": ["linux/amd64"],
    }
    return {"containers": {"images": {"x": {**base, **entry}}}}


def test_container_digest_and_moved_tag() -> None:
    assert checks.container_findings(image_doc(), lambda image, ref: DIGEST) == []
    moved = checks.container_findings(
        image_doc(), lambda image, ref: DIGEST if ref == DIGEST else "sha256:" + "b" * 64
    )
    assert [(f.severity, f.where) for f in moved] == [("warning", "containers.images.x")]


def test_missing_digest_and_registry_errors() -> None:
    missing = checks.container_findings(image_doc(), lambda image, ref: None)
    assert [f.severity for f in missing] == ["error"]

    def failing(image: str, ref: str) -> str:
        raise net.FetchError("HTTP 500")

    assert "registry request failed" in checks.container_findings(image_doc(), failing)[0].message


def test_image_sizes_sum_the_layers_of_each_platform() -> None:
    index = {
        "manifests": [
            {"platform": {"os": "linux", "architecture": "amd64"}, "digest": "sha256:amd"},
            {
                "platform": {"os": "linux", "architecture": "arm64", "variant": "v8"},
                "digest": "sha256:arm",
            },
            {"platform": {"os": "unknown", "architecture": "unknown"}, "digest": "sha256:att"},
        ]
    }
    manifests = {
        "sha256:amd": {"layers": [{"size": 100}, {"size": 20}]},
        "sha256:arm": {"layers": [{"size": 90}]},
    }
    asked: list[str] = []

    def fetch(image: str, path: str) -> tuple[dict[str, str], Any]:
        asked.append(image)
        reference = path.removeprefix("manifests/")
        return {}, index if reference == DIGEST else manifests[reference]

    sizes = net.image_sizes("ghcr.io/example-org/x", DIGEST, fetch)
    assert sizes == {"linux/amd64": 120, "linux/arm64": 90}
    assert set(asked) == {"ghcr.io/example-org/x"}


def test_docker_hub_sizes_come_from_its_mirror_first_and_then_from_docker_hub() -> None:
    asked: list[str] = []

    def fetch(image: str, path: str) -> tuple[dict[str, str], Any]:
        asked.append(image)
        if image.startswith("mirror.gcr.io/") and path == f"manifests/{DIGEST}":
            raise net.FetchError("HTTP 404")
        if path == f"manifests/{DIGEST}":
            return {}, {
                "manifests": [
                    {"platform": {"os": "linux", "architecture": "amd64"}, "digest": "sha256:c"}
                ]
            }
        return {}, {"layers": [{"size": 7}]}

    assert net.image_sizes("docker.io/library/x", DIGEST, fetch) == {"linux/amd64": 7}
    assert asked == ["mirror.gcr.io/library/x", "docker.io/library/x", "docker.io/library/x"]
    assert net.size_sources("public.ecr.aws/docker/library/python") == [
        "public.ecr.aws/docker/library/python",
        "mirror.gcr.io/library/python",
    ]
    assert net.size_sources("ghcr.io/google/cadvisor") == ["ghcr.io/google/cadvisor"]
    with pytest.raises(net.FetchError, match="multi-platform"):
        net.image_sizes("ghcr.io/example-org/x", DIGEST, lambda image, path: ({}, {"layers": []}))


def test_recorded_sizes_are_checked_against_the_manifests() -> None:
    doc = image_doc()
    doc["containers"]["images"]["x"]["sizes"] = {"linux/amd64": 120}
    assert checks.size_findings(doc, lambda image, digest: {"linux/amd64": 120}) == []
    wrong = checks.size_findings(doc, lambda image, digest: {"linux/amd64": 121})
    assert [(f.severity, f.where) for f in wrong] == [("error", "containers.images.x.sizes")]
    assert "recorded 120, the manifest says 121" in wrong[0].message
    missing = checks.size_findings(doc, lambda image, digest: {"linux/arm64": 1})
    assert "the index has no linux/amd64 image" in missing[0].message

    def failing(image: str, digest: str) -> dict[str, int]:
        raise net.FetchError("HTTP 500")

    assert "registry request failed" in checks.size_findings(doc, failing)[0].message


def test_every_lab_image_records_its_sizes(lock: dict[str, Any]) -> None:
    for name, entry in lock["containers"]["images"].items():
        assert set(entry["sizes"]) == set(entry["platforms"]), name
        assert all(size > 1_000_000 for size in entry["sizes"].values()), name


def test_target_and_ci_images_are_checked_too() -> None:
    doc = image_doc()
    doc["containers"]["target_images"] = {"web": doc["containers"]["images"]["x"]}
    doc["containers"]["ci_images"] = {"base": doc["containers"]["images"]["x"]}
    findings = checks.container_findings(doc, lambda image, ref: None)
    assert [f.where for f in findings] == [
        "containers.images.x",
        "containers.target_images.web",
        "containers.ci_images.base",
    ]


def test_committed_target_images_and_agent_package(lock: dict[str, Any]) -> None:
    targets = lock["containers"]["target_images"]
    assert targets, "the docker-host blueprint needs a pinned image"
    for entry in targets.values():
        assert entry["digest"].startswith("sha256:")
        assert entry["tag"] != "latest"
    agent = lock["binaries"]["otelcol_contrib"]
    assert agent["format"] == "deb"
    assert sorted(agent["assets"]) == ["aarch64", "x86_64"]
    assert all(a["url"].endswith(".deb") for a in agent["assets"].values())


def test_unverified_images_are_skipped() -> None:
    def never(image: str, ref: str) -> str:
        raise AssertionError("must not be called")

    assert checks.container_findings(image_doc(digest="TODO(verify)"), never) == []


def test_binary_checksums(lock: dict[str, Any]) -> None:
    expected = {url: sha for _, url, sha in checks._binary_assets(lock)}
    assert checks.binary_findings(lock, expected.__getitem__) == []
    broken = copy.deepcopy(lock)
    broken["binaries"]["quarto"]["assets"]["aarch64"]["sha256"] = "0" * 64
    findings = checks.binary_findings(broken, expected.__getitem__)
    assert [f.where for f in findings] == ["binaries.quarto.assets.aarch64"]


def binary_doc(fmt: str = "binary", sha256: str | None = None) -> dict[str, Any]:
    content = b"#!/bin/sh\nexit 0\n"
    digest = sha256 or hashlib.sha256(content).hexdigest()
    asset = {"url": "https://example.com/tool", "sha256": digest}
    return {
        "binaries": {"tool": {"format": fmt, "assets": {"x86_64": asset, "aarch64": asset}}},
        "_content": content,
    }


def fake_downloader(content: bytes) -> checks.Downloader:
    def download(url: str, out: Any) -> str:
        out.write(content)
        return hashlib.sha256(content).hexdigest()

    return download


def test_fetch_binary_installs_verified_executables(tmp_path: Path) -> None:
    doc = binary_doc()
    dest = tmp_path / "bin" / "tool"
    digest = checks.fetch_binary(
        doc, "tool", dest, machine="arm64", downloader=fake_downloader(doc["_content"])
    )
    assert dest.read_bytes() == doc["_content"]
    assert dest.stat().st_mode & 0o777 == 0o755
    assert digest == doc["binaries"]["tool"]["assets"]["aarch64"]["sha256"]
    assert sorted(p.name for p in dest.parent.iterdir()) == ["tool"]


@pytest.mark.parametrize(
    ("doc", "name", "machine", "message"),
    [
        (binary_doc(), "other", "x86_64", "no binary"),
        (binary_doc("tar.gz"), "tool", "x86_64", "a tar.gz archive: name its executable"),
        (binary_doc("deb"), "tool", "x86_64", "not a single binary or a tar.gz archive"),
        (binary_doc("bzip2"), "tool", "x86_64", "not a single binary or a tar.gz archive"),
        (binary_doc(), "tool", "riscv64", "no asset for riscv64"),
        (binary_doc(sha256="TODO(verify)"), "tool", "x86_64", "not verified"),
        (binary_doc(sha256="0" * 64), "tool", "x86_64", "sha256 is"),
    ],
)
def test_fetch_binary_refuses(
    tmp_path: Path, doc: dict[str, Any], name: str, machine: str, message: str
) -> None:
    dest = tmp_path / "tool"
    dest.write_bytes(b"old")
    with pytest.raises(checks.FetchRefusedError, match=message):
        checks.fetch_binary(
            doc, name, dest, machine=machine, downloader=fake_downloader(doc["_content"])
        )
    assert dest.read_bytes() == b"old"  # never replaced by unverified content
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tool"]


Member = tuple[str, bytes | None, str | None]


def tar_gz(members: list[Member]) -> bytes:
    """A tar.gz of ``(name, content, link target)``: a file, a symlink or a directory."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content, link in members:
            info = tarfile.TarInfo(name)
            if link is not None:
                info.type, info.linkname = tarfile.SYMTYPE, link
                tar.addfile(info)
            elif content is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size, info.mode = len(content), 0o755
                tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def archive_doc(archive: bytes, sha256: str | None = None) -> dict[str, Any]:
    digest = sha256 or hashlib.sha256(archive).hexdigest()
    asset = {"url": "https://example.com/tool.tar.gz", "sha256": digest}
    return {"binaries": {"tool": {"format": "tar.gz", "assets": {"x86_64": asset}}}}


UV_LIKE: list[Member] = [
    ("uv-x86_64-unknown-linux-gnu", None, None),
    ("uv-x86_64-unknown-linux-gnu/uv", b"uv binary", None),
    ("uv-x86_64-unknown-linux-gnu/uvx", b"uvx binary", None),
]


def test_fetch_binary_installs_the_executable_of_an_archive(tmp_path: Path) -> None:
    archive = tar_gz(UV_LIKE)
    dest = tmp_path / "tools" / "uv"
    digest = checks.fetch_binary(
        archive_doc(archive),
        "tool",
        dest,
        member="uv",
        machine="x86_64",
        downloader=fake_downloader(archive),
    )
    assert digest == hashlib.sha256(archive).hexdigest()
    assert dest.read_bytes() == b"uv binary"
    assert dest.stat().st_mode & 0o777 == 0o755
    assert sorted(p.name for p in dest.parent.iterdir()) == ["uv"]  # no download left behind


@pytest.mark.parametrize(
    ("members", "sha256", "message"),
    [
        (UV_LIKE, "0" * 64, "sha256 is"),
        (UV_LIKE[:1], None, "0 member"),
        ([*UV_LIKE, ("other/uv", b"second", None)], None, "2 member"),
        ([("top/uv", None, "/usr/bin/uv")], None, "link or directory"),
        ([("top/uv", None, None)], None, "link or directory"),
    ],
)
def test_fetch_binary_refuses_an_archive(
    tmp_path: Path,
    members: list[Member],
    sha256: str | None,
    message: str,
) -> None:
    archive = tar_gz(members)
    dest = tmp_path / "uv"
    dest.write_bytes(b"old")
    with pytest.raises(checks.FetchRefusedError, match=message):
        checks.fetch_binary(
            archive_doc(archive, sha256),
            "tool",
            dest,
            member="uv",
            machine="x86_64",
            downloader=fake_downloader(archive),
        )
    assert dest.read_bytes() == b"old"  # never replaced by unverified content
    assert sorted(p.name for p in tmp_path.iterdir()) == ["uv"]


def test_the_pinned_uv_is_installed_like_bootstrap_does() -> None:
    # make setup installs the uv of versions.lock.yml (for uv sync when the
    # uv on PATH is another version, and for the V6 tests) with bootstrap's
    # checksum-verified install_uv, which needs no Python environment.
    makefile = (INFRA / "Makefile").read_text(encoding="utf-8")
    rule = makefile[makefile.index("$(UV_PINNED): ") :].split("\n\n", 1)[0]
    assert rule.startswith("$(UV_PINNED): bootstrap/lib/pins.sh bootstrap/lib/tooling.sh\n")
    assert 'install_uv "$$1"' in rule
    assert "UV_PINNED := $(CURDIR)/$(BUILD)/tools/uv" in makefile  # absolute
    assert "export PINKA_UV := $(UV_PINNED)" in makefile
    entry = checks.load(INFRA / "versions.lock.yml")["binaries"]["uv"]
    assert entry["format"] == "tar.gz"


# --- the collections of make setup: Galaxy, or a release package ---------------------------


GALAXY_BIN = Path(sys.executable).parent / "ansible-galaxy"
DEMO = "pinkatest.demo"
DEMO_URL = "https://galaxy.example.com/download/pinkatest-demo-1.0.0.tar.gz"
DEMO_FILE = "pinkatest-demo-1.0.0.tar.gz"


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port  # closed again: nothing listens there


def galaxy_env(tmp_path: Path) -> dict[str, str]:
    return {
        **os.environ,
        "ANSIBLE_HOME": str(tmp_path / "ansible-home"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


@pytest.fixture
def demo(tmp_path: Path) -> dict[str, Any]:
    """A collection built by ansible-galaxy, its lock pin and its requirements."""
    env = galaxy_env(tmp_path)
    source = tmp_path / "source"
    subprocess.run(  # noqa: S603 - the venv's ansible-galaxy
        [str(GALAXY_BIN), "collection", "init", DEMO, "--init-path", str(source)],
        check=True,
        capture_output=True,
        env=env,
    )
    # An internal relative link, as community.general links its test scripts.
    shippable = source / "pinkatest" / "demo" / "tests" / "utils" / "shippable"
    shippable.mkdir(parents=True)
    (shippable / "remote.sh").write_text("#!/bin/sh\necho remote\n", encoding="utf-8")
    (shippable / "aix.sh").symlink_to("remote.sh")
    dist = tmp_path / "dist"
    subprocess.run(  # noqa: S603 - the venv's ansible-galaxy
        [
            str(GALAXY_BIN),
            "collection",
            "build",
            str(source / "pinkatest" / "demo"),
            "--output-path",
            str(dist),
        ],
        check=True,
        capture_output=True,
        env=env,
    )
    tarball = dist / "pinkatest-demo-1.0.0.tar.gz"
    content = tarball.read_bytes()
    requirements = tmp_path / "requirements.yml"
    requirements.write_text(
        f'collections:\n  - name: {DEMO}\n    version: "1.0.0"\n', encoding="utf-8"
    )
    doc = {
        "ansible_collections": {
            "collections": {DEMO: "1.0.0"},
            "artifacts": {
                DEMO: {
                    "url": DEMO_URL,
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "size": len(content),
                }
            },
        }
    }
    return {"doc": doc, "content": content, "requirements": requirements, "env": env}


def recorder(calls: list[list[str]]) -> devsetup.Runner:
    def run(argv: Any) -> int:
        calls.append([str(a) for a in argv])
        return 0

    return run


def run_galaxy(env: dict[str, str]) -> Any:
    def run(argv: Any) -> int:
        command = [str(GALAXY_BIN), *list(argv)[1:]]
        done = subprocess.run(  # noqa: S603 - the venv's ansible-galaxy
            command, check=False, env=env, stdin=subprocess.DEVNULL
        )
        return done.returncode

    return run


def package_tree(tmp_path: Path, content: bytes) -> Path:
    """An unpacked release package holding only the demo artifact."""
    root = tmp_path / "package"
    (root / "release" / "collections").mkdir(parents=True)
    (root / "release" / "collections" / DEMO_FILE).write_bytes(content)
    return root


def test_galaxy_unreachable_installs_from_a_release_package(
    tmp_path: Path, demo: dict[str, Any]
) -> None:
    # Galaxy does not answer (nothing listens on its port): setup takes the
    # artifact from the release package, compares it with the lock's pin,
    # checks it, installs it, and ansible-galaxy verifies it.
    dest = tmp_path / "collections"
    log: list[str] = []
    installed = devsetup.install_collections(
        demo["doc"],
        demo["requirements"],
        dest,
        tmp_path / "downloads",
        galaxy="ansible-galaxy",
        package=str(package_tree(tmp_path, demo["content"])),
        server=f"https://127.0.0.1:{closed_port()}",
        run=run_galaxy(demo["env"]),
        policy=quick(log),
    )
    assert installed == devsetup.Installed("package", [])
    # Asked three times before the package is taken, every attempt logged.
    asked = [line for line in log if " answering: attempt " in line]
    assert [line.split(": attempt ")[1][:6] for line in asked] == ["1 of 3"] * 2 + [
        "2 of 3"
    ] * 2 + ["3 of 3"] * 2
    assert (dest / "ansible_collections" / "pinkatest" / "demo" / "FILES.json").is_file()
    verify = subprocess.run(  # noqa: S603 - the venv's ansible-galaxy
        [
            str(GALAXY_BIN),
            "collection",
            "verify",
            "--offline",
            "-r",
            str(demo["requirements"]),
            "-p",
            str(dest),
        ],
        capture_output=True,
        text=True,
        check=False,
        env=demo["env"],
        stdin=subprocess.DEVNULL,
    )
    assert verify.returncode == 0, verify.stdout + verify.stderr


@pytest.mark.parametrize("case", ["tampered", "unpinned", "missing", "no package"])
def test_without_galaxy_only_a_package_matching_the_pins_installs(
    tmp_path: Path, demo: dict[str, Any], case: str
) -> None:
    doc = copy.deepcopy(demo["doc"])
    content = demo["content"]
    message = {
        "tampered": (
            r"differs from the lock's pin \(not retried\): expected sha256 \w+ and size \d+,"
            r" actual sha256 \w+ and size \d+"
        ),
        "unpinned": "has no verified pin in versions.lock.yml",
        "missing": f"no artifact of {DEMO} 1.0.0",
        "no package": "Galaxy is unreachable .* and no release package was given",
    }[case]
    if case == "tampered":
        content = content + b"x"
    elif case == "unpinned":
        doc["ansible_collections"]["artifacts"][DEMO]["sha256"] = "TODO(verify)"
    package = package_tree(tmp_path, content)
    if case == "missing":
        (package / "release" / "collections" / DEMO_FILE).unlink()
    calls: list[list[str]] = []
    dest = tmp_path / "collections"
    with pytest.raises(checks.FetchRefusedError, match=message):
        devsetup.install_collections(
            doc,
            demo["requirements"],
            dest,
            tmp_path / "downloads",
            galaxy="ansible-galaxy",
            package=None if case == "no package" else str(package),
            reachable=lambda url: False,
            run=recorder(calls),
            policy=quick(),
        )
    assert calls == []  # nothing was installed
    assert not dest.exists()


SERVER = "https://galaxy.example.com"
VERSION_URL = f"{SERVER}/api/v3/collections/pinkatest/demo/versions/1.0.0/"


def galaxy(
    content: bytes,
    fetched: list[str],
    *,
    claimed: str | None = None,
    first: dict[str, list[bytes | Exception]] | None = None,
) -> Any:
    """Galaxy's API with the demo collection, as ``make setup`` asks it.

    Args:
        content: The demo artifact.
        fetched: Receives every URL asked for.
        claimed: The sha256 Galaxy publishes (the content's by default).
        first: Answers given before the real one, per URL: content returned
            or an error raised.
    """
    queued = {url: list(answers) for url, answers in (first or {}).items()}

    def fetch(url: str) -> bytes:
        fetched.append(url)
        if queued.get(url):
            answer = queued[url].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if url == f"{SERVER}/api/":
            return json.dumps({"available_versions": {"v3": "v3/"}}).encode()
        if url == VERSION_URL:
            sha256 = claimed or hashlib.sha256(content).hexdigest()
            body = {"download_url": f"/download/{DEMO_FILE}", "artifact": {"sha256": sha256}}
            return json.dumps(body).encode()
        if url == DEMO_URL:
            return content
        raise net.FetchError(f"{url}: HTTP 404")

    return fetch


def from_galaxy(
    tmp_path: Path, demo: dict[str, Any], fetch: Any, calls: list[list[str]], **kwargs: Any
) -> devsetup.Installed:
    """make setup's install while Galaxy (the fake one) answers."""
    return devsetup.install_collections(
        kwargs.pop("doc", demo["doc"]),
        demo["requirements"],
        tmp_path / "collections",
        tmp_path / "downloads",
        galaxy="ansible-galaxy",
        server=SERVER,
        reachable=lambda url: url == f"{SERVER}/api/",
        fetch=fetch,
        run=recorder(calls),
        **kwargs,
    )


def test_the_demo_artifact_carries_an_internal_link(demo: dict[str, Any]) -> None:
    # What the tests below check: ansible-galaxy kept the link as a link.
    with tarfile.open(fileobj=io.BytesIO(demo["content"]), mode="r:gz") as tar:
        link = tar.getmember("tests/utils/shippable/aix.sh")
    assert link.issym() and link.linkname == "remote.sh"
    assert artifact.check(DEMO, "1.0.0", demo["content"])["name"] == "demo"


def test_galaxy_reachable_downloads_checks_and_installs_offline(
    tmp_path: Path, demo: dict[str, Any]
) -> None:
    # The artifact comes from Galaxy's API, asked the way ansible-galaxy does
    # (pinka_lockcheck.lockcollections); ansible-galaxy only installs it offline.
    calls: list[list[str]] = []
    fetched: list[str] = []
    source = from_galaxy(
        tmp_path,
        demo,
        galaxy(demo["content"], fetched),
        calls,
        package=str(tmp_path / "unused"),  # never read while Galaxy answers
        policy=quick(),
    )
    assert source == devsetup.Installed("galaxy", [])
    assert fetched == [f"{SERVER}/api/", VERSION_URL, DEMO_URL]
    install = ["collection", "install", "--force", "--offline", "--no-deps"]
    tarball = str(tmp_path / "downloads" / "galaxy" / DEMO_FILE)
    assert calls == [["ansible-galaxy", *install, "-p", str(tmp_path / "collections"), tarball]]


@pytest.mark.parametrize(
    "first",
    [
        [net.FetchError("HTTP 503", transient=True)],
        [b"{}", b"not json"],  # malformed: no download_url, then not JSON
        [net.FetchError("connection reset", transient=True), b"[]"],
    ],
    ids=["503", "malformed", "reset-then-list"],
)
def test_a_transport_error_or_a_malformed_answer_is_asked_again(
    tmp_path: Path, demo: dict[str, Any], first: list[bytes | Exception]
) -> None:
    calls: list[list[str]] = []
    fetched: list[str] = []
    log: list[str] = []
    waits: list[float] = []
    fetch = galaxy(demo["content"], fetched, first={VERSION_URL: first})
    source = from_galaxy(tmp_path, demo, fetch, calls, policy=quick(log, waits))
    assert source == devsetup.Installed("galaxy", [])
    assert fetched.count(VERSION_URL) == len(first) + 1
    assert waits == [5.0, 15.0][: len(first)]  # increasing delays
    failed = [
        line for line in log if line.startswith(f"Galaxy: GET {VERSION_URL}") and "failed" in line
    ]
    assert len(failed) == len(first)
    assert f"Galaxy: GET {VERSION_URL}: attempt {len(first) + 1} of 3" in log
    assert len(calls) == 1  # installed once, after the answer came


def test_three_failed_attempts_install_nothing(tmp_path: Path, demo: dict[str, Any]) -> None:
    calls: list[list[str]] = []
    fetched: list[str] = []
    log: list[str] = []
    error = net.FetchError(f"{DEMO_URL}: HTTP 502", transient=True)
    fetch = galaxy(demo["content"], fetched, first={DEMO_URL: [error] * 3})
    with pytest.raises(checks.FetchRefusedError, match=r"Galaxy: .*HTTP 502"):
        from_galaxy(tmp_path, demo, fetch, calls, policy=quick(log))
    assert fetched.count(DEMO_URL) == 3
    assert log[-1] == f"Galaxy: download {DEMO_URL}: attempt 3 of 3 failed: {error}; none left"
    assert calls == []  # nothing was installed


@pytest.mark.parametrize("status", ["HTTP 404", "certificate refused"])
def test_any_other_error_stops_at_once(tmp_path: Path, demo: dict[str, Any], status: str) -> None:
    calls: list[list[str]] = []
    fetched: list[str] = []
    fetch = galaxy(demo["content"], fetched, first={DEMO_URL: [net.FetchError(status)]})
    with pytest.raises(checks.FetchRefusedError, match=status):
        from_galaxy(tmp_path, demo, fetch, calls, policy=quick())
    assert fetched.count(DEMO_URL) == 1
    assert calls == []


def test_a_sha256_that_differs_from_galaxys_is_not_retried(
    tmp_path: Path, demo: dict[str, Any]
) -> None:
    calls: list[list[str]] = []
    fetched: list[str] = []
    actual = hashlib.sha256(demo["content"]).hexdigest()
    fetch = galaxy(demo["content"], fetched, claimed="0" * 64)
    message = f"not retried\\): expected {'0' * 64}, actual {actual}"
    with pytest.raises(checks.FetchRefusedError, match=message):
        from_galaxy(tmp_path, demo, fetch, calls, policy=quick())
    assert fetched.count(DEMO_URL) == 1
    assert calls == []


@pytest.mark.parametrize("how", ["absolute", "escaping"])
def test_a_refused_artifact_from_galaxy_installs_nothing(
    tmp_path: Path, demo: dict[str, Any], how: str
) -> None:
    linkname = "/etc/passwd" if how == "absolute" else "../../outside.sh"
    bad = collection_testlib.artifact(
        DEMO, "1.0.0", {"README.md": b"demo"}, links={"tests/link.sh": linkname}
    )
    # Pinned as it is, so only the artifact check can refuse it.
    doc = copy.deepcopy(demo["doc"])
    doc["ansible_collections"]["artifacts"][DEMO].update(
        sha256=hashlib.sha256(bad).hexdigest(), size=len(bad)
    )
    calls: list[list[str]] = []
    with pytest.raises(checks.FetchRefusedError, match="the artifact is refused"):
        from_galaxy(tmp_path, demo, galaxy(bad, []), calls, doc=doc, policy=quick())
    assert calls == []  # nothing was installed


def test_the_collection_artifacts_are_checked_by_lock_check(lock: dict[str, Any]) -> None:
    # make lock-check downloads every locked collection's artifact like the
    # binaries. Galaxy's artifact and its sha256 are the only pins: no
    # GitHub-archive fallback is left.
    wheres = [where for where, _, _ in checks._binary_assets(lock)]
    section = lock["ansible_collections"]
    assert [w for w in wheres if w.startswith("ansible_collections.")] == [
        f"ansible_collections.artifacts.{name}" for name in section["artifacts"]
    ]
    assert set(section) == {"verified_on", "source", "collections", "artifacts"}


@pytest.mark.parametrize("pinned", [True, False])
def test_from_galaxy_the_artifact_must_match_its_pin(
    tmp_path: Path, demo: dict[str, Any], pinned: bool
) -> None:
    # A pinned collection's Galaxy artifact must have the pinned sha256 and
    # size; one not pinned yet (a maintainer pinning an upgrade) installs
    # after its check and is named.
    doc = copy.deepcopy(demo["doc"])
    entry = doc["ansible_collections"]["artifacts"][DEMO]
    if pinned:
        entry["sha256"] = "0" * 64
    else:
        entry.update(url="TODO(verify)", sha256="TODO(verify)")
    calls: list[list[str]] = []
    fetch = galaxy(demo["content"], [])
    if pinned:
        with pytest.raises(checks.FetchRefusedError, match="differs from the lock's pin"):
            from_galaxy(tmp_path, demo, fetch, calls, doc=doc, policy=quick())
        assert calls == []  # nothing was installed
    else:
        installed = from_galaxy(tmp_path, demo, fetch, calls, doc=doc, policy=quick())
        assert installed == devsetup.Installed("galaxy", [f"{DEMO} 1.0.0"])


def test_every_locked_collection_has_exactly_one_artifact(lock: dict[str, Any]) -> None:
    assert checks.collection_findings(lock) == []
    section = lock["ansible_collections"]
    broken = {
        "ansible_collections": {
            "collections": {**section["collections"], "community.extra": "1.0.0"},
            "artifacts": {
                **section["artifacts"],
                "community.stray": section["artifacts"]["ansible.posix"],
            },
        }
    }
    found = [(f.where, f.message) for f in checks.collection_findings(broken)]
    assert found == [
        ("ansible_collections.artifacts.community.extra", "a locked collection has no artifact"),
        ("ansible_collections.artifacts.community.stray", "an artifact of a collection not locked"),
    ]


def test_fetch_command_reports_refusals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(
        [
            "fetch",
            "quarto",
            "--dest",
            str(tmp_path / "q"),
            "--lock",
            str(INFRA / "versions.lock.yml"),
        ]
    )
    assert code == 1
    assert "a tar.gz archive: name its executable" in capsys.readouterr().err


def test_key_fingerprints() -> None:
    doc = {
        "repository_keys": {
            "keys": {"k": {"urls": ["https://example.com/k"], "fingerprint": ED25519}}
        }
    }
    good = (KEYS / "ed25519.asc").read_bytes()
    other = (KEYS / "rsa2048.asc").read_bytes()
    assert checks.key_findings(doc, lambda url: good) == []
    assert RSA2048 in checks.key_findings(doc, lambda url: other)[0].message
    both = checks.key_findings(doc, lambda url: good + other)
    assert ED25519 in both[0].message
    assert RSA2048 in both[0].message
    assert checks.key_findings(doc, lambda url: b"junk")[0].severity == "error"


# --- registry client -----------------------------------------------------------------------


def test_image_ref_and_challenge() -> None:
    ref = net.ImageRef.parse("docker.io/library/postgres")
    assert (ref.registry, ref.repository, ref.api_host) == (
        "docker.io",
        "library/postgres",
        "registry-1.docker.io",
    )
    assert net.ImageRef.parse("ghcr.io/google/cadvisor").api_host == "ghcr.io"
    with pytest.raises(ValueError, match="registry host"):
        net.ImageRef.parse("postgres")
    challenge = net.parse_challenge(
        'Bearer realm="https://auth.example.com/token",service="registry.example.com"'
    )
    assert challenge == {
        "realm": "https://auth.example.com/token",
        "service": "registry.example.com",
    }
    with pytest.raises(net.FetchError):
        net.parse_challenge('Basic realm="x"')


def test_retry_after() -> None:
    assert net.retry_after("3", 1) == 3
    assert net.retry_after(None, 1) == 5
    assert net.retry_after(None, 3) == 20
    assert net.retry_after("1000", 1) == net.RATE_LIMIT_MAX_WAIT
    assert net.retry_after("soon", 2) == 10


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        super().__init__(body)
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value


def http_error(url: str, code: int, headers: dict[str, str]) -> urllib.error.HTTPError:
    message = Message()
    for key, value in headers.items():
        message[key] = value
    return urllib.error.HTTPError(url, code, "error", message, io.BytesIO())


def test_manifest_digest_token_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        auth = request.get_header("Authorization")
        calls.append((request.get_method(), request.full_url, auth))
        if request.full_url.startswith("https://auth.example.com/"):
            assert "scope=repository%3Aorg%2Fimg%3Apull" in request.full_url
            return FakeResponse(b'{"token": "t0k"}')
        if auth is None:
            raise http_error(
                request.full_url,
                401,
                {"WWW-Authenticate": 'Bearer realm="https://auth.example.com/token",service="reg"'},
            )
        if request.full_url.endswith("/manifests/missing"):
            raise http_error(request.full_url, 404, {})
        return FakeResponse(headers={"Docker-Content-Digest": DIGEST})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert net.manifest_digest("registry.example.com/org/img", "1.0") == DIGEST
    assert [c[0] for c in calls] == ["HEAD", "GET", "HEAD"]
    assert calls[-1][2] == "Bearer t0k"
    assert net.manifest_digest("registry.example.com/org/img", "missing") is None


def test_manifest_digest_backs_off_on_rate_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [429, 429, 200]
    waits: list[float] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        code = answers.pop(0)
        if code == 429:
            raise http_error(request.full_url, 429, {"Retry-After": "2"})
        return FakeResponse(headers={"Docker-Content-Digest": DIGEST})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("pinka_lockcheck.net.time.sleep", waits.append)
    assert net.manifest_digest("registry.example.com/org/img", "1.0") == DIGEST
    assert waits == [2.0, 2.0]


def test_non_https_urls_are_refused() -> None:
    with pytest.raises(net.FetchError, match="non-https"):
        net.download("http://example.com/key")


def test_an_answer_redirected_to_plain_http_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        response = FakeResponse(b"what a plain-HTTP server says")
        response.url = request.full_url.replace("https://", "http://")  # type: ignore[attr-defined]
        return response

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(
        net.FetchError, match=r"redirect of https://example\.com/key to a non-https"
    ):
        net.download("https://example.com/key")


# --- command line ---------------------------------------------------------------------------


def test_offline_check_reports_markers(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(["check", "--offline", "--lock", str(INFRA / "versions.lock.yml")])
    out = capsys.readouterr()
    markers = checks.marker_findings((INFRA / "versions.lock.yml").read_text())
    assert code == (1 if markers else 0)
    assert f"lock-check (offline): {len(markers)} error(s)" in out.err


def test_the_check_without_markers_passes_the_committed_lock_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    lock = str(INFRA / "versions.lock.yml")
    args = ["check", "--offline", "--skip-markers", "--summary", str(summary), "--lock", lock]
    assert cli.main(args) == 0
    out = capsys.readouterr()
    line = "lock-check (offline; markers left to the marker check): 0 error(s), 0 warning(s)"
    assert "unverified value" not in out.out
    assert line in out.err
    assert summary.read_text() == f"### lock-check warnings\n\n{line}\n\n- none\n\n"


def test_the_job_summary_lists_the_warnings_and_errors_still_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = [
        checks.Finding(
            checks.WARNING, "containers.images.x", "tag 1.0 now points to another digest"
        ),
        checks.Finding(checks.ERROR, "binaries.y", "sha256 differs"),
    ]
    monkeypatch.setattr(checks, "gpu_coverage_findings", lambda doc: found)
    summary = tmp_path / "summary.md"
    summary.write_text("earlier steps' summary\n")
    lock = str(INFRA / "versions.lock.yml")
    args = ["check", "--offline", "--skip-markers", "--summary", str(summary), "--lock", lock]
    assert cli.main(args) == 1
    text = summary.read_text()
    assert text.startswith("earlier steps' summary\n### lock-check warnings\n")
    assert "- `warning: containers.images.x: tag 1.0 now points to another digest`" in text
    assert "sha256 differs" not in text
    assert ": 1 error(s), 1 warning(s)" in text


def test_the_markers_pass_at_or_below_the_recorded_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = tmp_path / "versions.lock.yml"
    lock.write_text('a: "TODO(verify)"\nb: 1\nc: {x: "TODO(verify)", y: "TODO(verify)"}\n')
    count = tmp_path / "marker-count"
    results = {}
    for allowed in (3, 2, 1):
        count.write_text(f"# How many may remain.\n{allowed}\n")
        results[allowed] = cli.main(["markers", "--lock", str(lock), "--allowed", str(count)])
    assert results == {3: 0, 2: 0, 1: 1}
    out = capsys.readouterr()
    assert out.out.count("line 1: unverified value") == 3
    assert out.out.count("line 3: unverified value") == 3
    assert "error" not in out.out
    assert f"lower the count in {count} to 2 in the same commit" in out.err
    assert "more than 1: verify the new markers, or raise the count in the same commit" in out.err


@pytest.mark.parametrize(
    "text", ["", "# a comment only\n", "1\n2\n", "two\n", "-1\n", "1.5\n", "\u0662\u0664\n"]
)
def test_the_recorded_count_is_one_whole_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    lock = tmp_path / "versions.lock.yml"
    lock.write_text("a: 1\n")
    count = tmp_path / "marker-count"
    count.write_text(text)
    with pytest.raises(ValueError, match="expected one line with the count"):
        cli.read_allowed(count)
    assert cli.main(["markers", "--lock", str(lock), "--allowed", str(count)]) == 2
    assert "expected one line with the count" in capsys.readouterr().err


def test_the_recorded_count_is_the_locks_marker_count() -> None:
    # Verifying a marker lowers tools/lockcheck/marker-count in the same
    # commit; adding one raises it, visibly.
    allowed = cli.read_allowed(INFRA / "tools/lockcheck/marker-count")
    markers = checks.marker_findings((INFRA / "versions.lock.yml").read_text(encoding="utf-8"))
    assert allowed == len(markers)


def test_a_missing_count_file_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = tmp_path / "versions.lock.yml"
    lock.write_text("a: 1\n")
    missing = tmp_path / "marker-count"
    assert cli.main(["markers", "--lock", str(lock), "--allowed", str(missing)]) == 2
    assert "No such file" in capsys.readouterr().err


def test_validate_pairs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    schema = INFRA / "preflight/schema/support-matrix.schema.json"
    good = f"{INFRA / 'preflight/support-matrix.yml'}={schema}"
    assert cli.main(["validate", good]) == 0
    bad = tmp_path / "matrix.yml"
    bad.write_text("schema_version: 2\n")
    assert cli.main(["validate", f"{bad}={schema}"]) == 1
    assert "schema_version" in capsys.readouterr().out
    assert cli.main(["validate", "no-schema-given"]) == 2


def test_todos_scans_tracked_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)  # noqa: S603, S607 - fixed argv
    (tmp_path / "a.yml").write_text('x: "TODO(verify)"\n')
    (tmp_path / "skip").mkdir()
    (tmp_path / "skip" / "b.md").write_text("TODO(verify) in prose\n")
    (tmp_path / "ignored.txt").write_text("TODO(verify)\n")
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["todos", "--exclude", "skip/"]) == 1
    out = capsys.readouterr()
    assert out.out.splitlines() == ['a.yml:1: x: "TODO(verify)"']
    (tmp_path / "a.yml").write_text("x: 1\n")
    assert cli.main(["todos", "--exclude", "skip/"]) == 0


def test_every_base_image_is_downloaded_and_checked(lock: dict[str, Any]) -> None:
    images = lock["incus_base_images"]["images"]
    entry = images["ubuntu-24.04"]
    content = {arch: f"root file system {arch}".encode() for arch in entry["rootfs"]}
    served = {entry["rootfs"][arch]["url"]: data for arch, data in content.items()}
    for arch, data in content.items():
        meta = image_files.base_metadata(baseimage.describe("ubuntu-24.04", entry, arch))
        entry["rootfs"][arch] |= {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        entry["fingerprints"][arch] = hashlib.sha256(meta + data).hexdigest()

    def stream(url: str, out: BinaryIO) -> str:
        if url not in served:
            raise net.FetchError(f"{url}: HTTP 404")
        out.write(served[url])
        return hashlib.sha256(served[url]).hexdigest()

    where = "incus_base_images.images.ubuntu-24.04"
    assert checks.base_image_findings(lock, stream) == []
    # A fingerprint of other metadata: another build date.
    other = copy.deepcopy(lock)
    other["incus_base_images"]["images"]["ubuntu-24.04"]["build"] = "20200101"
    found = checks.base_image_findings(other, stream)
    assert [(f.severity, f.where) for f in found] == [
        (checks.ERROR, f"{where}.aarch64"),
        (checks.ERROR, f"{where}.x86_64"),
    ]
    assert all(f.message.startswith("fingerprint is ") for f in found)
    # Another file at the address, then none: errors, no warning.
    url = entry["rootfs"]["x86_64"]["url"]
    served[url] = b"another file"
    changed = [f.message.split(" is ")[0] for f in checks.base_image_findings(lock, stream)]
    assert changed == ["sha256", "size", "fingerprint"]
    del served[url]
    (gone,) = checks.base_image_findings(lock, stream)
    assert (gone.severity, gone.where) == (checks.ERROR, f"{where}.x86_64")
    assert "HTTP 404" in gone.message
    # An architecture with a fingerprint and no root file system, and the reverse.
    del entry["rootfs"]["x86_64"], entry["fingerprints"]["aarch64"]
    missing = checks.base_image_findings(lock, stream)
    assert [f.where for f in missing] == [f"{where}.aarch64", f"{where}.x86_64"]
    assert all("no root file system or no fingerprint" in f.message for f in missing)
    # One still marked is the marker check's, and nothing is downloaded for it.
    entry["fingerprints"] = {"aarch64": "TODO(verify)"}
    assert checks.base_image_findings(lock, lambda *_args, **_more: pytest.fail("asked")) == []


def test_every_verified_driver_pin_has_the_gpu_list_of_its_release(lock: dict[str, Any]) -> None:
    assert checks.gpu_coverage_findings(lock) == []
    broken = copy.deepcopy(lock)
    broken["nvidia_driver_gpus"]["releases"] = {}
    # A verified pin with another package name, and one still marked: only the first counts.
    broken["packages"]["nvidia_driver"]["debian-13"] = {"nvidia-open-kernel-dkms": "1:575.64-1"}
    found = [(f.severity, f.where, f.message) for f in checks.gpu_coverage_findings(broken)]
    assert [w for _, w, _ in found] == [
        "packages.nvidia_driver.ubuntu-24.04",
        "packages.nvidia_driver.ubuntu-22.04",
        "packages.nvidia_driver.ubuntu-26.04",
        "packages.nvidia_driver.debian-13",
        "packages.nvidia_driver.el-9",
        "packages.nvidia_driver.el-10",
        "packages.nvidia_driver.opensuse-leap-16.0",
    ]
    assert {s for s, _, _ in found} == {checks.ERROR}
    assert "no GPU list for 575.64 in nvidia_driver_gpus.releases" in found[3][2]
    # An rpm release's driver release is that of its pins at the driver's
    # version: dkms is not built per release, and the kmp's kernel suffix is
    # not part of the release.
    assert "no GPU list for 580.196.11 in" in found[4][2]
    assert "no GPU list for 580.196.11 in" in found[6][2]


def test_a_pinned_gpu_list_is_recomputed_and_a_package_gone_is_a_warning(
    lock: dict[str, Any],
) -> None:
    (version, entry), *_ = lock["nvidia_driver_gpus"]["releases"].items()
    doc = {"nvidia_driver_gpus": {"releases": {version: entry}}}

    def unreachable(_url: str) -> bytes:
        raise net.FetchError("HTTP 404")

    found = checks.gpu_list_findings(doc, fetch=unreachable)
    assert [(f.severity, f.where) for f in found] == [
        (checks.WARNING, f"nvidia_driver_gpus.releases.{version}")
    ]
    found = checks.gpu_list_findings(doc, fetch=lambda _url: b"another package")
    assert [f.severity for f in found] == [checks.ERROR]
    assert "has sha256" in found[0].message
