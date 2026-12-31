"""The observability role: collector, Prometheus, Loki, Tempo and Grafana configuration.

Every listener must be on 127.0.0.1 (or the VM listener address with
vm_targets), the collector pipelines must use defined components, and the
dashboards must only use the provisioned data sources. The configurations
were also checked with the pinned releases' own validators while writing
them (otelcol-contrib validate, promtool, loki -verify-config,
tempo -config.verify); these tests keep their structure from drifting.
"""

from __future__ import annotations

import configparser
import contextlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from ansible_testlib import (
    GROUP_VARS,
    INFRA,
    ROLES,
    _templar,
    ansible_vars,
    evaluate,
    fixture_profile,
    load_yaml,
    render_file,
    render_template,
)

CONFIG = INFRA / "config"
TEMPLATES = (
    "otel/gateway.yaml",
    "otel/journald.yaml",
    "prometheus/prometheus.yml",
    "loki/loki.yaml",
    "tempo/tempo.yaml",
    "grafana/provisioning/datasources/pinka.yaml",
    "grafana/provisioning/dashboards/pinka.yaml",
)
DASHBOARDS = sorted((CONFIG / "grafana" / "dashboards").glob("*.json"))
LISTEN_KEYS = re.compile(r"(endpoint|listen_address|http_listen_address|grpc_listen_address|host)$")


# What the rendering of a platform with a database and dashboards holds.
PLATFORM = {
    "database": {"platform": "demo", "database": "demo", "grafana": "demo_grafana"},
    "dashboards": {"folder": "demo", "dir": "/srv/pinka/platforms/demo/releases/v1/dashboards"},
}


def obs_vars(
    vm: bool = False,
    gpu: bool = False,
    node_role: str = "full",
    platform: bool = True,
    training: bool | None = None,
) -> dict[str, Any]:
    profile = fixture_profile("ubuntu2404-baremetal-nvidia-driver-loaded")
    # The flags after the switches: training on the GPU follows gpu
    # unless a test sets it.
    features = {
        **profile["features"],
        "vm_targets": vm,
        "gpu_inference": gpu,
        "gpu_training": gpu if training is None else training,
    }
    variables: dict[str, Any] = {
        "host_profile": profile,
        "pinka_features": features,
        "node_role": node_role,
        "vault_postgres_passwords": {"demo_grafana": "test"},
        "vault_grafana_admin_password": "test-admin",
        "active_platform": PLATFORM if platform else {},
    }
    return ansible_vars(
        GROUP_VARS,
        ROLES / "observability" / "defaults" / "main.yml",
        ROLES / "observability" / "vars" / "main.yml",
        **variables,
    )


def rendered(name: str, **kwargs: Any) -> Any:
    return yaml.safe_load(render_file(CONFIG / f"{name}.j2", obs_vars(**kwargs)))


