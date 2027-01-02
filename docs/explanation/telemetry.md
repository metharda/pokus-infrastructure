---
title: How telemetry, metrics and logs flow through the lab
type: explanation
audience: [operator, developer, researcher]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: The OpenTelemetry Collector gateway, the journald collector, Prometheus, Loki, Tempo and Grafana, how data is tagged with the run ID, and why every service binds 127.0.0.1.
---

# How telemetry, metrics and logs flow through the lab

Everything the lab observes ends up in three stores: Prometheus for metrics,
Loki for logs and Tempo for traces. Grafana shows all three next to the
platform's database. This page explains the path each kind of data takes, how
a run's data stays findable, and the decisions behind the layout. The
`observability` role builds it; [ADR-0011](../adr/0011-otel-telemetry.md)
records why OpenTelemetry is the single entry point.

## One entry point: the collector gateway

```mermaid
flowchart LR
    subgraph sources["Sources"]
        svc["Platform services"]
        ct["Target containers<br/>(proxy device)"]
        vm["Target VMs<br/>(VM listener)"]
        jd["Journald collector<br/>(host journal)"]
    end
    gw["Collector gateway<br/>127.0.0.1:4317/4318"]
    loki["Loki<br/>127.0.0.1:18702"]
    tempo["Tempo<br/>127.0.0.1:18703"]
    prom["Prometheus<br/>127.0.0.1:18701"]
    graf["Grafana<br/>127.0.0.1:18700"]
    pg["PostgreSQL<br/>(reader socket)"]
    svc --> gw
    ct --> gw
    vm --> gw
    jd --> gw
    agent["Agent OTLP socket<br/>(pinka.trust=untrusted)"]
    qp["Query proxy<br/>query.sock, 127.0.0.1:18733"]
    agent --> gw
    gw -- "logs (OTLP)" --> loki
    gw -- "traces (OTLP)" --> tempo
    gw -- "metrics exporter, scraped" --> prom
    prom --> qp
    loki --> qp
    tempo --> qp
    qp --> graf
    pg --> graf
```

The OpenTelemetry Collector gateway accepts OTLP over gRPC (`4317`) and HTTP
(`4318`) on `127.0.0.1`. Every pipeline runs `memory_limiter`, then
`resource` (which adds `pinka.machine` and `pinka.lab_mode` to every record),
then `batch`:

- **Logs** go to Loki's native OTLP endpoint (`/otlp`). The attributes that
  the platform's manifest names in `telemetry.labels` become index labels: a
  query selects them in the braces, `{stack_id="<run_id>"}`. So do
  `pinka.trust` and the few that Loki indexes by itself, such as
  `service.name`. Every other resource attribute becomes structured metadata,
  which a query filters after the braces:
  `{service_name=~".+"} | pinka_machine="<machine>"`.
- **Traces** go to Tempo over OTLP gRPC.
- **Metrics** go to a Prometheus exporter on the gateway, which Prometheus
  scrapes. Resource attributes become labels, so target
  metrics carry `stack_id` and `stack_node`.

## Who may send and who may query

Sending and querying are separate ways in
([ADR-0016](../adr/0016-telemetry-query-isolation.md)):

- Platform services send OTLP to the collector. The `untrusted-agent`, which
  has no network, sends OTLP/HTTP to `/run/pinka/otlp/agent.sock`; systemd's
  socket proxy forwards it to the collector's receiver `otlp/agent`, whose
  pipelines set `pinka.trust=untrusted` on everything, whatever the agent
  claimed. Loki indexes `pinka.trust` and the platform's `telemetry.labels`
  as labels.
- Telemetry is queried only through the query proxy, an nginx container. It
  forwards only the query endpoints of Prometheus, Loki and Tempo (instant
  and range queries, series, labels and label values, trace lookup and
  search) and answers 403 to everything else: push and remote write,
  deletion, admin, configuration, flush, rules and alerting. Platform
  services that query (their profiles put them in `pinka-query`) use
  `/run/pinka/query.sock`; Grafana's data sources use its loopback port.
