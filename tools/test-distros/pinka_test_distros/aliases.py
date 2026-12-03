"""The targets' VM image aliases against the remote's index (``make test-distros-images``).

The ``images`` remote publishes a simplestreams index: one product per
distribution, release, architecture and variant, each with its aliases and
its versions, each version with its files. A VM is launched only from a VM
image (``disk-kvm.img``). A target's ``arches`` must be exactly the
architectures whose product under the alias has one in its latest version:
stricter than needed when an older version still has one, so that a release
whose VM images the remote no longer builds counts as having none.
"""

from __future__ import annotations

import http.client
import json
import urllib.request
from collections.abc import Mapping
from typing import Any

from pinka_test_distros.targets import ARCHES, TargetFile

INDEX = {"images": "https://images.linuxcontainers.org/streams/v1/images.json"}
VM_IMAGE = "disk-kvm.img"
TIMEOUT = 60


def fetch(url: str) -> dict[str, Any]:
    """The index at a URL.

    Args:
        url: The index (``streams/v1/images.json``).

    Returns:
        The parsed index.

    Raises:
        OSError: When it cannot be read.
        ValueError: When it is not a simplestreams index (:func:`check`).
    """
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as answer:  # noqa: S310 - fixed https URL
            data = json.loads(answer.read().decode("utf-8"))
    except http.client.HTTPException as exc:  # an answer cut short, for example
        raise OSError(f"{url}: {exc!r}") from exc
    return check(data, url)


def check(data: object, name: str) -> dict[str, Any]:
    """An index, after checking its shape.

    Args:
        data: The parsed JSON.
        name: Where it came from, for the message.

    Returns:
        The index.

    Raises:
        ValueError: When it is not an object whose ``products`` is a non-empty
            object of products, each an object whose ``versions`` (if any) is
            an object of versions, each an object whose ``items`` (if any) is
            an object of objects.
    """
    if not isinstance(data, dict):
        raise ValueError(f"{name}: not a simplestreams index (not an object)")
    products = data.get("products")
    if not isinstance(products, dict) or not products:
        raise ValueError(f"{name}: not a simplestreams index (no products)")
    for key, product in products.items():
        versions = product.get("versions", {}) if isinstance(product, dict) else None
        if not isinstance(versions, dict) or not all(
            isinstance(v, dict)
            and isinstance(v.get("items", {}), dict)
            and all(isinstance(i, dict) for i in v.get("items", {}).values())
            for v in versions.values()
        ):
            raise ValueError(f"{name}: not a simplestreams index (product {key})")
    return data


def vm_arches(index: Mapping[str, Any], alias: str) -> set[str]:
    """The architectures (``platform.machine()`` names) with a VM image under an alias.

    Args:
        index: The parsed index (:func:`check`).
        alias: The image alias.

    Returns:
        The architectures whose product with that alias has a VM image in its
        latest version.
    """
    machine = {incus: linux for linux, incus in ARCHES.items()}
    found = set()
    for product in (index.get("products") or {}).values():
        aliases = {a.strip() for a in str(product.get("aliases", "")).split(",")}
        arch = machine.get(str(product.get("arch")))
        versions = product.get("versions") or {}
        if alias not in aliases or arch is None or not versions:
            continue
        items = (versions[max(versions)].get("items") or {}).values()
        if any(item.get("ftype") == VM_IMAGE for item in items):
            found.add(arch)
    return found


def differences(file: TargetFile, indexes: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Each target whose ``arches`` differ from what its remote's index has.

    Args:
        file: The targets.
        indexes: Remote name -> its parsed index.

    Returns:
        One line per target that differs (empty: every target is as recorded).
    """
    out = []
    for t in file.targets:
        if t.remote not in indexes:
            out.append(f"{t.id}: no index for the remote {t.remote}")
            continue
        found = vm_arches(indexes[t.remote], t.image)
        if found != set(t.arches):
            has = ", ".join(sorted(found)) or "none"
            recorded = ", ".join(t.arches) or "none"
            out.append(f"{t.id}: {t.image_ref} has VM images for {has}; arches says {recorded}")
    return out