def listen_addresses(node: Any, path: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            where = f"{path}.{key}"
            if isinstance(value, (dict, list)):
                found += listen_addresses(value, where)
            elif LISTEN_KEYS.search(str(key)) and isinstance(value, str):
                found.append((where, value))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += listen_addresses(value, f"{path}[{index}]")
    return found


@pytest.mark.parametrize("name", TEMPLATES)
def test_templates_render_with_headers(name: str) -> None:
    text = render_file(CONFIG / f"{name}.j2", obs_vars(vm=True, gpu=True))
    assert text.startswith(f"# Managed by pinka (config/{name}.j2).")
    assert yaml.safe_load(text)


@pytest.mark.parametrize("vm", [False, True])
def test_collector_listens_only_on_loopback_and_the_vm_address(vm: bool) -> None:
    allowed = {"127.0.0.1"} | ({"198.18.0.1"} if vm else set())
    for name in ("otel/gateway.yaml", "otel/journald.yaml"):
        config = rendered(name, vm=vm)
        for where, value in listen_addresses(config.get("receivers", {})) + listen_addresses(
            config.get("extensions", {})
        ):
            if "file_storage" in where:
                continue
            assert value.rsplit(":", 1)[0] in allowed, (name, where, value)
        telemetry = config["service"]["telemetry"]["metrics"]["readers"][0]["pull"]["exporter"]
        assert telemetry["prometheus"]["host"] == "127.0.0.1"


@pytest.mark.parametrize("vm", [False, True])
def test_collector_pipelines_use_defined_components(vm: bool) -> None:
    config = rendered("otel/gateway.yaml", vm=vm)
    receivers = set(config["receivers"]) - {"otlp/agent"}
    assert receivers == ({"otlp", "otlp/vm"} if vm else {"otlp"})
    for name, pipeline in config["service"]["pipelines"].items():
        if name.endswith("/agent"):
            continue
        assert set(pipeline["receivers"]) == receivers, name
        assert pipeline["processors"] == ["memory_limiter", "resource", "batch"], name
        assert set(pipeline["exporters"]) <= set(config["exporters"]), name
    assert config["exporters"]["otlp_http/loki"]["endpoint"] == "http://127.0.0.1:18702/otlp"
    assert config["exporters"]["prometheus"]["resource_to_telemetry_conversion"]["enabled"]
    journald = rendered("otel/journald.yaml")
    # No chroot, and no directory: journalctl reads the persistent and the
    # volatile journal (test_container_mounts.py: what its container mounts).
    receiver = journald["receivers"]["journald"]
    assert "root_path" not in receiver and "directory" not in receiver
    assert receiver["journalctl_path"] == "/usr/bin/journalctl"
    assert journald["exporters"]["otlp_grpc/gateway"]["endpoint"] == "127.0.0.1:4317"
    assert "otlp" not in journald["receivers"]  # accepts nothing from targets


def test_loki_and_tempo_bind_loopback() -> None:
    loki = rendered("loki/loki.yaml")
    assert loki["server"]["http_listen_address"] == "127.0.0.1"
    assert loki["server"]["grpc_listen_address"] == "127.0.0.1"
    assert loki["common"]["ring"]["kvstore"]["store"] == "inmemory"
    assert loki["limits_config"]["allow_structured_metadata"] is True
    assert loki["compactor"]["retention_enabled"] is True
    tempo = rendered("tempo/tempo.yaml")
    assert tempo["server"]["http_listen_address"] == "127.0.0.1"
    assert tempo["server"]["grpc_listen_address"] == "127.0.0.1"
    endpoint = tempo["distributor"]["receivers"]["otlp"]["protocols"]["grpc"]["endpoint"]
    assert endpoint == "127.0.0.1:18727"
    rings = [tempo["distributor"], tempo["compactor"], tempo["metrics_generator"]]
    assert all(r["ring"]["kvstore"]["store"] == "inmemory" for r in rings)
    assert tempo["ingester"]["lifecycler"]["ring"]["kvstore"]["store"] == "inmemory"


@pytest.mark.parametrize(
    ("gpu", "node_role", "jobs"),
    [
        (False, "full", set()),
        (True, "full", {"gpu", "vllm"}),
        (True, "lab", {"gpu"}),
    ],
)
def test_prometheus_targets_are_loopback(gpu: bool, node_role: str, jobs: set[str]) -> None:
    config = rendered("prometheus/prometheus.yml", gpu=gpu, node_role=node_role, training=False)
    names = {job["job_name"] for job in config["scrape_configs"]}
    base = {
        "prometheus", "otlp", "otel-collector", "node", "cadvisor", "postgres",
        "loki", "tempo", "grafana", "incus",
    }  # fmt: skip
    assert names == base | jobs
    for job in config["scrape_configs"]:
        for static in job["static_configs"]:
            for target in static["targets"]:
                assert target.startswith("127.0.0.1:"), (job["job_name"], target)
    incus = next(j for j in config["scrape_configs"] if j["job_name"] == "incus")
    assert incus["scheme"] == "https"
    assert incus["metrics_path"] == "/1.0/metrics"
    assert set(incus["tls_config"]) == {"ca_file", "cert_file", "key_file"}


def test_internal_ports_do_not_collide() -> None:
    variables = ansible_vars(GROUP_VARS)
    ports = list(variables["pinka_default_ports"].values()) + list(
        variables["pinka_internal_ports"].values()
    )
    assert len(ports) == len(set(ports))
    address = ipaddress.ip_address(variables["vm_collector_address"])
    assert not address.is_global
    assert address in ipaddress.ip_network("198.18.0.0/15")  # RFC 2544 benchmarking range


def test_grafana_datasources() -> None:
    config = rendered("grafana/provisioning/datasources/pinka.yaml")
    sources = {d["uid"]: d for d in config["datasources"]}
    assert set(sources) == {"prometheus", "loki", "tempo", "platform-postgres"}
    # Through the query proxy's loopback port, never to the stores directly.
    for uid in ("prometheus", "loki", "tempo"):
        assert sources[uid]["url"] == f"http://127.0.0.1:18733/{uid}", uid
    postgres = sources["platform-postgres"]
    assert postgres["name"] == "demo PostgreSQL"
    assert postgres["url"] == "/run/pinka/postgres-reader"
    assert postgres["user"] == "demo_grafana"
    assert postgres["jsonData"]["database"] == "demo"
    secret = postgres["secureJsonData"]["password"]
    assert secret == "$__file{/run/secrets/platform-grafana}"  # noqa: S105 - a file reference
    # "$$" is Grafana's escape for a literal "$".
    assert sources["loki"]["jsonData"]["derivedFields"][0]["url"] == "$${__value.raw}"


def test_without_a_platform_there_is_no_database_datasource() -> None:
    config = rendered("grafana/provisioning/datasources/pinka.yaml", platform=False)
    assert {d["uid"] for d in config["datasources"]} == {"prometheus", "loki", "tempo"}
    providers = rendered("grafana/provisioning/dashboards/pinka.yaml", platform=False)["providers"]
    assert [p["name"] for p in providers] == ["pinka"]
    assert evaluate("observability_grafana_db_password", obs_vars(platform=False)) == ""


def test_platform_dashboards_get_a_folder_of_the_platform() -> None:
    providers = rendered("grafana/provisioning/dashboards/pinka.yaml")["providers"]
    platform = next(p for p in providers if p["name"] == "platform")
    assert platform["folder"] == "demo"
    assert platform["options"]["path"] == "/etc/grafana/platform-dashboards"
    assert platform["allowUiUpdates"] is False
    compose = load_yaml(INFRA / "compose" / "observability" / "compose.yml")
    volumes = compose["services"]["grafana"]["volumes"]
    assert "./config/grafana/platform-dashboards:/etc/grafana/platform-dashboards:ro" in volumes
    assert (
        "/etc/pinka/secrets/containers/platform-grafana:/run/secrets/platform-grafana:ro" in volumes
    )


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda p: p.name)
def test_dashboards_use_provisioned_datasources(path: Path) -> None:
    dashboard = json.loads(path.read_text(encoding="utf-8"))
    # Infra's own dashboards; a platform's ship with its release.
    assert dashboard["uid"] == f"pinka-{path.stem}"
    assert dashboard["description"].startswith(
        f"Managed by pinka (config/grafana/dashboards/{path.name})."
    )
    assert dashboard["timezone"] == "utc"
    ids = [panel["id"] for panel in dashboard["panels"]]
    assert len(ids) == len(set(ids))
    for panel in dashboard["panels"]:
        for item in [panel, *panel["targets"]]:
            assert item["datasource"]["uid"] in {"prometheus", "loki", "tempo"}


