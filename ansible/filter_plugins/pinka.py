"""Jinja filters of pokus-infrastructure.

Pure functions, unit-tested in ansible/tests/. Only the platform_facts role
calls the distribution filters (``pinka_release_identity``); every other role
reads the facts it sets.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import posixpath
import re
import secrets
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import yaml

MARKER = "TODO(verify)"
SOURCE_GROUPS = {
    "ubuntu": "ubuntu",
    "debian": "debian",
    "fedora": "fedora",
    "rhel": "rhel_like",
    "almalinux": "rhel_like",
    "rocky": "rhel_like",
    "centos": "rhel_like",
    "ol": "rhel_like",
    "opensuse-leap": "opensuse",
    "opensuse-tumbleweed": "opensuse",
    "sles": "opensuse",
    "arch": "arch",
}
FAMILY_DEFAULT_GROUPS = {
    "debian": "debian",
    "redhat": "rhel_like",
    "suse": "opensuse",
    "archlinux": "arch",
}
ROLLING = "rolling"
COLON_FINGERPRINT_FIELD = 9  # field 10 of a gpg --with-colons "fpr" record
# PostgreSQL's SCRAM-SHA-256 secret: SCRAM-SHA-256$<iterations>:<salt>$<StoredKey>:<ServerKey>
# (PostgreSQL 18 src/backend/libpq/auth-scram.c, RFC 5802, RFC 7677).
SCRAM_RE = re.compile(
    r"SCRAM-SHA-256\$(?P<iterations>[0-9]+):(?P<salt>[A-Za-z0-9+/=]+)"
    r"\$(?P<stored>[A-Za-z0-9+/=]+):(?P<server>[A-Za-z0-9+/=]+)"
)
SCRAM_ITERATIONS = 4096  # PostgreSQL's scram_iterations default
SCRAM_SALT_BYTES = 16  # PostgreSQL's SCRAM_DEFAULT_SALT_LEN


class PinkaFilterError(ValueError):
    """Raised for inputs the filters cannot interpret."""


def _major(version: str | None) -> str:
    return str(version or "").split(".", 1)[0]


def release_identity(profile: Mapping[str, Any], codenames: Mapping[str, Any]) -> dict[str, Any]:
    """Derive the release identity used for sources and pins from a host profile.

    Args:
        profile: Host profile written by preflight.
        codenames: Debian-family codename table: ``{codename: {distro, version}}``.

    Returns:
        ``distro`` (the parent distribution for derivatives), ``release`` (its
        version), ``codename``, ``major``, ``source_group``, ``release_key``
        (``<distro>-<release>`` as used in versions.lock.yml, or ``""`` for
        rolling releases, which are not pinned) and ``opensuse_release``: in
        the ``opensuse`` group, ``leap/<version>`` on a fixed release (Leap,
        SLES and their derivatives) and ``tumbleweed`` on a rolling one, as
        vendors lay out their openSUSE repositories; empty in other groups.

    Raises:
        PinkaFilterError: If the profile does not identify a supported family.
    """
    family = profile.get("family")
    os_info = profile.get("os") or {}
    distro = str(os_info.get("id") or "")
    if family not in FAMILY_DEFAULT_GROUPS:
        raise PinkaFilterError(f"unsupported family {family!r}")
    group = SOURCE_GROUPS.get(distro)
    version = str(os_info.get("version_id") or "")
    codename = str(os_info.get("codename") or "")
    parent = str(os_info.get("parent_release") or "")
    if family == "debian":
        key = parent or codename
        if key not in codenames:
            raise PinkaFilterError(f"unknown Debian-family release {key!r}")
        entry = codenames[key]
        distro, version, codename = str(entry["distro"]), str(entry["version"]), key
        group = distro
    elif group is None:  # derivative of another family: use the parent identity
        group = FAMILY_DEFAULT_GROUPS[family]
        version = parent or version
    if profile.get("release_model") == ROLLING:
        key = ""
    elif group == "rhel_like":
        key = f"el-{_major(version)}"
    elif group == "opensuse":
        key = f"opensuse-leap-{version}"
    else:
        key = f"{distro}-{version}"
    opensuse_release = ""
    if group == "opensuse":
        opensuse_release = (
            "tumbleweed" if profile.get("release_model") == ROLLING else f"leap/{version}"
        )
    return {
        "distro": distro,
        "release": version,
        "codename": codename,
        "major": _major(version),
        "source_group": group,
        "release_key": key,
        "opensuse_release": opensuse_release,
    }


def component_source(
    matrix: Mapping[str, Any], component: str, group: str, distro: str = ""
) -> dict[str, Any]:
    """Return the source of a component for a source group.

    Args:
        matrix: ``components`` of ansible/component-sources.yml.
        component: Component name, for example ``docker``.
        group: Source group from ``release_identity``.
        distro: The distribution's ID from ``release_identity``: an entry
            with ``distros`` is verified only on those IDs of its group.

    Returns:
        The entry for the group, else the component's ``default`` entry. An
        entry with a ``verify`` key (or, for a ``distro`` its ``distros``
        does not list, its ``other_distros`` text as ``verify``) is not
        verified yet; callers refuse it.

    Raises:
        PinkaFilterError: If the component is unknown.
    """
    if component not in matrix:
        raise PinkaFilterError(f"unknown component {component!r}")
    entries = matrix[component]
    entry = dict(entries.get(group) or entries["default"])
    distros = entry.pop("distros", None)
    other = entry.pop("other_distros", None)
    if distros is not None and distro not in distros and "verify" not in entry:
        entry["verify"] = other or "TODO(verify): not verified on this distribution"
    return entry


def component_packages(components: Iterable[str], matrix: Mapping[str, Any]) -> list[str]:
    """Every package of some components, whatever the source group.

    Uninstall's ``--remove-component`` on a host without an install record
    removes those of them that are installed.

    Args:
        components: Component names, for example ``docker``.
        matrix: ``components`` of ansible/component-sources.yml.

    Returns:
        The package names, sorted.

    Raises:
        PinkaFilterError: If a component is unknown.
    """
    found: set[str] = set()
    for component in components:
        if component not in matrix:
            raise PinkaFilterError(f"unknown component {component!r}")
        for entry in matrix[component].values():
            found.update(str(p) for p in (entry or {}).get("packages") or [])
    return sorted(found)


def component_repos(components: Iterable[str], matrix: Mapping[str, Any]) -> list[str]:
    """Every vendor repository of some components, whatever the source group.

    A component's ``repo`` and its ``extra_repos`` (EPEL beside NVIDIA's CUDA
    repository).

    Uninstall keeps a component's repository (``pinka-<repo>`` files) when the
    component stays because it holds kept data.

    Args:
        components: Component names, for example ``incus``.
        matrix: ``components`` of ansible/component-sources.yml.

    Returns:
        The repository names, sorted.

    Raises:
        PinkaFilterError: If a component is unknown.
    """
    found: set[str] = set()
    for component in components:
        if component not in matrix:
            raise PinkaFilterError(f"unknown component {component!r}")
        for entry in matrix[component].values():
            if (entry or {}).get("repo"):
                found.add(str(entry["repo"]))
            found.update(str(r) for r in (entry or {}).get("extra_repos") or [])
    return sorted(found)


def lock_packages(
    packages: Mapping[str, Any], component: str, release_key: str, arch: str
) -> dict[str, str]:
    """Return the pinned package versions of a component for one release and architecture.

    A package's pin is one version for every architecture, or
    ``{x86_64: <version>, aarch64: <version>}`` where the builds differ (Zabbly
    builds each architecture separately); the host's architecture picks one.

    Args:
        packages: ``packages`` section of versions.lock.yml.
        component: Component name.
        release_key: Release key from ``release_identity`` (``""`` for rolling releases).
        arch: The host's architecture (``ansible_facts['architecture']``: ``x86_64``,
            ``aarch64``).

    Returns:
        ``{package: version}``; empty for rolling releases.

    Raises:
        PinkaFilterError: If a fixed release has no verified pins for the architecture.
    """
    if not release_key:
        return {}
    unverified = PinkaFilterError(
        f"versions.lock.yml has no verified pins for {component} on {release_key}: pinka"
        " installs it on this release only once they are verified; the lock's comment on the"
        " component says why they are not (docs/how-to/update-versions.md)"
    )
    entry = (packages.get(component) or {}).get(release_key)
    if not isinstance(entry, Mapping):
        raise unverified
    versions: dict[str, str] = {}
    for package, pin in entry.items():
        version = pin
        if isinstance(pin, Mapping):
            if arch not in pin:
                raise PinkaFilterError(
                    f"versions.lock.yml pins {package} of {component} on {release_key} for "
                    f"{', '.join(sorted(str(a) for a in pin))} only, not for this host's "
                    f"{arch} (docs/how-to/update-versions.md)"
                )
            version = pin[arch]
        versions[str(package)] = str(version)
    if any(MARKER in v for v in versions.values()):
        raise unverified
    return versions


def lock_pinned(packages: Mapping[str, Any], component: str, release_key: str) -> bool:
    """Whether the lock has verified pins of a component for a release.

    Args:
        packages: ``packages`` section of versions.lock.yml.
        component: Component name.
        release_key: Release key from ``release_identity`` (``""`` for rolling releases).

    Returns:
        False for a rolling release, a release the lock does not name, and one
        it leaves as (or with) ``TODO(verify)``.
    """
    if not release_key:
        return False
    entry = (packages.get(component) or {}).get(release_key)
    if not isinstance(entry, Mapping) or not entry:
        return False
    return not any(MARKER in str(v) for v in entry.values())


def _rpm_segment(text: str, start: int, digits: bool) -> int:
    end = start
    while (
        end < len(text)
        and text[end].isascii()
        and (text[end].isdigit() if digits else text[end].isalpha())
    ):
        end += 1
    return end


def _rpm_vercmp(left: str, right: str) -> int:  # noqa: PLR0911, PLR0912 - rpm's rpmvercmp
    """Compare two version or release strings as rpm's ``rpmvercmp`` does (-1, 0, 1)."""
    if left == right:
        return 0

    def plain(char: str) -> bool:
        return not (char.isascii() and char.isalnum()) and char not in "~^"

    i = j = 0
    while i < len(left) or j < len(right):
        while i < len(left) and plain(left[i]):
            i += 1
        while j < len(right) and plain(right[j]):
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
        end_i, end_j = _rpm_segment(left, i, digits), _rpm_segment(right, j, digits)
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


