"""The answers file: model, loading, checks and serialization.

An answers file holds every non-secret choice of the installer. The TUI builds
one screen by screen; ``bootstrap.sh --answers`` replays one. JSON Schema
(``installer/schema/answers.schema.json``) checks the structure;
:func:`problems` adds the rules that need the repository or several fields
(the device confirmation, disjoint cpusets, known models and blueprints, at
least one admin).
"""

from __future__ import annotations

import copy
import io
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import jsonschema
from ruamel.yaml import YAML

from pinka_installer import validators, yamlio
from pinka_platform import controlchars
from pinka_platform.schema import end_anchored

SCHEMA_VERSION = 1
# How a secret comes to the vault (the answers record the choice, never the value).
GENERATE = "generate"
PROVIDED = "provided"
SCHEMA_FILE = Path(__file__).resolve().parents[1] / "schema" / "answers.schema.json"
ANSWERS_HEADER = (
    "# Installer answers for {machine}, written by the pinka installer.\n"
    "# Replay: sudo ./bootstrap/bootstrap.sh --answers installer-answers/{machine}.yml \\\n"
    "#   --non-interactive --vault-password-file <file>\n"
    "# No secret values: provided secrets come from PINKA_SECRET_<NAME> variables.\n"
)


class AnswersError(ValueError):
    """An answers file that cannot be used, with every problem found."""

    def __init__(self, problems: list[str]) -> None:
        """Collect the problems.

        Args:
            problems: One message per problem (``path: message``).
        """
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class Machine:
    """Step 4: the machine (the node role on step 5)."""

    name: str = ""
    lab_mode: str = "production"
    node_role: str = "full"
    provider: str = "auto"
    power_policy: str = "lab_session_inhibit"
    srv_path: str = "/srv/pinka"
    docker_data_root: str = "/var/lib/docker"
    firewall_backend: str = "auto"
    allow_community_repos: bool = False


@dataclass
class Resources:
    """Step 5, the capacity plan: expected resources, the CPU split, concurrent targets.

    Empty values are derived from the host.
    """

    expected_memory_gib: int | None = None
    expected_cpu_threads: int | None = None
    cpuset_services: str = ""
    cpuset_targets: str = ""
    postgres_shared_buffers: str = ""
    concurrent_targets: int = 2


@dataclass
class Storage:
    """Step 5, the capacity plan and its Storage device page: the Incus storage pool."""

    source: str = "loop"
    # auto: computed by preflight from the targets, the golden images and the
    # free space; or whole GiB.
    loop_size_gib: int | str = "auto"
    device: str = ""
    device_confirm: str = ""
    force_wipe: bool = False


@dataclass
class Researcher:
    """Step 6: one researcher (SSH keys live in ``users/<name>.pub``)."""

    name: str
    admin: bool = False
    display_name: str = ""
    grafana: bool = True


# Remote access answers written only when set (an empty tag means the default).
REMOTE_OPTIONAL = ("tailscale_tag", "close_listeners", "close_install_path")


@dataclass
class RemoteAccess:
    """Step 7: Tailscale and SSH."""

    tailscale_login: str = "interactive"
    tailscale_tag: str = ""
    accept_dns: bool = False
    grafana_tailscale_serve: bool = False
    tailscale_serve_consent: bool = False
    ssh_extra_allowed_interfaces: list[str] = field(default_factory=list)
    # Pre-existing access: listeners to close with consent,
    # and consent to close the install's access path under the safeguard.
    close_listeners: list[str] = field(default_factory=list)
    close_install_path: bool = False


@dataclass
class Gpu:
    """Step 5, the capacity plan and its NVIDIA driver and Serving pages: GPU and inference."""

    install_driver: str = "skip"
    accept_mok_enrollment: bool = False
    default_model: str = "none"
    vllm_profile: str = ""
    start_serving: bool = True


@dataclass
class Features:
    """The feature switches: what the lab installs and counts.

    ``inference``: ``auto`` (vLLM, its images and the model where the
    host's GPU can serve them), ``on`` (the same, and preflight refuses a host
    that cannot serve; never on a lab node) or ``off``; an inference node
    needs ``auto`` or ``on`` and is refused when it cannot serve (judged once
    a driver bootstrap installs is loaded). ``training``: ``auto``
    (jobs where the host has a usable GPU), ``cpu`` (also the CPU-only variant
    without one) or ``off``.
    """

    inference: str = "auto"
    training: str = "auto"