# The DCGM fields the GPU panels read: each among the default counters of the
# pinned exporter (etc/default-counters.csv of dcgm-exporter at tag 4.8.4, commit
# fafd1511480526280; a new pin is checked against its own list).
DCGM_PINNED_TAG = "4.8.4"
DCGM_DEFAULT_FIELDS_READ = {
    "DCGM_FI_DEV_GPU_UTIL",
    "DCGM_FI_DEV_FB_USED",
    "DCGM_FI_DEV_FB_FREE",
    "DCGM_FI_DEV_GPU_TEMP",
    "DCGM_FI_DEV_POWER_USAGE",
}


def test_the_gpu_panels_read_whichever_exporter_runs() -> None:
    dashboard = json.loads((CONFIG / "grafana" / "dashboards" / "gpu-vllm.json").read_text())
    gpu = [p for p in dashboard["panels"] if p["title"].startswith("GPU ")]
    titles = ["GPU utilization", "GPU memory", "GPU temperature", "GPU power"]
    assert [p["title"] for p in gpu] == titles
    read = set()
    for panel in gpu:
        exprs = " ".join(target["expr"] for target in panel["targets"])
        assert "nvidia_smi_" in exprs and "DCGM_FI_DEV_" in exprs, panel["title"]
        for target in panel["targets"]:
            assert "{{uuid}}" in target["legendFormat"], target
            fields = set(re.findall(r"DCGM_FI_[A-Z_]+", target["expr"]))
            read |= fields
            if fields:
                # DCGM names the GPU UUID, nvidia_gpu_exporter uuid: the legends need uuid.
                assert "label_replace(" in target["expr"], target
                assert '"uuid", "$1", "UUID", "(.*)"' in target["expr"], target
    assert read == DCGM_DEFAULT_FIELDS_READ
    # Each DCGM field in the unit the nvidia-smi exporter's metric has.
    exprs = " ".join(t["expr"] for p in gpu for t in p["targets"])
    for scaled in (
        "DCGM_FI_DEV_GPU_UTIL / 100",  # percent to ratio
        "DCGM_FI_DEV_FB_USED * 1048576",  # MiB to bytes
        "DCGM_FI_DEV_FB_FREE * 1048576",
        "label_replace(DCGM_FI_DEV_GPU_TEMP, ",  # degrees C both
        "label_replace(DCGM_FI_DEV_POWER_USAGE, ",  # watts both
    ):
        assert scaled in exprs, scaled
    lock = load_yaml(INFRA / "versions.lock.yml")
    assert lock["containers"]["images"]["dcgm_exporter"]["tag"] == DCGM_PINNED_TAG


def observability_task(name: str) -> dict[str, Any]:
    tasks = load_yaml(ROLES / "observability" / "tasks" / "main.yml")
    return next(task for task in tasks if task.get("name") == name)


@pytest.mark.parametrize(
    ("exporter", "gpu", "dcgm_metrics", "allowed"),
    [
        ("nvidia_smi", True, False, True),
        ("nvidia_smi", True, True, True),
        ("dcgm", True, True, True),
        # WSL2, or no NVIDIA driver loaded: refused, never replaced by nvidia_smi.
        ("dcgm", True, False, False),
        # No GPU in use: no exporter runs, so nothing to refuse.
        ("dcgm", False, False, True),
        # Training alone uses the GPU too.
        ("dcgm", "training", False, False),
        # The GPU flags absent read as off.
        ("dcgm", "absent", False, True),
        # The setting left out is the role's default, nvidia_smi.
        (None, True, False, True),
    ],
)
def test_dcgm_is_refused_where_dcgm_metrics_is_off(
    exporter: str | None, gpu: bool | str, dcgm_metrics: bool, allowed: bool
) -> None:
    variables = obs_vars(gpu=gpu is True, training=gpu == "training" or None)
    features = {**variables["pinka_features"], "dcgm_metrics": dcgm_metrics}
    if gpu == "absent":
        features = {k: v for k, v in features.items() if k not in ("gpu_inference", "gpu_training")}
    variables["pinka_features"] = features
    if exporter is None:
        del variables["observability_gpu_exporter"]
    else:
        variables["observability_gpu_exporter"] = exporter
    # In the preflight gate: before anything on the host changes.
    tasks = load_yaml(ROLES / "preflight_gate" / "tasks" / "main.yml")
    (check,) = [
        t
        for t in tasks
        if t.get("name") == "Check that the chosen GPU exporter can run on this host"
    ]
    that = check["ansible.builtin.assert"]["that"]
    assert all(evaluate(condition, variables) for condition in that) is allowed