def rpm_version_compare(left: str, right: str) -> int:
    """Compare two ``[epoch:]version-release`` strings as rpm does: epoch, version, release.

    Args:
        left: A package version (no epoch is 0).
        right: Another.

    Returns:
        -1, 0 or 1 as ``left`` is older than, the same as or newer than ``right``.
    """

    def split(text: str) -> tuple[int, str, str]:
        epoch, colon, rest = text.partition(":")
        if not colon:
            epoch, rest = "0", text
        version, _, release = rest.rpartition("-") if "-" in rest else (rest, "", "")
        return int(epoch or "0"), version, release

    one, two = split(str(left)), split(str(right))
    if one[0] != two[0]:
        return 1 if one[0] > two[0] else -1
    return _rpm_vercmp(one[1], two[1]) or _rpm_vercmp(one[2], two[2])


def kernel_devel(variants: Mapping[str, str], kernel: str, architecture: str) -> dict[str, str]:
    """The development package of the running kernel, at its version.

    Args:
        variants: A driver source's ``kernel_devel``: the development package
            by the kernel release's variant suffix (``""``, ``+64k``, ...).
        kernel: The running kernel's release (``uname -r``,
            ``ansible_facts.kernel``), for example
            ``5.14.0-570.12.1.el9_6.aarch64+64k``.
        architecture: ``ansible_facts.architecture``.

    Returns:
        ``{"name": ..., "version": ...}``; empty when the kernel's variant has
        no development package listed or its release does not end in the
        architecture, so the caller stops instead of guessing.
    """
    base, plus, variant = kernel.partition("+")
    suffix = f".{architecture}"
    name = variants.get(plus + variant)
    if not name or not base.endswith(suffix) or len(base) == len(suffix):
        return {}
    return {"name": name, "version": base[: -len(suffix)]}


def driver_supports_gpu(
    packages: Mapping[str, Any], release_key: str, open_module_drivers: Iterable[str]
) -> bool:
    """Whether bootstrap may install the NVIDIA driver automatically for this host's GPU.

    Only for a GPU the open kernel module of the release's pinned driver
    supports: preflight lists the pinned driver
    releases that support the GPU (``host_profile.gpu.open_module_drivers``).
    Where the release has no verified driver pin, any of them counts; the play
    then stops for a manual install as before.

    Args:
        packages: ``packages`` section of versions.lock.yml.
        release_key: Release key from ``release_identity``.
        open_module_drivers: Driver releases whose open module supports the GPU.

    Returns:
        True when a driver may be installed automatically.
    """
    drivers = {str(d) for d in open_module_drivers or []}
    entry = (packages.get("nvidia_driver") or {}).get(release_key) if release_key else None
    if not isinstance(entry, Mapping) or any(MARKER in str(v) for v in entry.values()):
        return bool(drivers)
    return any(_strip_epoch(str(v)).split("-", 1)[0] in drivers for v in entry.values())


def _strip_epoch(version: str) -> str:
    return version.split(":", 1)[1] if ":" in version else version


def package_specs(names: Iterable[str], versions: Mapping[str, str], manager: str) -> list[str]:
    """Format package names with their pinned versions for a package manager.

    Args:
        names: Package names.
        versions: Pinned versions (may be empty, or lack some names).
        manager: ``apt``, ``dnf``, ``zypper`` or ``pacman``.

    Returns:
        Install specifications: ``name=version`` (apt, zypper), ``name-version``
        with the epoch kept (dnf), plain names (pacman, unpinned packages).

    Raises:
        PinkaFilterError: For an unknown package manager.
    """
    if manager not in ("apt", "dnf", "zypper", "pacman"):
        raise PinkaFilterError(f"unknown package manager {manager!r}")
    specs = []
    for name in names:
        version = versions.get(name)
        if not version or manager == "pacman":
            specs.append(name)
        elif manager == "dnf":
            specs.append(f"{name}-{version}")
        elif manager == "zypper":
            specs.append(f"{name}={_strip_epoch(version)}")
        else:
            specs.append(f"{name}={version}")
    return specs


def repo_url(
    template: str, identity: Mapping[str, Any], extra: Mapping[str, str] | None = None
) -> str:
    """Fill the placeholders of a repository URL template.

    Args:
        template: URL with ``{distro}``, ``{codename}``, ``{major}``,
            ``{opensuse_release}`` (and ``extra`` keys).
        identity: Result of ``release_identity``.
        extra: Additional placeholder values.

    Returns:
        The URL.

    Raises:
        PinkaFilterError: If a placeholder has no value.
    """
    values = {
        "distro": identity.get("distro", ""),
        "codename": identity.get("codename", ""),
        "major": identity.get("major", ""),
        "opensuse_release": identity.get("opensuse_release", ""),
        **(extra or {}),
    }
    try:
        return template.format(**values)
    except KeyError as exc:
        raise PinkaFilterError(f"no value for placeholder {exc} in {template!r}") from exc


def apt_pin_block(versions: Mapping[str, str]) -> str:
    """Render apt preferences stanzas that hold packages at their pinned versions.

    Args:
        versions: ``{package: version}``.

    Returns:
        Stanzas separated by blank lines (priority 1001 keeps the version even
        when a newer one is available).
    """
    stanzas = [
        f"Package: {name}\nPin: version {version}\nPin-Priority: 1001"
        for name, version in sorted(versions.items())
    ]
    return "\n\n".join(stanzas)


def fingerprint_from_colons(output: str) -> list[str]:
    """Extract primary key fingerprints from ``gpg --with-colons`` output.

    Args:
        output: Output of ``gpg --show-keys --with-colons --with-fingerprint``.

    Returns:
        The fingerprint of every primary key (``pub`` record), in order.
    """
    fingerprints = []
    expect_primary = False
    for line in output.splitlines():
        fields = line.split(":")
        if fields[0] == "pub":
            expect_primary = True
        elif fields[0] == "sub":
            expect_primary = False
        elif fields[0] == "fpr" and expect_primary and len(fields) > COLON_FINGERPRINT_FIELD:
            fingerprints.append(fields[COLON_FINGERPRINT_FIELD].upper())
            expect_primary = False
    return fingerprints