- Only infra's own clients reach the stores directly: root (doctor, the
  health gate), the collector, Prometheus, Loki and Tempo where they talk to
  each other, and the query proxy, each running as an infra account of its
  own (`pinka_telemetry_clients`). Grafana is not among them: only root and
  Grafana reach the proxy's loopback port (`pinka_query_port_clients`), so
  no Grafana user, admin included, reaches a write, admin or delete
  endpoint through a data source. The telemetry guard, an nftables table of
  its own on every firewall backend, resets every other account's
  connection to the stores' ports and the collector's metrics exporter, and
  every connection to the proxy's loopback port from outside its own list,
  on the host loopback. It matches UIDs only, never groups (Grafana's
  container runs with group 0). Researchers query through Grafana, the
  platform's services through the socket and its group. Doctor checks that
  the guard admits exactly these accounts, the query socket's link and
  directory, and both sockets (`telemetry.isolation`).

## Where the data comes from

- **Platform services** send OTLP to `127.0.0.1:4317`.
- **Target containers** send OTLP to `127.0.0.1:4317` inside the container. An
  Incus proxy device the platform adds listens there and connects to the
  gateway on the host's loopback address; the container has no route to the
  host.
- **Target VMs** cannot use a proxy device (Incus supports them on VMs only in
  NAT mode). With the `vm_targets` feature, `pinka-vm-otlp-address.service`
  puts `198.18.0.1/32` (a benchmarking-range address, `pinka_vm_otlp`) on the
  dummy interface `pinka-otlp0` before Docker starts, and the gateway listens
  there too. The run ACL `pinka-run-default` lets run networks reach exactly
  that address on TCP `4317` and `4318`, and the firewall accepts nothing else
  from run networks (resolution C4).
- **The host journal** is read by a second collector instance, the journald
  collector. It runs the host's own `journalctl` on the persistent and the
  volatile journal and forwards to the gateway. It runs without root and
  without capabilities, as an account of its own (`pinka-otel-journald`) with
  the host's `systemd-journal` group. Besides its configuration and its state
  directory, it sees of the host only the journal, the machine ID, the host's
  program and library directories, which hold `journalctl` and what it loads,
  and the loader's cache, read-only: no socket file and none of pinka's other
  paths. It is a separate instance on purpose: the gateway, which accepts data
  from targets an agent may have compromised, has no access to the host's
  journal. The journal carries the Incus lifecycle events
  (`pinka-incus-events`), OPA's decision logs (container tag `pinka-opa`) and
  every unit's output; with semantic conventions on, `SYSLOG_IDENTIFIER`
  becomes `syslog_identifier`.
- **Prometheus** also scrapes node_exporter, cAdvisor, the PostgreSQL
  exporter, both collectors, Loki, Tempo, Grafana, Incus (with the
  metrics-only client certificate), where the lab uses the GPU the GPU
  exporter, and with `gpu_inference` vLLM. Retention is `observability_prometheus_retention`
  (90 days by default).
- **The GPU exporter** is the one `observability_gpu_exporter` names, and
  only that one runs: the nvidia-smi based exporter (`nvidia_smi`, the
  default, which also works on WSL2) or NVIDIA's DCGM exporter (`dcgm`, on
  bare metal or a VM where preflight finds the NVIDIA driver loaded, the
  `dcgm_metrics` feature). Both run in the container `pinka-gpu-exporter` as
  the account `pinka-gpu-exporter`, without capabilities, on `127.0.0.1` at
  the same port, so Prometheus scrapes whichever runs. The DCGM exporter
  takes its default counters; without capabilities it collects no profiling
  metrics (`DCGM_FI_PROF_*`). Where the lab uses the GPU, bootstrap refuses
  `dcgm` on a host without `dcgm_metrics` before it changes anything, rather
  than running the other exporter, and doctor's `gpu.exporter` check fails when the endpoint serves
  another exporter's metrics or no GPU's. The **pinka: GPU and vLLM**
  dashboard reads either exporter's metrics, and the environment
  fingerprint records which one runs (`gpu_exporter`). The DCGM exporter has
  not yet been run on a GPU host, with the pinned driver or a host's own.