@dataclass
class Repository:
    """Step 8: the restic repository (``type`` decides which fields count)."""

    type: str = "later"
    host: str = ""
    user: str = ""
    path: str = ""
    url: str = ""

    def url_for_restic(self) -> str:
        """The repository as restic names it, or an empty string for ``later``.

        Returns:
            ``sftp:user@host:/path``, ``rest:https://...`` or a local path.
        """
        if self.type == "sftp":
            return f"sftp:{self.user}@{self.host}:{self.path}"
        if self.type == "rest":
            return f"rest:{self.url}"
        if self.type == "local":
            return self.path
        return ""


@dataclass
class Retention:
    """How many daily, weekly and monthly snapshots restic keeps."""

    daily: int = 7
    weekly: int = 4
    monthly: int = 12


@dataclass
class Backups:
    """Step 8: data and backups."""

    repository: Repository = field(default_factory=Repository)
    password: str = GENERATE
    schedule: str = "03:00"
    retention: Retention = field(default_factory=Retention)
    include_models: bool = False
    include_secrets: bool = False
    pg_dumps_kept: int = 7


@dataclass
class TelemetryRetention:
    """How long the telemetry stores keep their data."""

    prometheus: str = "90d"
    prometheus_size: str = "0"
    loki: str = "2160h"
    tempo: str = "720h"


@dataclass
class Source:
    """Step 10: a Git source of the platform release or of a content package."""

    repo: str = ""
    ref: str = ""
    path: str = ""
    tag_prefix: str = ""


@dataclass
class SourceTrust:
    """Step 10: how the platform's Git sources are trusted."""

    known_hosts: list[str] = field(default_factory=list)
    require_signed_tags: bool = False
    allowed_signers: list[str] = field(default_factory=list)


@dataclass
class GpuArbiter:
    """Step 5, Serving: the GPU arbiter."""

    after_boot: str = "serve"
    restore_after_training: bool = True


@dataclass
class TrainingCaps:
    """Step 5, Serving: this host's caps on training jobs."""

    timeout_seconds: int = 86400
    memory_max: str = "auto"
    cpus: int = 8
    dataset_max: str = "8G"
    run_storage_max: str = "16G"
    tmp_max: str = "1G"


@dataclass
class Secrets:
    """Step 13: which secrets are generated and which are provided (never values).

    ``platform`` holds the choice for each secret the platform's manifest
    names, by ``<service>.<name>``.
    """

    grafana_admin: str = "generate"
    hf_token: str = "none"  # noqa: S105 - none or provided, not a token
    store_vault_password: bool = False
    platform: dict[str, str] = field(default_factory=dict)