def test_the_gpu_exporter_refusal_comes_before_any_change() -> None:
    play = load_yaml(INFRA / "ansible" / "site.yml")[0]
    roles = [
        (t.get("ansible.builtin.import_role") or t.get("ansible.builtin.include_role") or {}).get(
            "name"
        )
        for t in play["tasks"]
    ]
    assert roles[:3] == ["platform_facts", "preflight_gate", "install_record"]
    # With any --tags, too.
    assert "always" in play["tasks"][1]["tags"]


@pytest.mark.parametrize(
    ("exporter", "method", "gpu", "service"),
    [
        ("nvidia_smi", "cdi", True, "gpu_exporter"),
        ("nvidia_smi", "runtime", True, "gpu_exporter_runtime"),
        ("dcgm", "cdi", True, "dcgm_exporter"),
        ("dcgm", "runtime", True, "dcgm_exporter_runtime"),
        ("dcgm", "cdi", False, ""),
    ],
)
def test_a_container_of_another_exporter_is_removed_before_compose_starts(
    exporter: str, method: str, gpu: bool, service: str
) -> None:
    variables = {
        **obs_vars(gpu=gpu),
        "observability_gpu_exporter": exporter,
        "pinka_docker_gpu_method": method,
        "ansible_check_mode": False,
    }
    assert evaluate("observability_gpu_service", variables) == service
    read = observability_task("Read which GPU exporter service the exporter's container runs")
    argv = read["ansible.builtin.command"]["argv"]
    assert argv[:6] == ["docker", "inspect", "--type", "container", "--format", argv[5]]
    from ansible.template import trust_as_template  # noqa: PLC0415 - heavy import

    assert _templar(variables).template(trust_as_template(argv[5])) == (
        '{{index .Config.Labels "com.docker.compose.project"}} '
        '{{index .Config.Labels "com.docker.compose.service"}}'
    )
    assert argv[6:] == ["pinka-gpu-exporter"]
    remove = observability_task("Remove the container of another GPU exporter or GPU method")
    assert remove["ansible.builtin.command"]["argv"] == [
        "docker",
        "rm",
        "--force",
        "pinka-gpu-exporter",
    ]

    def removes(rc: int, labels: str, check_mode: bool = False) -> bool:
        scope = {
            **variables,
            "ansible_check_mode": check_mode,
            "observability_gpu_container": {"rc": rc, "stdout": labels + "\n"},
        }
        return all(evaluate(condition, scope) for condition in remove["when"])

    others = {"gpu_exporter", "gpu_exporter_runtime", "dcgm_exporter", "dcgm_exporter_runtime"}
    for other in sorted(others - {service}):
        assert removes(0, f"pinka-observability {other}"), other
        assert not removes(0, f"pinka-observability {other}", check_mode=True), other
        # Only the observability project's own container.
        assert not removes(0, f"another-project {other}"), other
    if service:
        assert not removes(0, f"pinka-observability {service}")
    assert not removes(0, "")  # a container of that name without Compose's labels
    assert not removes(1, "")  # no such container
    # Read first, then removed, then Compose starts the chosen one, in this role.
    names = [t.get("name") for t in load_yaml(ROLES / "observability" / "tasks" / "main.yml")]
    assert names.index(read["name"]) + 1 == names.index(remove["name"])
    assert names.index(remove["name"]) + 1 == names.index("Start the observability services")


def test_the_compose_project_gets_the_chosen_exporters_profile() -> None:
    include = observability_task("Start the observability services")["vars"]
    expression = include["compose_gpu_profile"].strip("{} ")
    for exporter, profile in (("nvidia_smi", "gpu"), ("dcgm", "dcgm")):
        variables = {**obs_vars(gpu=True), "observability_gpu_exporter": exporter}
        assert evaluate(expression, variables) == profile


def test_expected_dashboards() -> None:
    assert [p.stem for p in DASHBOARDS] == [
        "gpu-vllm",
        "host-overview",
        "incus-targets",
        "lab-services",
    ]


def test_vm_listener_unit() -> None:
    text = render_template("observability", "pinka-vm-otlp-address.service.j2", obs_vars(vm=True))
    unit = configparser.ConfigParser(interpolation=None, strict=False)
    unit.optionxform = str  # type: ignore[assignment,method-assign]
    unit.read_string(text)
    assert unit["Unit"]["Before"] == "docker.service"
    assert "ip address replace 198.18.0.1/32 dev pinka-otlp0" in text
    assert unit["Service"]["ExecStop"] == "ip link delete pinka-otlp0"


