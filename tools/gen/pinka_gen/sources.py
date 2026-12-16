"""Compile YAML sources to the JSON files that preflight reads."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import yaml
from pinka_test_distros import real_machine
from pinka_test_distros import results as test_results
from pinka_test_distros import targets as test_targets
from pinka_test_distros.harness import STAGES as TEST_STAGES

from pinka_preflight.detect.os_release import OsRelease
from pinka_preflight.matrix import match_os

VERSIONS_LOCK_PREFIX = "@versions.lock:"
# The lock's mark of a value not verified yet (pinka_gen.versions imports this module).
MARKER = "TODO(verify)"


def load_yaml(path: Path) -> Any:  # noqa: ANN401 - YAML document
    """Load a YAML file.

    Args:
        path: File path.

    Returns:
        The parsed document.
    """
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def jsonable(value: Any) -> Any:  # noqa: ANN401 - YAML value
    """Convert YAML dates to ISO strings, recursively.

    Args:
        value: Parsed YAML.

    Returns:
        A JSON-compatible structure.
    """
    if isinstance(value, dt.date | dt.datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    return value


def resolve_lock_refs(value: Any, lock: Any) -> Any:  # noqa: ANN401 - YAML value
    """Replace ``"@versions.lock:<dotted.key>"`` strings with values from the lock file.

    Args:
        value: Parsed YAML.
        lock: Parsed ``versions.lock.yml``.

    Returns:
        The structure with references resolved.

    Raises:
        KeyError: If a reference does not exist.
    """
    if isinstance(value, str) and value.startswith(VERSIONS_LOCK_PREFIX):
        node = lock
        for part in value[len(VERSIONS_LOCK_PREFIX) :].split("."):
            node = node[part]
        return node
    if isinstance(value, dict):
        return {k: resolve_lock_refs(v, lock) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_lock_refs(v, lock) for v in value]
    return value


def dump_json(data: Any, source: str) -> str:  # noqa: ANN401 - JSON document
    """Serialize generated JSON with a provenance key.

    Args:
        data: Document.
        source: Source file the JSON is generated from.

    Returns:
        Indented JSON with a trailing newline.
    """
    doc = {"_generated_from": f"{source} by tools/gen (make generate); do not edit", **data}
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


# The release keys of each source group's fixed releases, as the play's
# release identity forms them (ansible/filter_plugins/pinka.py,
# release_identity): SLES and openSUSE derivatives use Leap's.
RELEASE_KEY_PREFIXES = {
    "ubuntu": "ubuntu-",
    "debian": "debian-",
    "fedora": "fedora-",
    "rhel_like": "el-",
    "opensuse": "opensuse-leap-",
}


def rule_release_keys(rule: dict[str, Any], known: Iterable[str]) -> list[str] | None:
    """The release keys of the lock an OS rule of the support matrix covers.

    Args:
        rule: An OS rule with a ``source_group`` (lock references resolved).
        known: The release keys the lock names (``packages.nvidia_driver``).

    Returns:
        None for a rolling release (not pinned). The keys the rule's
        ``version_id`` or ``version_id_in`` name (``version_major_in`` on the
        RHEL-compatible releases). A derivative that takes its parent's
        release from a codename (``UBUNTU_CODENAME``, ``DEBIAN_CODENAME``)
        may be any key of the group the lock names; any other rule, none: a
        derivative mapped by its version or SLES may map to a key of another
        release (a Fedora derivative to ``el-<fedora version>``), so
        preflight cannot say that bootstrap installs a pinned driver there.
    """
    if rule.get("release_model") == "rolling":
        return None
    group = str(rule["source_group"])
    prefix = RELEASE_KEY_PREFIXES.get(group)
    if prefix is None:
        return []
    match = rule.get("match") or {}
    if "version_id" in match:
        versions = [match["version_id"]]
    elif "version_id_in" in match:
        versions = list(match["version_id_in"])
    elif group == "rhel_like" and "version_major_in" in match:
        versions = list(match["version_major_in"])
    elif str(rule.get("parent_from", "")).endswith("_CODENAME"):
        return sorted(k for k in known if k.startswith(prefix))
    else:
        return []
    return [f"{prefix}{v}" for v in versions]


def driver_pinned(lock_drivers: dict[str, Any], release_key: str) -> bool:
    """Whether the lock has verified driver pins for a release.

    As the play's ``pinka_lock_pinned`` filter decides it.
    """
    entry = lock_drivers.get(release_key)
    if not isinstance(entry, dict) or not entry:
        return False
    return not any(MARKER in str(v) for v in entry.values())


def rule_distros(rule: dict[str, Any]) -> list[str]:
    """The distribution IDs a support-matrix rule matches by ``ID`` (none for ``ID_LIKE``)."""
    match = rule.get("match") or {}
    if "id" in match:
        return [str(match["id"])]
    return [str(d) for d in match.get("id_in") or []]


def bootstrap_installs_nvidia_driver(
    drivers: dict[str, Any],
    group: str,
    release_keys: list[str] | None = None,
    lock_drivers: dict[str, Any] | None = None,
    distros: Sequence[str] = (),
) -> bool:
    """Whether bootstrap installs the NVIDIA driver on a source group's releases.

    With ``install_nvidia_driver: auto``.

    As provider_baremetal's ``nvidia.yml`` decides it: the group's entry, else
    the ``default`` one; bootstrap installs a driver whose entry names packages
    and has no ``verify`` (and, with ``distros``, lists every distribution ID
    the rule matches; a rule matched by ``ID_LIKE`` names none), on a
    fixed release only where the lock has verified pins of it, on a rolling
    release only when every package comes from one repository (no
    ``distro_packages`` beside a vendor's), and stops for every other.

    Args:
        drivers: ``components.nvidia_driver`` of ``ansible/component-sources.yml``.
        group: A source group.
        release_keys: The fixed releases' keys (:func:`rule_release_keys`), None
            for a rolling release; bootstrap installs only if it does on each.
        lock_drivers: ``packages.nvidia_driver`` of the lock.
        distros: The rule's distribution IDs (:func:`rule_distros`).

    Returns:
        True where bootstrap installs it.

    Raises:
        ValueError: For a verified driver from a community repository: the
            play installs it only with ``--allow-community-repos``, which
            preflight is not given, so preflight could not tell.
    """
    entry = drivers.get(group) or drivers["default"]
    listed = entry.get("distros")
    installs = (
        bool(entry.get("packages"))
        and "verify" not in entry
        and (listed is None or (bool(distros) and set(distros) <= set(listed)))
    )
    if installs and entry.get("source") == "community":
        raise ValueError(
            f"ansible/component-sources.yml: nvidia_driver of {group} comes from a community "
            "repository: preflight cannot tell whether bootstrap installs it (it is not given "
            "--allow-community-repos); give preflight that consent first"
        )
    if release_keys is None:
        return installs and not entry.get("distro_packages")
    return (
        installs
        and bool(release_keys)
        and all(driver_pinned(lock_drivers or {}, k) for k in release_keys)
    )


def pending_verification(
    rule: dict[str, Any],
    targets: test_targets.TargetFile,
    latest: dict[str, dict[str, Any]],
) -> bool:
    """Whether a release marked pending verification is still pending.

    It is, unless the latest run of every target of the release passed every
    stage of the harness: a passing run clears it, a later failing run brings
    it back. A run that does not name every stage as passed does not count.

    Args:
        rule: The OS rule (with ``pending_verification: true``).
        targets: ``tests/distros/targets.yml``.
        latest: The latest run of each target (:func:`test_results.latest`).

    Returns:
        True while pending.

    Raises:
        ValueError: If the rule matches more than one id and version_id, or no
            target tests the release.
    """
    match = rule["match"]
    if set(match) != {"id", "version_id"}:
        raise ValueError(
            f"the support matrix marks {match} pending_verification; only a rule that matches"
            " one id and one version_id can be"
        )
    mine = [
        t
        for t in targets.targets
        if t.os_id == match.get("id") and t.version_id == match.get("version_id")
    ]
    if not mine:
        raise ValueError(
            f"no target of tests/distros/targets.yml tests {match}, which the support"
            " matrix marks pending_verification"
        )
    return not all(_passed_every_stage(latest.get(t.id)) for t in mine)


def environment_pending(
    matrix: dict[str, Any],
    name: str,
    targets: test_targets.TargetFile,
    runs: list[dict[str, Any]],
    installs: list[dict[str, str]],
) -> bool:
    """Whether an environment marked pending verification is still pending.

    It is, unless the latest run that counts for it passed; a later failing
    run brings it back. For ``vm``, that is the latest ``make test-distros``
    run of any target on a supported release (every test VM is a ``vm``
    environment), which must have passed every stage. For ``baremetal`` and
    ``wsl2`` it is the latest full-install test on a bare-metal host or a WSL2
    host.

    Args:
        matrix: The support matrix (lock references resolved).
        name: The environment.
        targets: ``tests/distros/targets.yml``.
        runs: ``tests/distros/results.yml`` (:func:`test_results.load`).
        installs: ``tests/real-machine/results.yml`` (:func:`real_machine.load`).

    Returns:
        True while pending.

    Raises:
        ValueError: If no test verifies the environment.
    """
    if name == "vm":
        supported = {
            t.id
            for t in targets.targets
            if match_os(matrix, OsRelease(id=t.os_id, version_id=t.version_id))["tier"]
            == "supported"
        }
        return not _passed_every_stage(test_results.latest_of(runs, supported))
    if name not in real_machine.COUNTED_ROLES:
        raise ValueError(
            f"the support matrix marks the environment {name} pending_verification; no test"
            " verifies it"
        )
    latest = real_machine.latest(installs, name)
    return latest is None or latest["result"] != "passed"


def _passed_every_stage(record: dict[str, Any] | None) -> bool:
    stages = (record or {}).get("stages") or {}
    return all(stages.get(stage) == "passed" for stage in TEST_STAGES)


def tier_text(rule: dict[str, Any]) -> str:
    """The tier of a compiled OS rule or environment as the generated pages show it.

    Args:
        rule: An OS rule or an environment of :func:`support_matrix`.

    Returns:
        The tier, with "(pending verification)" while the rule is pending.
    """
    tier = str(rule["tier"])
    return f"{tier} (pending verification)" if rule.get("pending_verification") else tier


def support_matrix(root: Path) -> dict[str, Any]:
    """The compiled support matrix (:func:`support_matrix_json` without its provenance).

    Args:
        root: Component root.

    Returns:
        The matrix.
    """
    data = json.loads(support_matrix_json(root))
    data.pop("_generated_from")
    return dict(data)


def support_matrix_json(root: Path) -> str:
    """Compile ``preflight/support-matrix.yml``.

    Each OS rule with a ``source_group`` gets ``bootstrap_installs_nvidia_driver``
    from that group's ``nvidia_driver`` in ``ansible/component-sources.yml`` and,
    on a fixed release, the lock's driver pins of the rule's release keys. A
    rule marked ``pending_verification`` keeps it only while the latest
    ``make test-distros`` run of its targets has not passed
    (:func:`pending_verification`, from ``tests/distros/results.yml``). An
    environment marked so keeps it only while the latest run that counts for it
    has not passed (:func:`environment_pending`, from the same file and
    ``tests/real-machine/results.yml``).

    Args:
        root: Component root.

    Returns:
        JSON text.

    Raises:
        TypeError: If the support matrix is not a mapping.
        ValueError: From :func:`bootstrap_installs_nvidia_driver`,
            :func:`pending_verification` and :func:`environment_pending`.
    """
    lock = load_yaml(root / "versions.lock.yml")
    matrix = jsonable(load_yaml(root / "preflight/support-matrix.yml"))
    resolved = resolve_lock_refs(matrix, jsonable(lock))
    if not isinstance(resolved, dict):
        raise TypeError("support matrix must be a mapping")
    drivers = load_yaml(root / "ansible/component-sources.yml")["components"]["nvidia_driver"]
    lock_drivers = dict(lock["packages"]["nvidia_driver"])
    targets = test_targets.load(root / "tests/distros/targets.yml")
    runs = test_results.load(root / "tests/distros/results.yml")
    latest = test_results.latest(runs)
    installs = real_machine.load(root / "tests/real-machine/results.yml")
    for rule in resolved["os"]:
        if rule.get("pending_verification"):
            rule["pending_verification"] = pending_verification(rule, targets, latest)
        if "source_group" in rule:
            group = str(rule["source_group"])
            rule["bootstrap_installs_nvidia_driver"] = bootstrap_installs_nvidia_driver(
                drivers,
                group,
                rule_release_keys(rule, lock_drivers),
                lock_drivers,
                rule_distros(rule),
            )
    for name, environment in resolved["environment"].items():
        if environment.get("pending_verification"):
            environment["pending_verification"] = environment_pending(
                resolved, name, targets, runs, installs
            )
    return dump_json(
        resolved,
        "preflight/support-matrix.yml, ansible/component-sources.yml and versions.lock.yml"
        " (nvidia_driver), tests/distros/results.yml and tests/real-machine/results.yml"
        " (pending_verification)",
    )


def endpoints_json(root: Path) -> str:
    """Compile ``preflight/endpoints.yml``.

    Args:
        root: Component root.

    Returns:
        JSON text.
    """
    data = jsonable(load_yaml(root / "preflight/endpoints.yml"))
    if not isinstance(data, dict):
        raise TypeError("endpoints file must be a mapping")
    return dump_json(data, "preflight/endpoints.yml")


# The tailnet range a VM collector address must not fall into.
TAILNET_RANGE = "100.64.0.0/10"


def nvidia_gpus_json(root: Path) -> str:
    """Compile the GPU lists of the pinned NVIDIA driver releases for preflight.

    Args:
        root: Component root.

    Returns:
        JSON text: per driver release, the PCI device IDs its open kernel
        module supports and those it supports only with its proprietary
        module (``nvidia_driver_gpus.releases.<version>`` of versions.lock.yml).
    """
    lock = load_yaml(root / "versions.lock.yml")
    data = {
        "schema_version": 1,
        "drivers": {
            str(version): {
                name: sorted(str(i) for i in entry[name])
                for name in ("open_module", "proprietary_only")
            }
            for version, entry in sorted(lock["nvidia_driver_gpus"]["releases"].items())
        },
    }
    return dump_json(data, "versions.lock.yml (nvidia_driver_gpus)")


def lab_defaults_json(root: Path) -> str:
    """Compile the lab's default ports and addresses for preflight.

    Args:
        root: Component root.

    Returns:
        JSON text with the default ports (``pinka_default_ports``), the VM
        collector address and interface, the Docker address pools, the
        tailnet range, the Tailscale tags pinka gives a node it joins and
        the names of the Incus bridges pinka creates (exact names and
        prefixes, for the clash check against LXD), and the UDP ports
        pinka's strict input policy accepts on every interface besides the
        DHCP clients' (Tailscale's WireGuard port; the pre-existing access).
    """
    group_vars = load_yaml(root / "ansible/group_vars/all/main.yml")
    docker = load_yaml(root / "ansible/roles/docker/defaults/main.yml")
    firewall = load_yaml(root / "ansible/roles/firewall/defaults/main.yml")
    patterns = [
        str(p)
        for p in group_vars["pinka_incus_bridge_patterns"]
        + group_vars["pinka_incus_personal_bridge_patterns"]
    ]
    data = {
        "schema_version": 1,
        "ports": jsonable(group_vars["pinka_default_ports"]),
        "vm_collector": {
            "address": str(group_vars["vm_collector_address"]),
            "interface": str(group_vars["pinka_vm_otlp"]["interface"]),
        },
        "docker_address_pools": jsonable(docker["docker_address_pools"]),
        "tailnet": TAILNET_RANGE,
        "tailscale_tags": sorted(str(t) for t in group_vars["pinka_tailscale_tags"].values()),
        "incus_bridges": {
            "names": sorted(p for p in patterns if "*" not in p),
            "prefixes": sorted(p.removesuffix("*") for p in patterns if p.endswith("*")),
        },
        "admitted_udp_ports": [int(firewall["firewall_tailscale_udp_port"])],
    }
    return dump_json(
        data,
        "ansible/group_vars/all/main.yml, ansible/roles/docker/defaults/main.yml and"
        " ansible/roles/firewall/defaults/main.yml",
    )


GIB = 1024**3
# Sizes as Incus (300GiB, 2GB) and Docker (24G) write them; Docker's and the
# Prometheus units without "i" are powers of 2 as well, Incus's KB-TB are not.
SIZE_UNITS = {
    "B": 1,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
    "K": 1024,
    "M": 1024**2,
    "G": 1024**3,
    "T": 1024**4,
}
DECIMAL_UNITS = {"KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}
DAY_UNITS = {"h": 1 / 24, "d": 1, "w": 7, "y": 365}


def size_gib(value: Any, *, decimal: bool = True) -> float:  # noqa: ANN401 - YAML value
    """A size setting in GiB.

    Args:
        value: Bytes, or a number with a unit (``300GiB``, ``24G``, ``50GB``).
        decimal: KB-TB are powers of 10 (Incus); false reads them as powers of
            2 (Prometheus).

    Returns:
        The size in GiB.

    Raises:
        ValueError: If the size is malformed.
    """
    text = str(value).strip()
    number = text.rstrip("BKMGTi")
    unit = text[len(number) :]
    factors = {**SIZE_UNITS, **(DECIMAL_UNITS if decimal else {})}
    if not decimal:
        factors.update({k: SIZE_UNITS[k[0]] for k in DECIMAL_UNITS})
    if unit and unit not in factors:
        raise ValueError(f"not a size: {value!r}")
    return float(number) * factors.get(unit, 1) / GIB


def days(value: Any) -> float:  # noqa: ANN401 - YAML value
    """A retention setting in days.

    Args:
        value: Such as ``90d``, ``2160h`` or ``1w``.

    Returns:
        The number of days.

    Raises:
        ValueError: If the duration is malformed.
    """
    text = str(value).strip()
    if not text or text[-1] not in DAY_UNITS or not text[:-1].isdigit():
        raise ValueError(f"not a retention period: {value!r}")
    return float(int(text[:-1]) * DAY_UNITS[text[-1]])


def plan_defaults(root: Path) -> dict[str, Any]:
    """The requirements plan of the configured defaults.

    Args:
        root: Component root.

    Returns:
        The plan preflight uses without ``--plan``, from group_vars and the
        roles' defaults.
    """
    roles = root / "ansible/roles"
    group_vars = load_yaml(root / "ansible/group_vars/all/main.yml")
    incus = load_yaml(roles / "incus/defaults/main.yml")
    observability = load_yaml(roles / "observability/defaults/main.yml")
    backup = load_yaml(roles / "backup/defaults/main.yml")
    images = load_yaml(roles / "images/defaults/main.yml")
    docker = load_yaml(roles / "docker/defaults/main.yml")
    vllm = load_yaml(roles / "vllm/defaults/main.yml")
    if vllm["vllm_default_deployment"] is not None:
        raise ValueError("the default plan has no model: vllm_default_deployment must be null")
    caps = group_vars["training_caps"]
    memory_max = str(caps["memory_max"])
    return {
        "schema_version": 1,
        "node_role": str(group_vars["node_role"]),
        "inference": str(group_vars["inference"]),
        "srv_path": str(group_vars["pinka_root"]),
        "docker_data_root": str(docker["docker_data_root"]),
        "pool": {
            "source": str(incus["incus_pool_source"]),
            "size_gib": (
                None
                if str(incus["incus_pool_size"]) == "auto"
                else size_gib(incus["incus_pool_size"])
            ),
            "volume_size_gib": (
                None
                if str(incus["incus_pool_volume_size"]) == "auto"
                else size_gib(incus["incus_pool_volume_size"])
            ),
            "device": str(incus["incus_pool_device"]),
        },
        "concurrent_targets": int(incus["incus_concurrent_targets"]),
        "researchers": len(group_vars["researchers"]),
        "personal_disk_gib": size_gib(incus["incus_user_limits_defaults"]["limits.disk"]),
        "incus_disk": {
            "target_vm_root_gib": size_gib(incus["incus_target_vm_defaults"]["root_size"]),
            "target_vm_state_gib": size_gib(incus["incus_target_vm_defaults"]["size_state"]),
            "target_container_root_gib": size_gib(
                incus["incus_target_container_defaults"]["root_size"]
            ),
            "probe_client_root_gib": size_gib(incus["incus_probe_client_defaults"]["root_size"]),
            "build_root_gib": size_gib(incus["incus_build_instance_defaults"]["root_size"]),
            "build_state_gib": size_gib(incus["incus_build_instance_defaults"]["size_state"]),
            "bench_limits_disk_gib": None,
            "build_limits_disk_gib": None,
        },
        "model": None,
        "vllm_profile": str(vllm["vllm_profile"]),
        "images": [str(name) for name in images["images_blueprints"]],
        "gpu_exporter": str(observability["observability_gpu_exporter"]),
        "training": {
            "mode": str(group_vars["training"]),
            "memory_max_gib": None if memory_max == "auto" else size_gib(memory_max),
            "run_storage_max_gib": size_gib(caps["run_storage_max"]),
        },
        "retention": {
            "prometheus_days": days(observability["observability_prometheus_retention"]),
            "prometheus_size_gib": size_gib(
                observability["observability_prometheus_retention_size"], decimal=False
            ),
            "loki_days": days(observability["observability_loki_retention"]),
            "tempo_days": days(observability["observability_tempo_retention"]),
            "pg_dumps": int(backup["backup_pgdump_keep"]),
        },
    }


def serving_data(root: Path) -> dict[str, Any]:
    """The serving profiles' GPU minimums and models.catalog.yml's VRAM estimates.

    Args:
        root: Component root.

    Returns:
        ``profiles``: per serving profile (``vllm/profiles/*.yml``) its
        minimum GPU memory in GiB and its compute capability; ``models``: per
        model of ``models.catalog.yml`` (both lists) its expected VRAM in GiB
        per profile.

    Raises:
        ValueError: If a profile's name is not its file's name, or a model
            appears twice or names a profile that does not exist.
    """
    profiles = {}
    for path in sorted((root / "vllm/profiles").glob("*.yml")):
        profile = load_yaml(path)
        if str(profile["name"]) != path.stem:
            raise ValueError(f"{path.name}: its name {profile['name']!r} must be {path.stem!r}")
        gpu = profile["gpu"]
        profiles[str(profile["name"])] = {
            "min_vram_gib": float(gpu["min_memory_mib"]) / 1024,
            "compute_capability": str(gpu["compute_capability"]),
        }
    known = load_yaml(root / "models.catalog.yml")
    models = {}
    for entry in [*(known.get("models") or []), *(known.get("restricted") or [])]:
        fits = {
            str(name): float(fit["expected_vram_gib"])
            for name, fit in (entry.get("profiles") or {}).items()
        }
        if str(entry["id"]) in models:
            raise ValueError(f"models.catalog.yml: {entry['id']} appears twice")
        unknown = sorted(set(fits) - set(profiles))
        if unknown:
            raise ValueError(f"models.catalog.yml: {entry['id']} names unknown profiles {unknown}")
        models[str(entry["id"])] = fits
    return {"profiles": profiles, "models": models}


def requirements_json(root: Path) -> str:
    """Compile ``preflight/requirements.yml`` for the requirements computation.

    Args:
        root: Component root.

    Returns:
        JSON text: the source with, per container image, its reference and
        compressed size per platform (versions.lock.yml), per golden image
        blueprint its version and estimated size (``images/*/image.yaml``), the
        memory of the target profiles (the incus role), the serving data
        (:func:`serving_data`) and the default plan.

    Raises:
        ValueError: If the images listed and the lock's images differ, the
            default plan names a model (:func:`plan_defaults`), or the serving
            data is inconsistent (:func:`serving_data`).
    """
    data = jsonable(load_yaml(root / "preflight/requirements.yml"))
    lock = jsonable(load_yaml(root / "versions.lock.yml"))["containers"]["images"]
    if set(data["images"]) != set(lock):
        raise ValueError(
            "preflight/requirements.yml images must list every image of versions.lock.yml "
            f"containers.images: missing {sorted(set(lock) - set(data['images']))}, "
            f"unknown {sorted(set(data['images']) - set(lock))}"
        )
    data["images"] = {
        name: {
            **spec,
            "image": lock[name]["image"],
            "digest": lock[name]["digest"],
            "sizes": lock[name]["sizes"],
        }
        for name, spec in sorted(data["images"].items())
    }
    blueprints = {}
    for path in sorted((root / "images").glob("*/image.yaml")):
        blueprint = load_yaml(path)
        blueprints[str(blueprint["name"])] = {
            "version": str(blueprint["version"]),
            "type": str(blueprint["type"]),
            "estimated_size_gib": float(blueprint["estimated_size_gib"]),
        }
    data["blueprints"] = blueprints
    incus = load_yaml(root / "ansible/roles/incus/defaults/main.yml")
    data["disk"]["pool_file"] = f"{data['disk']['incus_dir']}/disks/{incus['incus_pool_name']}.img"
    data["target_memory_gib"] = {
        name: size_gib(incus[f"incus_{key}_defaults"]["memory"])
        for name, key in (
            ("container", "target_container"),
            ("vm", "target_vm"),
            ("probe_client", "probe_client"),
            ("build", "build_instance"),
        )
    }
    data["target_root_gib"] = {
        name: size_gib(incus[f"incus_{key}_defaults"]["root_size"])
        for name, key in (
            ("container", "target_container"),
            ("vm", "target_vm"),
            ("probe_client", "probe_client"),
            ("build", "build_instance"),
        )
    }
    data["target_root_gib"]["vm_state"] = size_gib(incus["incus_target_vm_defaults"]["size_state"])
    data["target_root_gib"]["build_state"] = size_gib(
        incus["incus_build_instance_defaults"]["size_state"]
    )
    data["serving"] = serving_data(root)
    data["defaults"] = plan_defaults(root)
    return dump_json(
        data,
        "preflight/requirements.yml, versions.lock.yml, images/*/image.yaml,"
        " vllm/profiles/*.yml, models.catalog.yml and the Ansible defaults",
    )