@dataclass
class Answers:
    """Every non-secret choice of one installation."""

    mode: str = "fresh"
    machine: Machine = field(default_factory=Machine)
    resources: Resources = field(default_factory=Resources)
    storage: Storage = field(default_factory=Storage)
    researchers: list[Researcher] = field(default_factory=list)
    researchers_removed: list[str] = field(default_factory=list)
    remote_access: RemoteAccess = field(default_factory=RemoteAccess)
    split_inference_peer: str = ""
    gpu: Gpu = field(default_factory=Gpu)
    features: Features = field(default_factory=Features)
    backups: Backups = field(default_factory=Backups)
    restore_snapshot: str = "latest"
    platform: Source = field(default_factory=Source)
    content: dict[str, Source] = field(default_factory=dict)
    source_trust: SourceTrust = field(default_factory=SourceTrust)
    platform_settings: dict[str, Any] = field(default_factory=dict)
    gpu_arbiter: GpuArbiter = field(default_factory=GpuArbiter)
    training_caps: TrainingCaps = field(default_factory=TrainingCaps)
    telemetry_retention: TelemetryRetention = field(default_factory=TelemetryRetention)
    images_build: list[str] = field(default_factory=list)
    secrets: Secrets = field(default_factory=Secrets)

    @property
    def tailscale_tag(self) -> str:
        """The Tailscale tag: the chosen one, else the lab mode's default."""
        default = "tag:pinka-qa" if self.machine.lab_mode == "staging" else "tag:pinka-lab"
        return self.remote_access.tailscale_tag or default

    @property
    def has_platform(self) -> bool:
        """Whether a platform is deployed (a standalone lab has none)."""
        return bool(self.platform.repo)

    def normalized(self) -> Answers:
        """A copy without the values of choices that do not apply.

        The TUI keeps them while the operator switches back and forth; the
        file has only what applies (a device pool has no loop size, a full
        node no peer).

        Returns:
            The normalized answers.
        """
        clean = copy.deepcopy(self)
        if clean.storage.source == "device":
            clean.storage.loop_size_gib = Storage().loop_size_gib
        else:
            clean.storage.device = clean.storage.device_confirm = ""
            clean.storage.force_wipe = False
        if clean.machine.node_role == "full":
            clean.split_inference_peer = ""
        if clean.mode != "restore":
            clean.restore_snapshot = "latest"
        repository = clean.backups.repository
        kept = _REPOSITORY_FIELDS[repository.type]
        for name in ("host", "user", "path", "url"):
            if name not in kept:
                setattr(repository, name, "")
        if not clean.has_platform:
            clean.platform = Source()
            clean.content = {}
            clean.source_trust = SourceTrust()
            clean.platform_settings = {}
            clean.secrets.platform = {}
        if clean.gpu.install_driver != "auto":
            clean.gpu.accept_mok_enrollment = False
        return clean

    def to_dict(self) -> dict[str, Any]:
        """The answers in the file format (only what applies, see :meth:`normalized`).

        Returns:
            A mapping that satisfies the answers schema.
        """
        clean = self.normalized()
        data: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "mode": clean.mode}
        data["machine"] = asdict(clean.machine)
        resources = {k: v for k, v in asdict(clean.resources).items() if v not in (None, "")}
        if resources:
            data["resources"] = resources
        storage: dict[str, Any] = {"source": clean.storage.source}
        if clean.storage.source == "loop":
            storage["loop_size_gib"] = clean.storage.loop_size_gib
        else:
            storage["device"] = clean.storage.device
            storage["device_confirm"] = clean.storage.device_confirm
            storage["force_wipe"] = clean.storage.force_wipe
        data["storage"] = storage
        data["researchers"] = [_researcher_dict(r) for r in clean.researchers]
        if clean.researchers_removed:
            data["researchers_removed"] = list(clean.researchers_removed)
        data["remote_access"] = {
            key: value
            for key, value in asdict(clean.remote_access).items()
            if value or key not in REMOTE_OPTIONAL
        }
        if clean.machine.node_role in ("lab", "inference") and clean.split_inference_peer:
            data["split_inference"] = {"peer": clean.split_inference_peer}
        gpu = asdict(clean.gpu)
        if not gpu["vllm_profile"]:
            del gpu["vllm_profile"]
        if not gpu["accept_mok_enrollment"]:
            del gpu["accept_mok_enrollment"]
        data["gpu"] = gpu
        data["features"] = asdict(clean.features)
        backups = asdict(clean.backups)
        backups["repository"] = _repository_dict(clean.backups.repository)
        data["backups"] = backups
        if clean.mode == "restore":
            data["restore"] = {"snapshot": clean.restore_snapshot}
        data["platform"] = asdict(clean.platform) if clean.has_platform else None
        if clean.has_platform:
            data["content"] = {name: asdict(s) for name, s in sorted(clean.content.items())}
            data["source_trust"] = asdict(clean.source_trust)
            data["platform_settings"] = copy.deepcopy(clean.platform_settings)
        data["gpu_arbiter"] = asdict(clean.gpu_arbiter)
        data["training_caps"] = asdict(clean.training_caps)
        data["telemetry_retention"] = asdict(clean.telemetry_retention)
        data["images"] = {"build": list(clean.images_build)}
        secrets = asdict(clean.secrets)
        if not secrets["platform"]:
            del secrets["platform"]
        else:
            secrets["platform"] = dict(sorted(secrets["platform"].items()))
        data["secrets"] = {"generate": "all", **secrets}
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Answers:
        """Build answers from a mapping that satisfies the schema.

        Args:
            data: A loaded answers file.

        Returns:
            The answers, with defaults for every optional field.
        """
        answers = cls(mode=str(data["mode"]))
        answers.machine = _build(Machine, data.get("machine", {}))
        answers.resources = _build(Resources, data.get("resources", {}))
        answers.storage = _build(Storage, data.get("storage", {}))
        answers.researchers = [_build(Researcher, r) for r in data.get("researchers", [])]
        answers.researchers_removed = list(data.get("researchers_removed", []))
        answers.remote_access = _build(RemoteAccess, data.get("remote_access", {}))
        answers.split_inference_peer = str((data.get("split_inference") or {}).get("peer", ""))
        answers.gpu = _build(Gpu, data.get("gpu", {}))
        answers.features = _build(Features, data.get("features") or {})
        backups = dict(data.get("backups", {}))
        repository = _build(Repository, backups.pop("repository", {}))
        retention = _build(Retention, backups.pop("retention", {}))
        answers.backups = _build(Backups, backups)
        answers.backups.repository = repository
        answers.backups.retention = retention
        answers.restore_snapshot = str((data.get("restore") or {}).get("snapshot", "latest"))
        answers.platform = _build(Source, data.get("platform") or {})
        answers.content = {
            str(name): _build(Source, value) for name, value in (data.get("content") or {}).items()
        }
        answers.source_trust = _build(SourceTrust, data.get("source_trust") or {})
        answers.platform_settings = copy.deepcopy(dict(data.get("platform_settings") or {}))
        answers.gpu_arbiter = _build(GpuArbiter, data.get("gpu_arbiter") or {})
        answers.training_caps = _build(TrainingCaps, data.get("training_caps") or {})
        answers.telemetry_retention = _build(
            TelemetryRetention, data.get("telemetry_retention") or {}
        )
        answers.images_build = list((data.get("images") or {}).get("build", []))
        secrets = {k: v for k, v in (data.get("secrets") or {}).items() if k != "generate"}
        answers.secrets = _build(Secrets, secrets)
        return answers