def test_compose_services_bind_loopback() -> None:
    compose = load_yaml(INFRA / "compose/observability/compose.yml")
    for name, service in compose["services"].items():
        assert service["network_mode"] == "host", name
        assert "ports" not in service, name
        assert service["read_only"] is True, name
        assert service["cap_drop"] == ["ALL"], name
        assert service["security_opt"] == ["no-new-privileges:true"], name
    grafana = compose["services"]["grafana"]["environment"]
    assert grafana["GF_SERVER_HTTP_ADDR"] == "127.0.0.1"
    assert grafana["GF_AUTH_ANONYMOUS_ENABLED"] == "false"
    # No observability container adds a capability.
    assert [name for name, service in compose["services"].items() if "cap_add" in service] == []
    gateway = compose["services"]["otel_gateway"]
    # No host files besides the gateway's own read-only copy of the pairing material.
    assert gateway["volumes"] == [
        "./config/otel:/etc/otelcol:ro",
        "/etc/pinka/secrets/containers/otel-pairing:/etc/pinka-pairing:ro",
    ]
    assert gateway["user"] == "${OTELCOL_UID:?}:${OTELCOL_GID:?}"
    stores = {
        name
        for name, service in compose["services"].items()
        if "stores" in service.get("profiles", [])
    }
    assert stores == {"prometheus", "loki", "tempo", "grafana", "query_proxy"}


def test_derived_flags() -> None:
    assert evaluate("observability_otlp_receivers", obs_vars(vm=True)) == ["otlp", "otlp/vm"]
    assert evaluate("observability_vllm", obs_vars(gpu=True, node_role="lab")) is False
    assert evaluate("observability_vllm", obs_vars(gpu=True, node_role="inference")) is True


def test_grafana_accounts_follow_the_researchers() -> None:
    variables = obs_vars()
    variables.update(
        researchers=[
            {"name": "researcher1", "admin": True},
            {"name": "researcher2", "admin": False, "grafana": False},
            {"name": "researcher3", "admin": False, "grafana": True, "display_name": "R Three"},
        ],
        researchers_removed=["researcher4"],
    )
    assert evaluate("observability_grafana_researchers", variables) == [
        "researcher1",
        "researcher3",
    ]
    assert evaluate("observability_grafana_disabled", variables) == ["researcher2", "researcher4"]
    name = (
        "(researchers | selectattr('name', 'equalto', item.item) | first).display_name"
        " | default(item.item, true)"
    )
    assert evaluate(name, {**variables, "item": {"item": "researcher3"}}) == "R Three"
    assert evaluate(name, {**variables, "item": {"item": "researcher1"}}) == "researcher1"
    tasks = (ROLES / "observability" / "tasks" / "grafana_users.yml").read_text(encoding="utf-8")
    assert name in tasks  # the expression the task uses


def split_vars(node_role: str, peer: str = "") -> dict[str, Any]:
    """Variables of a split-inference node, paired with ``peer`` if given."""
    variables = obs_vars(gpu=node_role == "inference", node_role=node_role, vm=True)
    if node_role == "inference":
        variables.update(inference_lab_node=peer, observability_forward_address="100.64.0.1")
    else:
        variables.update(inference_remote_node=peer, observability_tailnet_address="100.64.0.1")
    return variables


def gateway(variables: dict[str, Any]) -> Any:
    return yaml.safe_load(render_file(CONFIG / "otel/gateway.yaml.j2", variables))


PAIRING_TLS = {
    "cert_file": "/etc/pinka-pairing/self.crt",
    "key_file": "/etc/pinka-pairing/self.key",
    "min_version": "1.3",
}


def test_inference_node_forwards_only_once_paired() -> None:
    unpaired = gateway(split_vars("inference"))
    assert set(unpaired["exporters"]) == {"nop"}  # nothing leaves an unpaired node
    for pipeline in unpaired["service"]["pipelines"].values():
        assert pipeline["exporters"] == ["nop"]
    paired = gateway(split_vars("inference", "pinka-lab"))
    assert set(paired["exporters"]) == {"otlp_grpc/lab"}
    lab = paired["exporters"]["otlp_grpc/lab"]
    assert lab["endpoint"] == "100.64.0.1:4317"
    assert lab["tls"] == {
        **PAIRING_TLS,
        "ca_file": "/etc/pinka-pairing/peer.crt",
        "server_name_override": "pinka-lab",
    }
    assert set(paired["service"]["pipelines"]) == {"logs", "metrics", "traces"}
    for name, pipeline in paired["service"]["pipelines"].items():
        assert pipeline["exporters"] == ["otlp_grpc/lab"], name
        assert pipeline["processors"] == ["memory_limiter", "resource", "batch"], name
    # No VM listener (no Incus on an inference node); the exporters are scraped locally.
    assert set(paired["receivers"]) == {"otlp", "prometheus"}
    assert paired["service"]["pipelines"]["metrics"]["receivers"] == ["otlp", "prometheus"]
    jobs = paired["receivers"]["prometheus"]["config"]["scrape_configs"]
    assert {job["job_name"] for job in jobs} == {
        "otel-collector",
        "node",
        "cadvisor",
        "gpu",
        "vllm",
    }
    for job in jobs:
        for group in job["static_configs"]:
            assert all(t.startswith("127.0.0.1:") for t in group["targets"]), job