def _scram_keys(password: str, salt: bytes, iterations: int) -> tuple[bytes, bytes]:
    # SASLprep leaves printable ASCII unchanged, so PostgreSQL hashes these bytes.
    if not password or not all(" " <= c <= "~" for c in password):
        raise PinkaFilterError("database passwords must be non-empty printable ASCII")
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    server_key = hmac.new(salted, b"Server Key", "sha256").digest()
    return hashlib.sha256(client_key).digest(), server_key


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def scram_verifier(
    password: str, salt: str | None = None, iterations: int = SCRAM_ITERATIONS
) -> str:
    """Return the PostgreSQL SCRAM-SHA-256 secret of a password.

    ``ALTER ROLE ... PASSWORD '<secret>'`` stores a secret in this format as
    is, so the clear-text password never reaches the server or its logs.

    Args:
        password: Printable ASCII password.
        salt: Base64 salt; ``None`` draws 16 random bytes like PostgreSQL.
        iterations: PBKDF2 iteration count.

    Returns:
        ``SCRAM-SHA-256$<iterations>:<salt>$<StoredKey>:<ServerKey>``.

    Raises:
        PinkaFilterError: If the password is not printable ASCII or the salt is not base64.
    """
    try:
        raw_salt = (
            base64.b64decode(salt, validate=True)
            if salt is not None
            else secrets.token_bytes(SCRAM_SALT_BYTES)
        )
    except binascii.Error as exc:
        raise PinkaFilterError(f"salt is not base64: {salt!r}") from exc
    stored, server = _scram_keys(password, raw_salt, iterations)
    return f"SCRAM-SHA-256${iterations}:{_b64(raw_salt)}${_b64(stored)}:{_b64(server)}"


def scram_matches(password: str, secret: str | None) -> bool:
    """Tell whether a stored PostgreSQL SCRAM-SHA-256 secret belongs to a password.

    Args:
        password: Printable ASCII password.
        secret: ``pg_authid.rolpassword`` (empty or ``None`` when the role has no password).

    Returns:
        True if logging in with the password would succeed.

    Raises:
        PinkaFilterError: If the password is not printable ASCII.
    """
    match = SCRAM_RE.fullmatch(secret or "")
    if match is None:
        _scram_keys(password, b"", 1)  # still reject invalid passwords
        return False
    try:
        salt = base64.b64decode(match["salt"], validate=True)
        stored = base64.b64decode(match["stored"], validate=True)
        server = base64.b64decode(match["server"], validate=True)
    except binascii.Error:
        return False
    want_stored, want_server = _scram_keys(password, salt, int(match["iterations"]))
    return hmac.compare_digest(stored, want_stored) and hmac.compare_digest(server, want_server)


def config_hashes(files: Iterable[Mapping[str, Any]], root: str) -> dict[str, str]:
    """Hash a Compose project's configuration, one value per directory under config/.

    The compose role writes the values into the project's .env file and each
    service carries its directory's hash as a label, so ``docker compose up``
    recreates exactly the services whose bind-mounted configuration changed.

    Args:
        files: ``ansible.builtin.find`` results (``path``, ``checksum``) below ``root``.
        root: The project's config directory.

    Returns:
        ``{"<DIR>_CONFIG_HASH": <sha256>}`` with ``<DIR>`` the upper-cased
        top-level directory name (``-`` becomes ``_``).

    Raises:
        PinkaFilterError: If a file lies outside ``root`` or directly in it.
    """
    prefix = root.rstrip("/") + "/"
    entries: dict[str, list[str]] = {}
    for item in files:
        path = str(item["path"])
        relative = path[len(prefix) :] if path.startswith(prefix) else ""
        directory, _, rest = relative.partition("/")
        if not rest:
            raise PinkaFilterError(f"{path} is not in a directory below {root}")
        entries.setdefault(directory, []).append(f"{rest}\0{item['checksum']}")
    return {
        f"{name.upper().replace('-', '_')}_CONFIG_HASH": hashlib.sha256(
            "\n".join(sorted(lines)).encode("utf-8")
        ).hexdigest()
        for name, lines in sorted(entries.items())
    }


def image_by_alias(images: Iterable[Mapping[str, Any]] | None, alias: str) -> dict[str, Any]:
    """Find the image an Incus alias points to.

    Args:
        images: Output of ``incus image list --format json``.
        alias: Alias name, such as ``base/1.0.0``.

    Returns:
        The image, or an empty dict if no image carries the alias.
    """
    for image in images or []:
        if any(entry.get("name") == alias for entry in image.get("aliases") or []):
            return dict(image)
    return {}


# The schema of the export records infra reads: a record names every
# property the build published, read from the export's metadata.yaml
# (roles/images/tasks/export.yml). pinka's doctor applies the same rule
# (pinka_lab/golden.py; the tests keep the two equal).
GOLDEN_RECORD_SCHEMA = 2
# An Incus image fingerprint: the sha256 of the image's files, 64 lowercase
# hexadecimal digits (the fingerprint schema's golden_images pattern).
GOLDEN_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
# Values longer than this are shortened in a problem.
GOLDEN_SHOWN = 80
GOLDEN_PLAIN = re.compile(r"[\x21-\x7e]+")


def _golden_shown(value: Any) -> str:  # noqa: ANN401 - any JSON value
    # An alias or a property may be chosen by any client of the image store:
    # printable, quoted unless plain, and shortened.
    text = value if isinstance(value, str) and GOLDEN_PLAIN.fullmatch(value) else json.dumps(value)
    return text if len(text) <= GOLDEN_SHOWN else text[: GOLDEN_SHOWN - 3] + "..."


def golden_record_problems(record: Mapping[str, Any] | None) -> list[str]:
    """Why infra does not read an export record (empty when it does, or there is none).

    Args:
        record: An export record, ``build.json`` (empty if none).

    Returns:
        The problems: a record of another schema than ``GOLDEN_RECORD_SCHEMA``
        (an older one names only some of the image's properties), or one whose
        fingerprint is not a full one (``GOLDEN_FINGERPRINT``).
    """
    if not record:
        return []
    version = record.get("schema_version")
    if type(version) is not int or version != GOLDEN_RECORD_SCHEMA:
        return [
            f"its export record has schema {_golden_shown(json.dumps(version))}, not"
            f" {GOLDEN_RECORD_SCHEMA}; build the version again"
        ]
    found = record.get("fingerprint")
    if not (isinstance(found, str) and GOLDEN_FINGERPRINT.fullmatch(found)):
        return [
            f"its export record names the fingerprint {_golden_shown(found)}, not 64 lowercase"
            " hexadecimal digits; build the version again"
        ]
    return []


def golden_image_problems(
    image: Mapping[str, Any] | None, record: Mapping[str, Any] | None
) -> list[str]:
    """Why the image a golden alias points to is not the golden image of its export.

    The projects ``build`` and ``main`` use the default project's image store, so
    every client that may create images there (a platform controller's
    restricted certificate among them) can create an alias of the form
    ``<blueprint>/<version>`` before the role builds that version, or put a copy
    of an exported image into the store. Restricted to those projects, it can
    neither delete an image or an alias of the store, nor point an alias
    elsewhere, nor change an image's files, so the fingerprint is the proof:
    an alias is golden only when its image is the one its export record
    (of the schema infra reads, with a full fingerprint) names, without an
    update source. A client can rewrite an image's record (its properties,
    ``public``, ``auto_update``): that is not a refusal, see
    ``golden_image_drift``.

    Args:
        image: The image the alias points to (empty if none).
        record: The alias's export record, ``build.json`` (empty if none).

    Returns:
        The problems; empty when the image is golden or the alias points to none.
    """
    if not image:
        return []
    fingerprint = _golden_shown(image.get("fingerprint"))
    if not record:
        return [f"it points to {fingerprint}, which has no export record"]
    if record.get("fingerprint") != image.get("fingerprint"):
        recorded_fingerprint = _golden_shown(record.get("fingerprint"))
        return [f"it points to {fingerprint}, but its export recorded {recorded_fingerprint}"]
    unread = golden_record_problems(record)
    if unread:
        return unread
    # Infra publishes or imports its images from files; only a download has a source.
    source = image.get("update_source")
    if source:
        server = source.get("server") if isinstance(source, Mapping) else source
        return [
            f"it has an update source ({_golden_shown(server)}), which infra's images never have"
        ]
    return []