def _build[T](kind: type[T], values: Mapping[str, Any]) -> T:
    names = {f.name for f in fields(kind)}  # type: ignore[arg-type]
    return kind(**{k: copy.deepcopy(v) for k, v in values.items() if k in names})


def _researcher_dict(researcher: Researcher) -> dict[str, Any]:
    data: dict[str, Any] = {"name": researcher.name}
    if researcher.display_name:
        data["display_name"] = researcher.display_name
    data["admin"] = researcher.admin
    data["grafana"] = researcher.grafana
    return data


_REPOSITORY_FIELDS = {
    "sftp": ("host", "user", "path"),
    "rest": ("url",),
    "local": ("path",),
    "later": (),
}


def _repository_dict(repository: Repository) -> dict[str, Any]:
    keys = _REPOSITORY_FIELDS[repository.type]
    return {"type": repository.type, **{k: getattr(repository, k) for k in keys}}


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


def schema() -> dict[str, Any]:
    """The answers JSON Schema.

    Returns:
        The schema.
    """
    loaded: dict[str, Any] = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    return loaded


def schema_problems(data: object) -> list[str]:
    """Check a loaded answers file against the schema.

    Args:
        data: The loaded YAML.

    Returns:
        One ``path: message`` per violation.
    """
    validator = Validator(schema())
    # Every string of the file, keys included, whatever field it is.
    found = controlchars.problems(data)
    for error in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        where = "/".join(str(p) for p in error.absolute_path) or "(top)"
        found.append(f"{where}: {error.message}")
    return found


@dataclass(frozen=True)
class Context:
    """What the cross-field checks need from the repository and the host.

    Attributes:
        model_ids: Ids in ``models.lock.yml``.
        vllm_profiles: Profile names in ``vllm/profiles/``.
        blueprints: Golden image blueprints in ``images/``.
        service_accounts: The lab's own account names (infra_accounts).
        cpu_count: CPUs of the host, if known.
        interfaces: Network interfaces of the host, if known.
    """

    model_ids: frozenset[str] = frozenset()
    vllm_profiles: frozenset[str] = frozenset()
    blueprints: frozenset[str] = frozenset()
    service_accounts: frozenset[str] = frozenset()
    cpu_count: int | None = None
    interfaces: frozenset[str] | None = None


def _check(found: list[str], where: str, message: str | None) -> None:
    if message:
        found.append(f"{where}: {message}")