def test_lab_node_receives_the_paired_node_over_mutual_tls() -> None:
    assert "otlp/inference" not in gateway(split_vars("lab"))["receivers"]
    paired = gateway(split_vars("lab", "pinka-gpu"))
    receiver = paired["receivers"]["otlp/inference"]["protocols"]
    assert set(receiver) == {"grpc"}
    assert receiver["grpc"]["endpoint"] == "100.64.0.1:4317"
    assert receiver["grpc"]["tls"] == {
        **PAIRING_TLS,
        "client_ca_file": "/etc/pinka-pairing/peer.crt",
    }
    attributes = {a["key"]: a for a in paired["processors"]["resource/inference"]["attributes"]}
    assert attributes["pinka.machine"] == {
        "key": "pinka.machine",
        "value": "pinka-gpu",
        "action": "upsert",
    }
    pipelines = paired["service"]["pipelines"]
    expected = {"logs": "otlp_http/loki", "metrics": "prometheus", "traces": "otlp_grpc/tempo"}
    for signal, exporter in expected.items():
        local, remote = pipelines[signal], pipelines[f"{signal}/inference"]
        assert "otlp/inference" not in local["receivers"]
        assert remote["receivers"] == ["otlp/inference"]
        assert remote["processors"] == ["memory_limiter", "resource/inference", "batch"]
        assert local["exporters"] == remote["exporters"] == [exporter]


def test_stores_by_node_role() -> None:
    for role, stores in (("full", True), ("lab", True), ("inference", False)):
        assert evaluate("observability_stores", obs_vars(node_role=role)) is stores
    assert evaluate("observability_vm_listener", obs_vars(vm=True, node_role="inference")) is False
    assert evaluate("observability_vm_listener", obs_vars(vm=True, node_role="lab")) is True
    compose = load_yaml(INFRA / "compose/observability/compose.yml")
    assert evaluate("observability_gateway_account", obs_vars()) == "pinka-otelcol"
    assert evaluate("observability_pairing_dir", obs_vars()).endswith(
        compose["services"]["otel_gateway"]["volumes"][1].split(":")[0].rsplit("/", 1)[1]
    )


def test_the_stores_run_as_infra_accounts() -> None:
    # ADR-0016: the telemetry
    # guard names exactly infra's accounts, so no container that reaches the
    # stores or the query port runs as its image's default user (nobody,
    # 10001, 472); Grafana is a client of the query port only.
    compose = load_yaml(INFRA / "compose/observability/compose.yml")["services"]
    variables = obs_vars()
    accounts = evaluate("observability_container_accounts", variables)
    infra = {a["name"] for a in evaluate("infra_accounts", variables)}
    clients = {c["account"] for c in evaluate("pinka_telemetry_clients", variables)}
    query = {c["account"] for c in evaluate("pinka_query_port_clients", variables)}
    assert set(accounts.values()) <= infra
    # One account per container: none shares a UID with another.
    assert len(set(accounts.values())) == len(accounts)
    stores = ("otel_gateway", "prometheus", "loki", "tempo", "query_proxy", "grafana")
    assert {accounts[s] for s in stores} == (clients | query) - {"root"}
    # The journal collector and the exporters reach no store directly.
    assert not {accounts[s] for s in set(accounts) - set(stores)} & (clients | query)
    assert accounts["grafana"] == "pinka-grafana"
    assert "pinka-grafana" not in clients
    for service, account in accounts.items():
        user = compose[service]["user"]
        assert re.match(r"^\$\{[A-Z_]+_UID:\?\}:", user), service
        assert account in infra, service
    assert compose["grafana"]["user"] == "${GRAFANA_UID:?}:0"
    dirs = {d["name"]: d for d in evaluate("observability_state_dirs", variables)}
    assert {dirs[n]["container"] for n in ("prometheus", "loki", "tempo", "grafana")} == {
        "prometheus",
        "loki",
        "tempo",
        "grafana",
    }
    secrets = (ROLES / "observability" / "tasks" / "secrets.yml").read_text(encoding="utf-8")
    assert '"472"' not in secrets and '"65534"' not in secrets


# --- the agent OTLP socket and the query proxy ------------------------------------


def test_the_agent_socket_telemetry_is_stamped_untrusted() -> None:
    config = rendered("otel/gateway.yaml")
    agent = config["receivers"]["otlp/agent"]["protocols"]
    assert agent == {"http": {"endpoint": "127.0.0.1:18732"}}
    stamp = config["processors"]["resource/untrusted"]["attributes"]
    assert stamp == [{"key": "pinka.trust", "value": "untrusted", "action": "upsert"}]
    pipelines = config["service"]["pipelines"]
    for signal in ("logs", "metrics", "traces"):
        pipeline = pipelines[f"{signal}/agent"]
        assert pipeline["receivers"] == ["otlp/agent"]
        # After the lab's own resource attributes, so the stamp always wins.
        assert pipeline["processors"] == [
            "memory_limiter",
            "resource",
            "resource/untrusted",
            "batch",
        ]
        assert pipeline["exporters"] == pipelines[signal]["exporters"]
        assert "otlp/agent" not in pipelines[signal]["receivers"]
    inference = rendered("otel/gateway.yaml", node_role="inference")
    assert "otlp/agent" not in inference["receivers"]


