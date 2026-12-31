"""The base images of the golden image pipeline: metadata and fingerprint.

A base image is a distribution's root file system and a small metadata tarball
that the lab writes itself; its fingerprint is the sha256 of the two together.
The images role's helper makes the tarball on a lab host
(``ansible/roles/images/files/pinka_image_files.py``, ``base_metadata``).
``make lock-pins`` and ``make lock-check`` compute the fingerprint with the
same function, loaded from that file, so the pin and the host agree.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO, cast

from pinka_lockcheck import net

HELPER = (
    Path(__file__).resolve().parents[3]
    / "ansible"
    / "roles"
    / "images"
    / "files"
    / "pinka_image_files.py"
)
HELPER_MODULE = "pinka_image_files"

# ``(url, out) -> sha256``: streams a download, also into ``out``.
Stream = Callable[[str, BinaryIO], str]


@dataclass(frozen=True)
class Measured:
    """What a root file system's download came to.

    Attributes:
        sha256: Its sha256.
        size: Its size in bytes.
        fingerprint: The sha256 of the metadata tarball followed by it.
    """

    sha256: str
    size: int
    fingerprint: str


def _helper() -> ModuleType:
    loaded = sys.modules.get(HELPER_MODULE)
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location(HELPER_MODULE, HELPER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {HELPER}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[HELPER_MODULE] = module
    spec.loader.exec_module(module)
    return module


def describe(name: str, entry: Mapping[str, Any], arch: str) -> dict[str, Any]:
    """The base image as the images role hands it to its helper.

    Args:
        name: The key under ``incus_base_images.images``.
        entry: The image's entry.
        arch: ``x86_64`` or ``aarch64``.

    Returns:
        The root file system's pin with the image's name, release, variant,
        build and architecture.
    """
    keys = ("release", "variant", "build")
    root = (entry.get("rootfs") or {}).get(arch) or {}
    return {**root, "name": name, "architecture": arch, **{key: entry[key] for key in keys}}


class _Sink:
    """A file-like object that hashes and counts what is written to it."""

    def __init__(self, start: bytes) -> None:
        self.digest = hashlib.sha256(start)
        self.size = 0

    def write(self, chunk: bytes) -> int:
        self.digest.update(chunk)
        self.size += len(chunk)
        return len(chunk)


def measure(url: str, base: Mapping[str, Any], stream: Stream = net.sha256_of_url) -> Measured:
    """Download a root file system and compute the fingerprint of its image.

    Args:
        url: The root file system's address.
        base: The base image (:func:`describe`).
        stream: Downloads the file.

    Returns:
        The file's sha256 and size and the image's fingerprint.

    Raises:
        net.FetchError: If the download fails.
        ValueError: If a value of ``base`` cannot be in the metadata.
    """
    sink = _Sink(_helper().base_metadata(base))
    sha256 = stream(url, cast("BinaryIO", sink))
    return Measured(sha256, sink.size, sink.digest.hexdigest())