def problems(answers: Answers, context: Context) -> list[str]:
    """The rules that JSON Schema cannot express.

    Args:
        answers: The answers.
        context: Repository and host data.

    Returns:
        One ``path: message`` per problem.
    """
    found: list[str] = []
    machine = answers.machine
    _check(found, "machine/name", validators.hostname(machine.name))
    _check(found, "machine/srv_path", validators.absolute_path(machine.srv_path))
    _check(found, "machine/docker_data_root", validators.absolute_path(machine.docker_data_root))
    _resource_problems(found, answers.resources, context)
    _storage_problems(found, answers.storage)
    _researcher_problems(found, answers, context)
    remote = answers.remote_access
    _check(found, "remote_access/tailscale_tag", validators.tailscale_tag(answers.tailscale_tag))
    for name in remote.ssh_extra_allowed_interfaces:
        where = "remote_access/ssh_extra_allowed_interfaces"
        _check(found, where, validators.interface(name))
        if context.interfaces is not None and name not in context.interfaces:
            found.append(f"{where}: this host has no interface {name!r}")
    for name in remote.close_listeners:
        _check(found, "remote_access/close_listeners", validators.listener_name(name))
    if machine.node_role in ("lab", "inference") and answers.split_inference_peer:
        _check(found, "split_inference/peer", validators.hostname(answers.split_inference_peer))
        if answers.split_inference_peer == machine.name:
            found.append("split_inference/peer: the other node, not this machine")
    _gpu_problems(found, answers, context)
    _backup_problems(found, answers)
    if answers.mode == "restore":
        _check(found, "restore/snapshot", validators.snapshot(answers.restore_snapshot))
    _source_problems(found, answers)
    _retention_problems(found, answers)
    for name in answers.images_build:
        if context.blueprints and name not in context.blueprints:
            found.append(f"images/build: {validators.unknown_blueprint(name, context.blueprints)}")
    return found


def _resource_problems(found: list[str], resources: Resources, context: Context) -> None:
    for name in ("cpuset_services", "cpuset_targets"):
        value = getattr(resources, name)
        if value:
            _check(found, f"resources/{name}", validators.cpuset(value, context.cpu_count))
    _check(
        found,
        "resources/concurrent_targets",
        validators.concurrent_targets(resources.concurrent_targets),
    )
    if resources.cpuset_services and resources.cpuset_targets:
        _check(
            found,
            "resources/cpuset_targets",
            validators.cpusets_disjoint(resources.cpuset_services, resources.cpuset_targets),
        )


def _storage_problems(found: list[str], storage: Storage) -> None:
    if storage.source != "device":
        return
    if storage.device_confirm != storage.device:
        found.append(
            "storage/device_confirm: must repeat storage/device exactly; "
            "the disk is formatted only then"
        )


def _researcher_problems(found: list[str], answers: Answers, context: Context) -> None:
    names = [r.name for r in answers.researchers]
    for researcher in answers.researchers:
        _check(
            found,
            f"researchers/{researcher.name}",
            validators.username(researcher.name, context.service_accounts),
        )
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        found.append(f"researchers: listed twice: {', '.join(duplicates)}")
    if not any(r.admin for r in answers.researchers):
        found.append("researchers: at least one researcher must be an admin")
    removed_active = sorted(set(names) & set(answers.researchers_removed))
    if removed_active:
        found.append(f"researchers_removed: still active: {', '.join(removed_active)}")


def _gpu_problems(found: list[str], answers: Answers, context: Context) -> None:
    gpu = answers.gpu
    if gpu.default_model != "none" and gpu.default_model not in context.model_ids:
        found.append(f"gpu/default_model: {validators.unpinned_model(gpu.default_model)}")
    if gpu.vllm_profile and context.vllm_profiles and gpu.vllm_profile not in context.vllm_profiles:
        unknown = validators.unknown_profile(gpu.vllm_profile, context.vllm_profiles)
        found.append(f"gpu/vllm_profile: {unknown}")
    if gpu.accept_mok_enrollment and gpu.install_driver != "auto":
        found.append(
            "gpu/accept_mok_enrollment: bootstrap installs the driver only with "
            "install_driver: auto"
        )
    if answers.machine.node_role == "lab" and gpu.default_model != "none":
        found.append("gpu/default_model: a lab node serves no model (the inference node does)")
    if answers.machine.node_role == "inference" and answers.features.inference == "off":
        found.append(f"features/inference: {validators.INFERENCE_NODE_OFF}")
    if answers.machine.node_role == "lab" and answers.features.inference == "on":
        found.append(f"features/inference: {validators.LAB_ON}")


def _backup_problems(found: list[str], answers: Answers) -> None:
    backups = answers.backups
    repository = backups.repository
    if repository.type != "later":
        _check(
            found,
            "backups/repository",
            validators.restic_repository(repository.url_for_restic()),
        )
    _check(found, "backups/schedule", validators.time_of_day(backups.schedule))
    if answers.mode == "restore" and repository.type == "later":
        found.append("backups/repository: restore mode needs the repository to restore from")