def golden_image_drift(
    image: Mapping[str, Any] | None, record: Mapping[str, Any] | None
) -> dict[str, Any]:
    """What a client of the image store changed in a golden image's record.

    A restricted client can rewrite an existing image's record through a new
    image request that names its fingerprint. The export record names every
    property the build published: bootstrap puts back a missing or changed
    one, removes one the build did not set, and sets ``public`` and
    ``auto_update`` to false; doctor reports the change as a warning. An empty
    value is no property, on either side: Incus stores one when it creates an
    image's record, never when it updates one (internal/server/db/images.go,
    CreateImage and UpdateImage).

    Args:
        image: The image the alias points to (empty if none).
        record: The alias's export record, ``build.json`` (empty if none).

    Returns:
        ``changes``, each change in words, and ``body``, the body of the
        ``PUT /1.0/images/<fingerprint>`` that puts it back (empty when nothing
        changed): the record's properties, ``public`` and ``auto_update``
        false, and the image's profiles as they are (a ``PUT`` sets them too).
        Its size follows from the record, not from what a client added. Both
        are empty for an image that is not golden.
    """
    if not image or not record or golden_image_problems(image, record):
        return {"changes": [], "body": {}}
    wanted = {
        key: value
        for key, value in (record.get("properties") or {}).items()
        if isinstance(value, str) and value
    }
    found = {key: value for key, value in (image.get("properties") or {}).items() if value != ""}
    changes = []
    for key in sorted(set(wanted) | set(found)):
        if key not in wanted:
            changes.append(
                f"it has the property {_golden_shown(key)} ({_golden_shown(found.get(key))}),"
                " which its build did not set"
            )
        elif key not in found:
            changes.append(
                f"it lacks its property {_golden_shown(key)}"
                f" ({_golden_shown(wanted[key])} in its export record)"
            )
        elif found[key] != wanted[key]:
            changes.append(
                f"its property {_golden_shown(key)} is {_golden_shown(found[key])},"
                f" not {_golden_shown(wanted[key])} as in its export record"
            )
    if image.get("public"):
        changes.append("it is public")
    if image.get("auto_update"):
        changes.append("its auto_update is on")
    if not changes:
        return {"changes": [], "body": {}}
    body: dict[str, Any] = {"properties": wanted, "public": False, "auto_update": False}
    profiles = image.get("profiles")
    if isinstance(profiles, list):
        body["profiles"] = profiles
    return {"changes": changes, "body": body}


def golden_image_drifts(
    images: Iterable[Mapping[str, Any]] | None, records: Iterable[Mapping[str, Any]] | None
) -> list[dict[str, Any]]:
    """The golden images of a blueprint's exported versions that a client changed.

    Args:
        images: Output of ``incus image list --format json``.
        records: The export records (``build.json``) of every exported version.

    Returns:
        ``alias``, ``fingerprint``, ``changes`` and ``body`` (see
        :func:`golden_image_drift`) of each version's golden image that a
        client changed, in the records' order.
    """
    listed = list(images or [])
    found = []
    for record in records or []:
        alias = record.get("alias")
        image = image_by_alias(listed, alias) if isinstance(alias, str) else {}
        drift = golden_image_drift(image, record)
        if drift["body"]:
            found.append({"alias": alias, "fingerprint": image.get("fingerprint"), **drift})
    return found


# Changes shown in bootstrap's check-mode report, as many as doctor shows
# (pinka_lab/checks.py, GOLDEN_SHOWN_PROBLEMS).
GOLDEN_SHOWN_CHANGES = 10


def golden_drift_report(drifts: Iterable[Mapping[str, Any]] | None) -> str:
    """The changes of :func:`golden_image_drifts` in words, shortened.

    Args:
        drifts: Output of :func:`golden_image_drifts`.

    Returns:
        ``<alias>: <change>`` joined by ``; ``, at most ``GOLDEN_SHOWN_CHANGES``
        of them and how many more (a client can add any number of properties).
    """
    changes = [
        f"{_golden_shown(drift.get('alias'))}: {change}"
        for drift in drifts or []
        for change in drift.get("changes") or []
    ]
    more = len(changes) - GOLDEN_SHOWN_CHANGES
    return "; ".join(changes[:GOLDEN_SHOWN_CHANGES]) + (f"; and {more} more" if more > 0 else "")


# The --showformat of dpkg-query in the images role's package record
# (roles/images/tasks/build.yml; the tests keep the two identical).
DPKG_FORMAT = "${Status}\\t${Package}\\t${Version}\\t${Architecture}\\n"
DPKG_FIELDS = 4


def dpkg_packages(text: str | None) -> list[dict[str, str]]:
    """The installed packages of a golden image, from dpkg-query.

    Args:
        text: Output of ``dpkg-query --show`` with the format ``DPKG_FORMAT``
            (the status, the package name, its version and its architecture,
            tab-separated, one package per line).

    Returns:
        ``{"name", "version", "architecture"}`` of every installed package
        (status ``installed``; removed packages that left their configuration
        files are not installed), sorted by name and architecture.

    Raises:
        PinkaFilterError: If a line does not have the four fields, a field is
            empty, or a package appears twice.
    """
    packages: dict[tuple[str, str], dict[str, str]] = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != DPKG_FIELDS or not all(field.strip() for field in fields):
            raise PinkaFilterError(f"not a dpkg-query line of four fields: {line!r}")
        status, name, version, architecture = (field.strip() for field in fields)
        if status.split()[-1] != "installed":
            continue
        key = (name, architecture)
        if key in packages:
            raise PinkaFilterError(f"package {name}:{architecture} listed twice")
        packages[key] = {"name": name, "version": version, "architecture": architecture}
    return [packages[key] for key in sorted(packages)]


TOML_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+\Z")


def _toml_key(key: str) -> str:
    return key if TOML_BARE_KEY.match(key) else json.dumps(key)


def _toml_value(value: Any) -> str:  # noqa: ANN401 - TOML value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, Mapping):
        pairs = (f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items())
        return "{" + ", ".join(pairs) + "}"
    raise TypeError(f"no TOML representation for {type(value).__name__}: {value!r}")


def _toml_table(data: Mapping[str, Any], path: list[str], out: list[str]) -> None:
    scalars = [(k, v) for k, v in data.items() if not isinstance(v, Mapping)]
    tables = [(k, v) for k, v in data.items() if isinstance(v, Mapping)]
    if path and (scalars or not tables):
        out.append(f"[{'.'.join(_toml_key(p) for p in path)}]")
    out.extend(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in scalars)
    for key, value in tables:
        if out and out[-1] != "":
            out.append("")
        _toml_table(value, [*path, str(key)], out)


def to_toml(data: Mapping[str, Any], header: str = "") -> str:
    """Serialize a mapping as TOML (tables for nested mappings, inline arrays).

    Args:
        data: The document; None values are not representable.
        header: Comment lines put first.

    Returns:
        TOML text ending with a newline.

    Raises:
        TypeError: For values TOML cannot represent (such as None).
    """
    out: list[str] = [f"# {line}" if line else "#" for line in header.splitlines()]
    if out:
        out.append("")
    _toml_table(data, [], out)
    return "\n".join(out).rstrip("\n") + "\n"


def _perm_bits(perms: str) -> int:
    return sum(bit for char, bit in zip(perms, (4, 2, 1), strict=True) if char != "-")


def _perm_text(bits: int) -> str:
    return "".join(char if bits & bit else "-" for char, bit in zip("rwx", (4, 2, 1), strict=True))


def socket_specs(sockets: Iterable[Mapping[str, Any]], acls: bool) -> list[dict[str, Any]]:
    """The effective permissions of platform sockets (contracts.md#sockets, C8).

    Without POSIX ACL support on /run a socket with ACL entries uses its
    fallback group and mode. With ACLs, setfacl recalculates the mask, so the
    group bits ``stat`` reports become the mask (the union of the group class
    entries), and getfacl shows the owning group's own entry.

    Args:
        sockets: Socket entries (path, owner, group, mode, acl, optional fallback).
        acls: Whether /run supports POSIX ACLs.

    Returns:
        One entry per socket: path, owner, group, mode and acl to apply, and
        expect_mode and expect_acl as doctor reads them back.
    """
    specs = []
    for socket in sockets:
        entry = dict(socket)
        if entry.get("acl") and not acls:
            entry.update(entry.get("fallback") or {})
            entry["acl"] = []
        entry.pop("fallback", None)
        mode = int(str(entry["mode"]), 8)
        acl = list(entry.get("acl") or [])
        expect_mode, expect_acl = mode, []
        if acl:
            group_bits = (mode >> 3) & 0o7
            mask = group_bits
            for item in acl:
                mask |= _perm_bits(item.rsplit(":", 1)[1])
            expect_mode = (mode & 0o7707) | (mask << 3)
            expect_acl = [*acl, f"group::{_perm_text(group_bits)}", f"mask::{_perm_text(mask)}"]
        entry["acl"] = acl
        entry["expect_mode"] = f"{expect_mode:04o}"
        entry["expect_acl"] = expect_acl
        specs.append(entry)
    return specs