## Finding a run's data

The platform starts every target with
`OTEL_RESOURCE_ATTRIBUTES=stack.id=<run_id>,stack.node=<node_alias>`
([integration contract](../contracts.md#telemetry)). The run ID is an opaque
ULID: it identifies the run, never the scenario. The dashboard
**potka: run explorer** takes a `run_id` and shows the run's database row,
its logs (Loki), its targets' CPU and memory (Prometheus) and its traces
(Tempo, TraceQL `{ resource.stack.id = "<run_id>" }`); a `trace_id`
variable opens one trace.

| Attribute | Set by | Where it shows up |
| --- | --- | --- |
| `stack.id` | platform, per target | Loki index label and Prometheus label `stack_id`; Tempo resource attribute `stack.id` |
| `stack.node` | platform, per target | the same, `stack_node` and `stack.node` |
| `pinka.machine` | collector gateway | `pinka_machine` |
| `pinka.lab_mode` | collector gateway | `pinka_lab_mode` |
| `pinka.deployment`, `pinka.model_id` | vLLM's environment | traces of vLLM |

A label with one value per run gives Loki one or two streams per target, and a
query for a run opens only those. By default, which the lab does not change,
Loki limits the streams that are active at the same time to 5,000
(`max_global_streams_per_user`), and a stream counts for about half an hour
after its last line (`chunk_idle_period`): a lab that starts fewer than some thousand targets in half an hour
stays below it. Beyond it Loki refuses new streams, and the logs of those
targets are lost. So a label of `telemetry.labels` may have one value per run or
per target, but never one that changes within a target, such as the identifier of a
request.

## Split inference: an inference node forwards everything

An inference node (`node_role: inference`, see [node roles](../node-roles.md))
runs the collectors, node_exporter, cAdvisor and the GPU exporter, but no
Prometheus, Loki, Tempo or Grafana (their Compose profile `stores` is off).
Its collector gateway scrapes the local exporters and vLLM itself and sends
every log record, metric and span to the paired lab node with OTLP over gRPC
and mutual TLS (port 4317 of the lab node's tailnet address). Until the node
is paired, nothing leaves it. On the lab node a separate receiver accepts
only the paired node's certificate and sets `pinka.machine` to that node's
name, so its data shows up with `pinka_machine="<inference-node>"` next to
the lab node's own. The gateway's container user (`pinka-otelcol`) reads a
private copy of the pairing material in
`/etc/pinka/secrets/containers/otel-pairing`; the journald collector runs as
an account of its own (`pinka-otel-journald`) and does not mount it.

## Why every service uses the host network on 127.0.0.1

The observability containers use the host network and bind `127.0.0.1` only;
none publishes a port. Prometheus must scrape the Incus API, which listens on
`127.0.0.1:8443`, and node_exporter must see the host's own network
interfaces; neither is reachable from a container on a Docker bridge network.
On the host network, every listener is a deliberate one: Loki and Tempo keep
their rings in memory, so they open no cluster ports, and the configuration
tests check that every listen address is `127.0.0.1` (or the VM listener
address, or on a paired lab node the tailnet address of the split-inference
receiver). The configurations were run once with the pinned releases while
they were written, and every process listened only on `127.0.0.1`.

PostgreSQL is the exception the other way round: its container has no
network at all. Grafana reads it through the reader socket directory as
`potka_grafana`, the exporter through the service socket directory as
`pinka_monitor` ([ADR-0010](../adr/0010-postgres-socket-only.md)).

Related: [How benchmark targets are isolated](target-isolation.md),
[Lab host architecture](../architecture.md),
[How to reach Grafana](../how-to/reach-grafana.md).