def _retention_problems(found: list[str], answers: Answers) -> None:
    retention = answers.telemetry_retention
    for name, units in (("prometheus", "hdwy"), ("loki", "hdwy"), ("tempo", "h")):
        _check(
            found,
            f"telemetry_retention/{name}",
            validators.retention_period(getattr(retention, name), units),
        )
    _check(
        found,
        "telemetry_retention/prometheus_size",
        validators.prometheus_size(retention.prometheus_size),
    )
    if answers.backups.pg_dumps_kept < 1:
        found.append("backups/pg_dumps_kept: keep at least one dump")


def _source_problems(found: list[str], answers: Answers) -> None:
    caps = answers.training_caps
    _check(found, "training_caps/memory_max", validators.memory_max(caps.memory_max))
    for name in ("dataset_max", "run_storage_max", "tmp_max"):
        _check(found, f"training_caps/{name}", validators.cap_size(getattr(caps, name)))
    if not answers.has_platform:
        if answers.content or answers.platform_settings or answers.secrets.platform:
            found.append("content: there is no platform (platform: null) to use it")
        return
    if answers.machine.node_role == "inference":
        found.append("platform: an inference node runs no platform")
    found.extend(
        validators.platform_sources(
            asdict(answers.platform), {n: asdict(s) for n, s in answers.content.items()}
        )
    )
    trust = answers.source_trust
    if trust.require_signed_tags and not trust.allowed_signers:
        found.append("source_trust/allowed_signers: signed tags need at least one allowed signer")
    for service, value in answers.platform_settings.items():
        if not isinstance(value, Mapping):
            found.append(f"platform_settings/{service}: must be a mapping of settings")
    for key in answers.secrets.platform:
        _check(found, f"secrets/platform/{key}", validators.platform_secret_key(key))


def _yaml() -> YAML:
    yaml = yamlio.round_trip()
    yaml.default_flow_style = False
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 100
    return yaml


def load(path: Path, context: Context | None = None) -> Answers:
    """Load and check an answers file.

    Args:
        path: The file.
        context: Repository and host data for the cross-field checks.

    Returns:
        The answers.

    Raises:
        AnswersError: With every schema violation and problem.
    """
    data = YAML(typ="safe").load(path.read_text(encoding="utf-8"))
    found = schema_problems(data)
    if found:
        raise AnswersError(found)
    answers = Answers.from_dict(data)
    found = problems(answers, context or Context())
    if found:
        raise AnswersError(found)
    return answers


def dumps(answers: Answers) -> str:
    """Serialize answers with the managed header.

    Args:
        answers: The answers.

    Returns:
        YAML text that satisfies the schema.
    """
    stream = io.StringIO()
    _yaml().dump(answers.to_dict(), stream)
    return ANSWERS_HEADER.format(machine=answers.machine.name) + stream.getvalue()


def secret_names(answers: Answers) -> list[str]:
    """The ``PINKA_SECRET_<NAME>`` variables a non-interactive replay reads.

    Args:
        answers: The answers.

    Returns:
        Names of the provided (not generated) secrets.
    """
    names = []
    if answers.remote_access.tailscale_login == "auth_key":
        names.append("TAILSCALE_AUTHKEY")
    backups = answers.backups
    if backups.password == "provided" and backups.repository.type != "later":  # noqa: S105
        names.append("RESTIC_PASSWORD")
    if answers.secrets.grafana_admin == "provided":
        names.append("GRAFANA_ADMIN_PASSWORD")
    if answers.secrets.hf_token == "provided":  # noqa: S105 - the choice, not a token
        names.append("HF_TOKEN")
    for key, choice in sorted(answers.secrets.platform.items()):
        if choice == PROVIDED:
            names.append(platform_secret_variable(key)[len("PINKA_SECRET_") :])
    return names


def platform_secret_variable(key: str) -> str:
    """The environment variable of a platform secret in a non-interactive replay.

    Args:
        key: ``<service>.<name>`` of a secret the manifest names.

    Returns:
        ``PINKA_SECRET_PLATFORM_<SERVICE>_<NAME>``, upper case, every other
        character than a letter or a digit replaced by ``_``.
    """
    return "PINKA_SECRET_PLATFORM_" + re.sub(r"[^A-Z0-9]", "_", key.upper())