def test_loki_indexes_the_trust_and_the_platform_labels() -> None:
    def labels(platform: dict[str, Any]) -> Any:
        variables = obs_vars()
        variables["active_platform"] = platform
        config = yaml.safe_load(render_file(CONFIG / "loki/loki.yaml.j2", variables))
        return config["limits_config"]["otlp_config"]["resource_attributes"]["attributes_config"]

    assert labels({**PLATFORM, "telemetry_labels": ["run.id", "task.id"]}) == [
        {"action": "index_label", "attributes": ["pinka.trust", "run.id", "task.id"]}
    ]
    assert labels({}) == [{"action": "index_label", "attributes": ["pinka.trust"]}]


def test_agent_socket_units() -> None:
    variables = obs_vars()
    socket = configparser.ConfigParser(interpolation=None, strict=True)
    socket.optionxform = str  # type: ignore[assignment,method-assign]
    socket.read_string(
        render_file(ROLES / "observability/templates/pinka-otlp-agent.socket.j2", variables)
    )
    assert socket["Socket"]["ListenStream"] == "/run/pinka/otlp/agent.sock"
    assert socket["Socket"]["SocketMode"] == "0666"  # sending is all it allows
    service = configparser.ConfigParser(interpolation=None, strict=True)
    service.optionxform = str  # type: ignore[assignment,method-assign]
    service.read_string(
        render_file(ROLES / "observability/templates/pinka-otlp-agent.service.j2", variables)
    )
    assert service["Service"]["ExecStart"] == (
        "/usr/lib/systemd/systemd-socket-proxyd --exit-idle-time=300 127.0.0.1:18732"
    )
    assert service["Service"]["DynamicUser"] == "yes"  # outside the platform's UID range
    assert service["Service"]["IPAddressAllow"] == "localhost"
    assert service["Service"]["IPAddressDeny"] == "any"


def test_query_socket_directory_and_link() -> None:
    text = render_file(ROLES / "observability/templates/pinka-query.tmpfiles.conf.j2", obs_vars())
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert "d /run/pinka/query 0750 pinka-query-proxy pinka-query -" in lines
    assert "L+ /run/pinka/query.sock - - - - query/query.sock" in lines


def test_the_query_proxy_container() -> None:
    proxy = load_yaml(INFRA / "compose/observability/compose.yml")["services"]["query_proxy"]
    assert proxy["user"] == "${QUERY_PROXY_UID:?}:${PINKA_QUERY_GID:?}"
    assert proxy["volumes"] == [
        "./config/query-proxy:/etc/query-proxy:ro",
        "/run/pinka/query:/run/query",
    ]


# What nginx does at its start, in its order: it makes the socket, gives it mode
# 0666 whatever the umask, and only then writes its PID.
FAKE_NGINX = """#!{python}
import os, pathlib, socket, sys, time
assert sys.argv[1:] == ["-c", "/etc/query-proxy/nginx.conf", "-g", "daemon off;"]
run, tmp = pathlib.Path(os.environ["RUN"]), pathlib.Path(os.environ["TMP"])
assert not (tmp / "nginx.pid").exists()
s = socket.socket(socket.AF_UNIX)
s.bind(str(run / "query.sock"))
time.sleep(0.3)  # longer than the shell waits between two looks
os.chmod(run / "query.sock", 0o666)
(tmp / "nginx.pid").write_text(f"{{os.getpid()}}\\n")
time.sleep(60)
"""


def test_the_query_socket_is_for_its_group_only(tmp_path: Path) -> None:
    """The container's own start command, run on the host with a stand-in for nginx."""
    proxy = load_yaml(INFRA / "compose/observability/compose.yml")["services"]["query_proxy"]
    shell, flag, command = proxy["entrypoint"]
    assert (shell, flag) == ("/bin/sh", "-c")
    conf = render_file(CONFIG / "query-proxy/nginx.conf.j2", obs_vars())
    assert "pid /tmp/nginx.pid;" in conf
    run, tmp, bin_dir = (tmp_path / name for name in ("run", "tmp", "bin"))
    for directory in (run, tmp, bin_dir):
        directory.mkdir()
    # Left over from a crash.
    (run / "query.sock").write_text("")
    (tmp / "nginx.pid").write_text("1\n")
    (bin_dir / "nginx").write_text(FAKE_NGINX.format(python=sys.executable))
    (bin_dir / "nginx").chmod(0o755)
    command = command.replace("/run/query/", f"{run}/").replace(
        "/tmp/nginx.pid",  # noqa: S108 - the container's own tmpfs
        f"{tmp}/nginx.pid",
    )
    # nginx makes its temporary directories 0700; a umask would take the search
    # permission, and a request body that goes to a file would fail.
    assert "umask" not in command
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUN": str(run),
        "TMP": str(tmp),
    }
    with subprocess.Popen([shell, flag, command], env=env) as process:
        try:
            deadline = time.monotonic() + 20
            mode, pid_file = None, tmp / "nginx.pid"
            while mode != 0o660 and time.monotonic() < deadline:
                time.sleep(0.05)
                with contextlib.suppress(FileNotFoundError):  # removed at the start
                    if pid_file.read_text() in ("1\n", ""):
                        continue
                    # The stand-in's own PID: it is done with the socket.
                    mode = stat.S_IMODE((run / "query.sock").stat().st_mode)
            assert mode == 0o660
            assert stat.S_ISSOCK((run / "query.sock").stat().st_mode)
            assert process.poll() is None
        finally:
            process.kill()