# systemd hardening every platform service unit carries, as
# `systemctl show` reports it; doctor compares them (systemd.hardening).
UNIT_HARDENING = {
    "NoNewPrivileges": "yes",
    "ProtectSystem": "strict",
    "ProtectHome": "yes",
    "PrivateTmp": "yes",
    "PrivateDevices": "yes",
    "RestrictSUIDSGID": "yes",
    "LockPersonality": "yes",
}


def unit_hardening(
    units: Iterable[Mapping[str, Any]],
    denied: Iterable[str],
    agent_denied: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """What doctor expects of hardened service units.

    Args:
        units: Units with ``unit``, ``account`` and optionally
            ``memory_deny_write_execute`` (default true) and ``agent``.
        denied: InaccessiblePaths of every unit.
        agent_denied: Further InaccessiblePaths of agent units.

    Returns:
        One entry per unit: unit, properties (``systemctl show`` values) and
        inaccessible_paths.
    """
    expected = []
    for unit in units:
        mdwe = unit.get("memory_deny_write_execute", True)
        properties = {
            **UNIT_HARDENING,
            "User": str(unit["account"]),
            "MemoryDenyWriteExecute": "yes" if mdwe else "no",
        }
        paths = [*denied, *(agent_denied if unit.get("agent") else ())]
        expected.append(
            {"unit": unit["unit"], "properties": properties, "inaccessible_paths": paths}
        )
    return expected


def vault_keys(
    postgres_passwords: Mapping[str, Any] | None, platform_secrets: Mapping[str, Any] | None
) -> list[str]:
    """The keys the vault holds for a platform, never their values.

    Args:
        postgres_passwords: ``vault_postgres_passwords``.
        platform_secrets: ``vault_platform_secrets`` (per service, per secret).

    Returns:
        Dotted keys such as ``vault_postgres_passwords.<role>`` and
        ``vault_platform_secrets.<service>.<name>``, sorted.
    """
    keys = [f"vault_postgres_passwords.{role}" for role in (postgres_passwords or {})]
    for service, named in (platform_secrets or {}).items():
        if isinstance(named, Mapping):
            keys += [f"vault_platform_secrets.{service}.{name}" for name in named]
    return sorted(keys)


CPUSET_RE = re.compile(r"^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*\Z")
# Sizes as Incus (1GiB, 512MiB, 2GB) and Docker (24G, 512m) write them.
SIZE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([KMGT]i?B|[kKmMgGtT]|B)?\Z")
SIZE_FACTORS = {
    "": 1,
    "B": 1,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
    "k": 1024,
    "m": 1024**2,
    "g": 1024**3,
    "t": 1024**4,
}


def size_mib(value: str | int) -> int:
    """A size in whole MiB, rounded up (the project ``main``'s ``limits.memory``).

    Args:
        value: Bytes, or a size as Incus writes it (``1GiB``, ``512MiB``,
            ``2GB``, decimal for KB-TB) or as Docker does (``24G``, ``512m``,
            binary).

    Returns:
        The size in MiB.

    Raises:
        PinkaFilterError: If the size is malformed.
    """
    match = SIZE_RE.match(str(value).strip())
    if not match:
        raise PinkaFilterError(f"not a size: {value!r}")
    unit = match.group(2) or ""
    factor = SIZE_FACTORS.get(unit if unit.endswith("B") else unit.lower())
    if factor is None:
        raise PinkaFilterError(f"unknown size unit in {value!r}")
    return -(-int(float(match.group(1)) * factor) // 1024**2)


def size_bytes(value: str | int) -> int:
    """A size in bytes, exactly as Incus reads it (the disk budget of endpoints.toml).

    Args:
        value: Bytes, or a size as :func:`size_mib` takes it.

    Returns:
        The size in whole bytes, rounded down (never more than Incus enforces).

    Raises:
        PinkaFilterError: If the size is malformed.
    """
    match = SIZE_RE.match(str(value).strip())
    if not match:
        raise PinkaFilterError(f"not a size: {value!r}")
    unit = match.group(2) or ""
    factor = SIZE_FACTORS.get(unit if unit.endswith("B") else unit.lower())
    if factor is None:
        raise PinkaFilterError(f"unknown size unit in {value!r}")
    whole, _, fraction = match.group(1).partition(".")
    exact = int(whole) * factor
    if fraction:
        exact += int(fraction) * factor // 10 ** len(fraction)
    return exact


def cpuset_cpus(spec: str | None) -> list[int]:
    """The CPUs of a Linux cpuset list (``cpuset_services``, ``cpuset_targets``).

    Args:
        spec: Such as ``0-5`` or ``0-3,8``; empty or None for none.

    Returns:
        The CPU numbers, sorted, without duplicates.

    Raises:
        PinkaFilterError: If the list is malformed or a range is reversed.
    """
    text = (spec or "").replace(" ", "")
    if not text:
        return []
    if not CPUSET_RE.match(text):
        raise PinkaFilterError(f"not a cpuset list: {spec!r}")
    cpus: set[int] = set()
    for part in text.split(","):
        first, _, last = part.partition("-")
        low, high = int(first), int(last or first)
        if low > high:
            raise PinkaFilterError(f"reversed range {part!r} in {spec!r}")
        cpus.update(range(low, high + 1))
    return sorted(cpus)


def account_ids(
    accounts: Mapping[str, str], passwd: Mapping[str, Sequence[Any]]
) -> dict[str, dict[str, str]]:
    """The UID and GID of each account, by the key it is listed under.

    Args:
        accounts: Key (such as a .env prefix) to account name.
        passwd: ``getent passwd`` (name to fields; the UID is the second, the
            GID the third).

    Returns:
        Key to ``{"uid": ..., "gid": ...}``, both empty for an account that
        does not exist (yet: a check-mode run on a fresh host).
    """
    found = {}
    for key, name in accounts.items():
        fields = passwd.get(name) or []
        uid, gid = (str(fields[1]), str(fields[2])) if len(fields) > 2 else ("", "")  # noqa: PLR2004
        found[key] = {"uid": uid, "gid": gid}
    return found


# The system's default UID_MIN/GID_MIN and UID_MAX/GID_MAX (login.defs): the
# IDs above the removed accounts' stay in the range of ordinary accounts.
ID_MIN = 1000
ID_MAX = 60000


def _decimal(value: Any) -> bool:  # noqa: ANN401 - a getent or record field
    return re.fullmatch(r"[0-9]+", str(value)) is not None


def _recorded_max(entries: Iterable[Mapping[str, Any]], key: str) -> int:
    values = [str(e.get(key) or "") for e in entries]
    return max((int(v) for v in values if re.fullmatch(r"[0-9]+", v)), default=0)


def _next_free(floor: int, used: set[int], what: str) -> int:
    candidate = max(floor, ID_MIN - 1) + 1
    while candidate in used:
        candidate += 1
    if candidate > ID_MAX:
        raise PinkaFilterError(
            f"no free {what} above {floor} up to {ID_MAX} for a new researcher or group of pinka; "
            "the record of "
            "removed accounts takes them"
        )
    used.add(candidate)
    return candidate


def removed_record_problems(text: str | None) -> str:
    """Why the record of removed accounts cannot be read, or "" (as the uninstall module reads it).

    Args:
        text: The record's content.

    Returns:
        "" for a JSON object whose ``accounts`` is a list of objects, each
        with a decimal ``uid`` and ``gid``; else what is wrong.
    """
    try:
        data = json.loads(text or "")
    except ValueError:
        return "it is no JSON"
    entries = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        return "its accounts are no list of entries"
    for entry in entries:
        if not (
            re.fullmatch(r"[0-9]+", str(entry.get("uid", "")))
            and re.fullmatch(r"[0-9]+", str(entry.get("gid", "")))
        ):
            return f"the entry of {entry.get('name')!r} has no numeric UID and GID"
    return ""


def kept_root_ids(roots: Iterable[Any] | None) -> list[dict[str, str]]:
    """The IDs of the accounts and groups kept with lab roots kept elsewhere, as ID entries.

    Args:
        roots: The install record's ``kept_lab_roots`` (``uids``, ``gids``).

    Returns:
        One ``{"uid": ...}`` or ``{"gid": ...}`` entry per decimal ID, for ``fresh_ids``.
    """
    entries = []
    for root in roots or []:
        if not isinstance(root, Mapping):
            continue
        for key, ids in (("uid", root.get("uids")), ("gid", root.get("gids"))):
            entries += [{key: str(i)} for i in ids or [] if _decimal(i)]
    return entries


def fresh_ids(
    names: Iterable[str],
    removed: Iterable[Mapping[str, Any]] | None,
    passwd: Mapping[str, Sequence[Any]],
    group: Mapping[str, Sequence[Any]],
    groups: Iterable[str] = (),
) -> dict[str, dict[str, Any]]:
    """IDs for what a later install creates, above every one the record of removed accounts holds.

    Args:
        names: The researchers to create (not in ``/etc/passwd`` yet).
        removed: The record of removed accounts' entries (``uid``, ``gid``).
        passwd: ``getent passwd`` (name to fields; the UID is the second).
        group: ``getent group`` (name to fields; the GID is the second).
        groups: Other groups pinka creates with ordinary GIDs (``pinka``,
            ``pinka-admin``): one that does not exist yet gets a GID from the
            same allocation, so it never takes a recorded or a chosen GID.

    Returns:
        ``{"groups": {name: gid}, "accounts": {name: {"uid": ..., "gid": ...}}}``:
        the next free IDs above every recorded one (and never below
        ID_MIN); a researcher's ``gid`` is "" when a group of the name
        exists already (users_groups refuses such a researcher). Both empty
        without a recorded entry: the system picks the IDs as before.

    Raises:
        PinkaFilterError: No free ID is left up to ID_MAX.
    """
    entries = [e for e in removed or [] if isinstance(e, Mapping)]
    if not entries:
        return {"groups": {}, "accounts": {}}
    used_uids = {int(f[1]) for f in passwd.values() if len(f) > 1 and _decimal(f[1])}
    used_gids = {int(f[1]) for f in group.values() if len(f) > 1 and _decimal(f[1])}
    used_gids |= {int(f[2]) for f in passwd.values() if len(f) > 2 and _decimal(f[2])}  # noqa: PLR2004
    uid_floor, gid_floor = _recorded_max(entries, "uid"), _recorded_max(entries, "gid")
    chosen_groups = {
        str(name): str(_next_free(gid_floor, used_gids, "GID"))
        for name in groups
        if name not in group
    }
    accounts = {}
    for name in names:
        uid = _next_free(uid_floor, used_uids, "UID")
        gid = "" if name in group else str(_next_free(gid_floor, used_gids, "GID"))
        accounts[str(name)] = {"uid": str(uid), "gid": gid}
    return {"groups": chosen_groups, "accounts": accounts}


def researcher_memberships(
    researchers: Sequence[Mapping[str, Any]], existing: Sequence[str]
) -> list[dict[str, str]]:
    """The lab groups pinka adds to researcher accounts that existed before it.

    Args:
        researchers: The ``researchers`` list (``name``, ``admin``).
        existing: Names of the accounts that existed before pinka.

    Returns:
        ``{user, group}`` for ``pinka`` and, for admins, ``pinka-admin``.
    """
    found: list[dict[str, str]] = []
    for researcher in researchers:
        name = str(researcher["name"])
        if name not in existing:
            continue
        groups = ["pinka", "pinka-admin"] if researcher.get("admin") else ["pinka"]
        found.extend({"user": name, "group": group} for group in groups)
    return found


def new_memberships(
    users: Iterable[str], group: str, members: Iterable[str]
) -> list[dict[str, str]]:
    """The memberships of ``group`` pinka is about to add, for the install record.

    Args:
        users: Accounts pinka puts in the group.
        group: The group.
        members: Its members now.

    Returns:
        ``{user, group}`` for every account not yet a member.
    """
    present = set(members)
    return [{"user": str(u), "group": group} for u in users if str(u) not in present]


def settings_before(lines: Iterable[str], wanted: Mapping[str, Any]) -> dict[str, str]:
    """The settings pinka is about to change, with their values now.

    Args:
        lines: ``name=value`` lines as the host reports them.
        wanted: Each setting's value as pinka sets it.

    Returns:
        Every setting the host reports whose value differs from pinka's, with
        its value now (blanks collapsed). A setting reported without a value
        is left out: there is nothing to set back.
    """
    found: dict[str, str] = {}
    for line in lines:
        name, sep, value = str(line).partition("=")
        value = " ".join(value.split())
        if sep and name in wanted and value and value != " ".join(str(wanted[name]).split()):
            found[name] = value
    return found


def _incus_names(text: str) -> set[str]:
    """The object names of an ``incus query`` listing (URLs, or objects with a name)."""
    try:
        listing = json.loads(text) if text else []
    except ValueError:
        return set()
    names = set()
    for entry in listing if isinstance(listing, list) else []:
        if isinstance(entry, Mapping):
            names.add(str(entry.get("name", "")))
        else:
            names.add(urllib.parse.unquote(str(entry).split("?", 1)[0].rsplit("/", 1)[-1]))
    return names


def incus_described(
    listings: Mapping[str, Sequence[Mapping[str, Any]]],
    wanted: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[str]:
    """The Incus objects that carry the name and the description pinka gives its own.

    Args:
        listings: What Incus lists, by kind (``pool``, ``project``).
        wanted: Pinka's own of each kind, with ``name`` and ``description``.

    Returns:
        ``kind:name`` of each.
    """
    return [
        f"{kind}:{entry['name']}"
        for kind, entries in listings.items()
        for entry in entries
        if any(
            (w["name"], w["description"]) == (entry.get("name"), entry.get("description"))
            for w in wanted.get(kind, [])
        )
    ]


def incus_new_objects(found: Mapping[str, str], desired: Mapping[str, Any]) -> list[str]:
    """The Incus objects pinka is about to create on an Incus it did not install.

    Args:
        found: Each listing's ``incus query`` output (JSON, empty when the query
            failed): ``storage-pools``, ``networks``, ``network-acls``,
            ``projects``, ``certificates`` and ``profiles:<project>``.
        desired: ``pool`` (a name), ``networks``, ``acls``, ``projects`` and
            ``certificates`` (lists of names) and ``profiles`` (``{project, name}``).

    Returns:
        ``<kind>:<name>`` of every desired object that does not exist yet
        (``profile:<project>/<name>``), sorted.
    """
    wanted = [
        ("pool", "storage-pools", [desired.get("pool")]),
        ("network", "networks", desired.get("networks", [])),
        ("acl", "network-acls", desired.get("acls", [])),
        ("project", "projects", desired.get("projects", [])),
        ("certificate", "certificates", desired.get("certificates", [])),
    ]
    new = [
        f"{kind}:{name}"
        for kind, listing, names in wanted
        for name in names
        if name and str(name) not in _incus_names(found.get(listing, ""))
    ]
    for profile in desired.get("profiles", []):
        project, name = str(profile["project"]), str(profile["name"])
        if name not in _incus_names(found.get(f"profiles:{project}", "")):
            new.append(f"profile:{project}/{name}")
    return sorted(new)


def incus_preexisting_networks(found: Mapping[str, str]) -> list[str]:
    """The managed networks an Incus pinka did not install has when pinka adopts it.

    The install record keeps the first list (``incus_preexisting_networks``),
    so it names what was there before pinka created anything, a personal
    network incus-user made before pinka included (pinka uses it, never
    created it, and uninstall keeps it); doctor reports these as
    pre-existing, never as unknown.

    Args:
        found: The listings of :func:`incus_new_objects`; ``networks`` is read
            (``/1.0/networks?recursion=1``: the host's own interfaces are
            listed too, unmanaged, and left out).

    Returns:
        The names, sorted.

    Raises:
        PinkaFilterError: If the networks could not be listed (a failed query
            must not record an empty list, which stays).
    """
    text = found.get("networks", "")
    try:
        listing = json.loads(text) if text else None
    except ValueError:
        listing = None
    if not isinstance(listing, list) or not all(isinstance(e, Mapping) for e in listing):
        raise PinkaFilterError("the Incus networks could not be listed, so none are recorded")
    return sorted(
        str(entry.get("name", ""))
        for entry in listing
        if isinstance(entry, Mapping) and entry.get("managed", True) and entry.get("name")
    )


def incus_config_before(
    document: str, wanted: Mapping[str, Any], project: str | None = None
) -> dict[str, str]:
    """The server's or a project's settings pinka is about to change, as they are.

    Args:
        document: ``incus query /1.0`` or ``incus query /1.0/projects/<project>`` (JSON).
        wanted: The configuration pinka sets.
        project: The project, for a project's settings.

    Returns:
        ``incus:config:<key>`` (the server) or ``incus:project:<project>:<key>``
        with the value now ("" when unset) for every key whose value differs
        from pinka's.
    """
    try:
        config = (json.loads(document) or {}).get("config") or {}
    except (ValueError, AttributeError):
        return {}
    prefix = "incus:config:" if project is None else f"incus:project:{project}:"
    return {
        f"{prefix}{key}": str(config.get(key, ""))
        for key, value in wanted.items()
        if str(config.get(key, "")) != str(value)
    }


def key_entries(text: str, user: str) -> list[dict[str, str]]:
    """The keys of a ``users/<name>.pub`` file as install record entries.

    Args:
        text: The file's content.
        user: The account.

    Returns:
        ``{user, key}`` for every non-empty line that is not a comment.
    """
    lines = (line.strip() for line in text.splitlines())
    return [{"user": user, "key": line} for line in lines if line and not line.startswith("#")]


def subnet(pools: Sequence[Mapping[str, Any]], index: int) -> str:
    """The ``index``-th subnet of the first Docker address pool.

    pinka's Compose networks take explicit subnets from its own pool, the
    same on every install, instead of Docker's ``default-address-pools``.

    Args:
        pools: ``docker_address_pools`` (``base``, ``size``).
        index: Which subnet of the pool.

    Returns:
        The subnet, for example ``172.30.0.0/24``.

    Raises:
        ValueError: If the pool has no such subnet.
    """
    pool = pools[0]
    network = ipaddress.ip_network(str(pool["base"]))
    for number, candidate in enumerate(network.subnets(new_prefix=int(pool["size"]))):
        if number == index:
            return str(candidate)
    raise ValueError(f"{network} has no subnet {index} of size /{pool['size']}")


LISTENER_RE = re.compile(r"^(?P<proto>tcp|udp)/(?P<port>[0-9]{1,5})\Z")
WILDCARDS = ("0.0.0.0", "::")  # noqa: S104 - addresses read from the host profile
DOCKER_PROXY = "docker-proxy"
ACCEPTED_LOGIN_RE = re.compile(
    r"Accepted publickey for (?P<user>[a-z_][a-z0-9_-]*) from (?P<address>[0-9a-fA-F:.]+) port "
)
# The processes that log sshd's authentications (sshd-session from OpenSSH 9.8).
SSHD_COMMS = frozenset({"sshd", "sshd-session"})
TAILNET_V6 = "fd7a:115c:a1e0::/48"


def _family(address: str) -> str:
    """``ip`` or ``ip6``: the nftables address family of an address."""
    return "ip6" if ":" in address else "ip"


def listener_rules(
    access: Mapping[str, Any], close: Sequence[str], closed: Sequence[str] = ()
) -> dict[str, list[Any]]:
    """The pre-existing listeners the firewall keeps and closes.

    On a shared host every listener preflight found stays reachable as it was,
    unless the owner consented to close it; the strict policy already admits
    the listeners marked ``admitted``. A dedicated host keeps and closes none:
    its strict policy is the default. A listener that serves the install's
    access path stays open while that path is open, whatever ``close`` says:
    it closes with the path, once the safeguard held (:func:`install_path`).

    Args:
        access: The install record's (or the host profile's) ``access``.
        close: ``firewall_close_listeners``: ``tcp/8080`` and the like.
        closed: The pre-existing access already closed (``pinka_closed_access``).

    Returns:
        ``kept`` and ``closed``: ``{name, proto, port, address, family}`` per
        listener (``name``: ``tcp/8080``); ``address`` and ``family`` are None
        for a listener on every address, which a dual-stack socket also serves
        over IPv4. ``held``: the names in ``close`` kept open for the install's
        access path.

    Raises:
        PinkaFilterError: If an entry of ``close`` is not ``tcp/<port>`` or
            ``udp/<port>``, names no recorded listener, or names a port Docker
            publishes for a container (forwarded to the container, so the
            host's input policy cannot close it, and a pre-existing Docker is
            never changed).
    """
    listeners = list(access.get("listeners") or [])
    names = {f"{item['proto']}/{item['port']}" for item in listeners}
    for entry in close:
        if not LISTENER_RE.match(str(entry)):
            raise PinkaFilterError(
                f"firewall_close_listeners: {entry!r} is not tcp/PORT or udp/PORT"
            )
        if str(entry) not in names:
            raise PinkaFilterError(
                f"firewall_close_listeners: {entry} is not a listener preflight recorded"
                f" ({', '.join(sorted(names)) or 'none'})"
            )
        if any(
            f"{item['proto']}/{item['port']}" == entry and item.get("process") == DOCKER_PROXY
            for item in listeners
        ):
            raise PinkaFilterError(
                f"firewall_close_listeners: {entry} is a port Docker publishes for a container;"
                " its traffic is forwarded to the container, so pinka's firewall cannot close it"
                " (pinka never changes a Docker Engine that existed before it)"
            )
    rules: dict[str, list[Any]] = {"kept": [], "closed": [], "held": []}
    if access.get("host") != "shared":
        return rules
    path = install_path(access, closed)
    for item in listeners:
        if item.get("admitted"):
            continue
        address = str(item["address"])
        wildcard = address in WILDCARDS
        name = f"{item['proto']}/{item['port']}"
        rule = {
            "name": name,
            "proto": str(item["proto"]),
            "port": int(item["port"]),
            "address": None if wildcard else address,
            "family": None if wildcard else _family(address),
        }
        serves_path = (
            path is not None
            and not path["closed"]
            and rule["proto"] == "tcp"
            and rule["port"] == path["port"]
            and (wildcard or address == path["address"])
        )
        if name in close and serves_path and name not in rules["held"]:
            rules["held"].append(name)
        side = rules["closed" if name in close and not serves_path else "kept"]
        if rule not in side:
            side.append(rule)
    return rules


def parents(path: str) -> list[str]:
    """The directories above an absolute path, top down, ``/`` and the path itself left out.

    Args:
        path: An absolute path; it is normalized first (``//``, ``.``, ``..``, a trailing ``/``).

    Returns:
        For ``/srv/data/pinka``: ``["/srv", "/srv/data"]``.

    Raises:
        PinkaFilterError: The path is not absolute.
    """
    if not str(path).startswith("/"):
        raise PinkaFilterError(f"not an absolute path: {path!r}")
    parts = [p for p in posixpath.normpath(str(path)).split("/") if p]
    return ["/" + "/".join(parts[:i]) for i in range(1, len(parts))]


def install_path(access: Mapping[str, Any], closed: Sequence[str]) -> dict[str, Any] | None:
    """The access path of the install, while it is pinka's to keep.

    Args:
        access: The install record's (or the host profile's) ``access``.
        closed: The pre-existing access already closed with consent
            (``pinka_closed_access``).

    Returns:
        ``{address, port, family, user, closed}`` for an SSH session that did
        not come over the tailnet; None for a console install or one over the
        tailnet, which pinka's policy keeps anyway.
    """
    session = access.get("session") or {}
    if session.get("via") != "ssh" or session.get("tailnet"):
        return None
    address = str(session["address"])
    return {
        "address": address,
        "port": int(session["port"]),
        "family": _family(address),
        "user": session.get("user"),
        "closed": "install_path" in closed,
    }


def tailnet_peers(status: str) -> list[str]:
    """The tailnet addresses of the node's peers, never its own.

    Args:
        status: ``tailscale status --json``; anything else gives no peers.

    Returns:
        Each peer's ``TailscaleIPs``, sorted.
    """
    try:
        data = json.loads(status)
    except ValueError:
        return []
    peers = (data.get("Peer") or {}) if isinstance(data, dict) else {}
    found = {
        str(address)
        for peer in peers.values()
        if isinstance(peer, dict)
        for address in peer.get("TailscaleIPs") or []
    }
    return sorted(found)


def tailnet_logins(
    journal: str,
    researchers: Iterable[str],
    peers: Iterable[str],
    tailnet: str = "100.64.0.0/10",
) -> list[dict[str, str]]:
    """The researchers' SSH key logins over the tailnet, from sshd's journal.

    The safeguard: the install's access path closes only after a
    successful key login of a researcher from a tailnet address in the same
    run. A line counts only when journald attributes it to root and to sshd
    (``_UID`` 0, ``_COMM`` ``sshd`` or ``sshd-session``: fields the sender
    cannot set), its message is sshd's ``Accepted publickey for <user> from
    <address> port``, the user is a researcher, and the address is one of a
    current tailnet peer's (``tailscale status``): not the host's own, which
    a login over loopback would show, and not an address of the tailnet's
    range on another network (carrier-grade NAT uses it too).

    Args:
        journal: sshd's journal since the run began, ``journalctl --output=json``.
        researchers: The researchers' names.
        peers: The tailnet addresses of the node's peers (:func:`tailnet_peers`).
        tailnet: The tailnet's IPv4 range (its IPv6 range is fd7a:115c:a1e0::/48).

    Returns:
        ``{user, address}`` per such login, in order.
    """
    names = set(researchers)
    known = {str(ipaddress.ip_address(p)) for p in peers}
    networks = [ipaddress.ip_network(tailnet), ipaddress.ip_network(TAILNET_V6)]
    found = []
    for line in journal.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("_UID") != "0":
            continue
        message = entry.get("MESSAGE")
        if entry.get("_COMM") not in SSHD_COMMS or not isinstance(message, str):
            continue
        match = ACCEPTED_LOGIN_RE.match(message)
        if match is None or match.group("user") not in names:
            continue
        try:
            address = ipaddress.ip_address(match.group("address"))
        except ValueError:
            continue
        in_tailnet = any(address.version == n.version and address in n for n in networks)
        if in_tailnet and str(address) in known:
            found.append({"user": match.group("user"), "address": str(address)})
    return found


def image_build_order(names: Iterable[str], specs: Mapping[str, Any]) -> list[str]:
    """The golden image blueprints in build order: each after the one it starts from.

    The order follows each blueprint's ``base.blueprint``: the first listed
    blueprint whose base is already placed (or that starts from an upstream
    image) comes next, so blueprints that start from the same base keep the
    order they were listed in, a list already in a valid order stays as it
    is, and the blueprints build in any order of the list (host_vars, an
    answers file, the installer). A name listed twice is built once.

    Args:
        names: The blueprints of the run, in any order.
        specs: Each blueprint's ``image.yaml``.

    Returns:
        The same blueprints, each after its base blueprint.

    Raises:
        PinkaFilterError: A base blueprint that is not built in this run, or
            bases that form a cycle, named.
    """
    listed = list(dict.fromkeys(str(name) for name in names))
    bases: dict[str, str] = {}
    for name in listed:
        base = (specs.get(name) or {}).get("base") or {}
        bases[name] = str(base.get("blueprint") or "") if isinstance(base, Mapping) else ""
    missing = [f"{name} (base {base})" for name, base in bases.items() if base not in ("", *bases)]
    if missing:
        raise PinkaFilterError(
            "golden image blueprints whose base blueprint is not built in this run: "
            + ", ".join(missing)
            + "; add the base blueprint to the list"
        )
    order: list[str] = []
    placed: set[str] = set()
    while len(order) < len(listed):
        ready = next(
            (n for n in listed if n not in placed and (not bases[n] or bases[n] in placed)), None
        )
        if ready is None:
            left = [n for n in listed if n not in placed]
            after = ", ".join(n for n in left if not _in_cycle(n, bases))
            raise PinkaFilterError(
                "golden image blueprints whose bases form a cycle: "
                + "; ".join(_base_cycles(left, bases))
                + (f" (and the blueprints that start from one: {after})" if after else "")
            )
        order.append(ready)
        placed.add(ready)
    return order


def _in_cycle(name: str, bases: Mapping[str, str]) -> bool:
    seen: set[str] = set()
    current = bases.get(name, "")
    while current and current not in seen:
        if current == name:
            return True
        seen.add(current)
        current = bases.get(current, "")
    return False


def _base_cycles(left: Sequence[str], bases: Mapping[str, str]) -> list[str]:
    """Each cycle of bases among ``left``, as ``a -> b -> a``, from its first listed name."""
    cycles: list[str] = []
    done: set[str] = set()
    for name in left:
        if name in done or not _in_cycle(name, bases):
            continue
        loop = [name]
        current = bases[name]
        while current != name:
            loop.append(current)
            current = bases[current]
        done.update(loop)
        cycles.append(" -> ".join([*loop, name]))
    return cycles


def unreached_handlers(noted: str, handlers: str, among: Sequence[str] = ()) -> list[str]:
    """The notifications an earlier run left open that a role's handlers answer.

    Args:
        noted: A JSON list of names, from the callback pinka_pending_handlers
            (empty: the callback is not enabled).
        handlers: The text of the role's ``handlers/main.yml``.
        among: Only these names, if any are given.

    Returns:
        The names, in the order they were noted.
    """
    known: set[str] = set()
    for handler in yaml.safe_load(handlers):
        topics = handler.get("listen", [])
        known |= {handler["name"], *([topics] if isinstance(topics, str) else topics)}
    if among:
        known &= set(among)
    return [str(name) for name in json.loads(noted or "[]") if name in known]


def owed(task: str) -> bool:
    """Whether the task of this name still has to act on a change, of this run or an earlier one.

    Args:
        task: The name of a task that others name in ``pinka_then``.

    Returns:
        What the callback pinka_pending_handlers keeps (false where it is not enabled).
    """
    return task in json.loads(os.environ.get("PINKA_OWED_TASKS") or "[]")


class FilterModule:
    """Ansible filter plugin entry point."""

    def filters(self) -> dict[str, Any]:
        """Return the filters.

        Returns:
            Filter name to function.
        """
        return {
            "pinka_release_identity": release_identity,
            "pinka_component_source": component_source,
            "pinka_lock_packages": lock_packages,
            "pinka_component_packages": component_packages,
            "pinka_component_repos": component_repos,
            "pinka_driver_supports_gpu": driver_supports_gpu,
            "pinka_lock_pinned": lock_pinned,
            "pinka_kernel_devel": kernel_devel,
            "pinka_rpm_version_compare": rpm_version_compare,
            "pinka_package_specs": package_specs,
            "pinka_repo_url": repo_url,
            "pinka_apt_pin_block": apt_pin_block,
            "pinka_fingerprints": fingerprint_from_colons,
            "pinka_scram_verifier": scram_verifier,
            "pinka_scram_matches": scram_matches,
            "pinka_config_hashes": config_hashes,
            "pinka_image_by_alias": image_by_alias,
            "pinka_image_build_order": image_build_order,
            "pinka_golden_image_problems": golden_image_problems,
            "pinka_golden_record_problems": golden_record_problems,
            "pinka_golden_image_drift": golden_image_drift,
            "pinka_golden_image_drifts": golden_image_drifts,
            "pinka_golden_drift_report": golden_drift_report,
            "pinka_dpkg_packages": dpkg_packages,
            "pinka_to_toml": to_toml,
            "pinka_socket_specs": socket_specs,
            "pinka_unit_hardening": unit_hardening,
            "pinka_cpuset_cpus": cpuset_cpus,
            "pinka_size_mib": size_mib,
            "pinka_size_bytes": size_bytes,
            "pinka_vault_keys": vault_keys,
            "pinka_researcher_memberships": researcher_memberships,
            "pinka_account_ids": account_ids,
            "pinka_fresh_ids": fresh_ids,
            "pinka_kept_root_ids": kept_root_ids,
            "pinka_removed_record_problems": removed_record_problems,
            "pinka_key_entries": key_entries,
            "pinka_new_memberships": new_memberships,
            "pinka_incus_described": incus_described,
            "pinka_incus_new_objects": incus_new_objects,
            "pinka_incus_preexisting_networks": incus_preexisting_networks,
            "pinka_incus_config_before": incus_config_before,
            "pinka_settings_before": settings_before,
            "pinka_subnet": subnet,
            "pinka_listener_rules": listener_rules,
            "pinka_install_path": install_path,
            "pinka_tailnet_logins": tailnet_logins,
            "pinka_tailnet_peers": tailnet_peers,
            "pinka_parents": parents,
            "pinka_unreached_handlers": unreached_handlers,
            "pinka_owed": owed,
        }