def proxy_locations() -> list[tuple[re.Pattern[str], set[str], str]]:
    text = render_file(CONFIG / "query-proxy/nginx.conf.j2", obs_vars())
    found = []
    for match in re.finditer(
        r"location ~ (\S+) \{\s*limit_except ([A-Z ]+) \{ deny all; \}\s*"
        r"rewrite \S+ \$1 break;\s*proxy_pass (\S+);",
        text,
    ):
        found.append((re.compile(match.group(1)), set(match.group(2).split()), match.group(3)))
    return found


def proxied(method: str, path: str) -> str | None:
    for pattern, methods, upstream in proxy_locations():
        if pattern.match(path):
            return (
                upstream if method in methods or (method == "HEAD" and "GET" in methods) else None
            )
    return None


ALLOWED = [
    ("GET", "/prometheus/api/v1/query", "http://127.0.0.1:18701"),
    ("POST", "/prometheus/api/v1/query_range", "http://127.0.0.1:18701"),
    ("GET", "/prometheus/api/v1/series", "http://127.0.0.1:18701"),
    ("GET", "/prometheus/api/v1/labels", "http://127.0.0.1:18701"),
    ("GET", "/prometheus/api/v1/label/job/values", "http://127.0.0.1:18701"),
    ("GET", "/loki/loki/api/v1/query", "http://127.0.0.1:18702"),
    ("POST", "/loki/loki/api/v1/query_range", "http://127.0.0.1:18702"),
    ("GET", "/loki/loki/api/v1/series", "http://127.0.0.1:18702"),
    ("GET", "/loki/loki/api/v1/labels", "http://127.0.0.1:18702"),
    ("GET", "/loki/loki/api/v1/label/job/values", "http://127.0.0.1:18702"),
    ("GET", "/tempo/api/traces/0123456789abcdef", "http://127.0.0.1:18703"),
    ("GET", "/tempo/api/v2/traces/0123456789abcdef", "http://127.0.0.1:18703"),
    ("GET", "/tempo/api/search", "http://127.0.0.1:18703"),
    ("GET", "/tempo/api/search/tags", "http://127.0.0.1:18703"),
    ("GET", "/tempo/api/search/tag/service.name/values", "http://127.0.0.1:18703"),
    ("GET", "/tempo/api/v2/search/tags", "http://127.0.0.1:18703"),
    ("GET", "/tempo/api/v2/search/tag/service.name/values", "http://127.0.0.1:18703"),
]
# Push and remote write, deletion, admin, configuration, flush, rules and
# alerting, and the query paths with another method (the pinned releases'
# routes, see the proxy's configuration).
REFUSED = [
    ("POST", "/prometheus/api/v1/write"),
    ("POST", "/prometheus/api/v1/otlp/v1/metrics"),
    ("POST", "/prometheus/api/v1/read"),
    ("POST", "/prometheus/api/v1/admin/tsdb/delete_series"),
    ("PUT", "/prometheus/api/v1/admin/tsdb/snapshot"),
    ("GET", "/prometheus/api/v1/status/config"),
    ("GET", "/prometheus/api/v1/targets"),
    ("GET", "/prometheus/api/v1/rules"),
    ("GET", "/prometheus/api/v1/alerts"),
    ("DELETE", "/prometheus/api/v1/series"),
    ("POST", "/prometheus/-/quit"),
    ("POST", "/loki/loki/api/v1/push"),
    ("POST", "/loki/otlp/v1/logs"),
    ("POST", "/loki/loki/api/v1/delete"),
    ("GET", "/loki/loki/api/v1/tail"),
    ("GET", "/loki/loki/api/v1/rules"),
    ("POST", "/loki/flush"),
    ("GET", "/loki/config"),
    ("PUT", "/loki/loki/api/v1/query"),
    ("POST", "/tempo/api/search"),
    ("POST", "/tempo/v1/traces"),
    ("GET", "/tempo/api/overrides"),
    ("POST", "/tempo/flush"),
    ("GET", "/tempo/status/config"),
    ("GET", "/prometheus/api/v1/label/a/b/values"),
    ("GET", "/prometheus/api/v1/query/../admin"),
    ("GET", "/api/v1/query"),
]


@pytest.mark.parametrize(("method", "path", "upstream"), ALLOWED)
def test_the_query_proxy_forwards_the_query_endpoints(
    method: str, path: str, upstream: str
) -> None:
    assert proxied(method, path) == upstream


@pytest.mark.parametrize(("method", "path"), REFUSED)
def test_the_query_proxy_refuses_everything_else(method: str, path: str) -> None:
    assert proxied(method, path) is None


def test_the_query_proxy_listens_on_its_socket_and_loopback_only() -> None:
    text = render_file(CONFIG / "query-proxy/nginx.conf.j2", obs_vars())
    listens = re.findall(r"^\s*listen (\S+);", text, re.MULTILINE)
    assert listens == ["unix:/run/query/query.sock", "127.0.0.1:18733"]
    assert "location / {\n            return 403;" in text
    assert len(proxy_locations()) == 3  # every location is parsed by the tests above
    assert "proxy_set_header Authorization" not in text  # no credentials added
