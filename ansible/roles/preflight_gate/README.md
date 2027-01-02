# preflight_gate

First role after `platform_facts`. It runs
preflight again, read-only (`--no-write`), and compares outcome, provider and
feature flags with the host profile that bootstrap validated for this run. If
anything differs and bootstrap was not run with `--refresh-profile`, the play
stops with bootstrap signal 77, lists the differences and what preflight now
finds, and says whether to act on it or to accept it with
`--refresh-profile`: a host whose GPU or KVM disappeared is never provisioned
as if nothing happened.

It also refuses an outcome that the recorded consent does not cover (for
example `degraded` without `accept_degraded`), so the play cannot be run
around bootstrap's gate, and refuses `observability_gpu_exporter: dcgm` where
the lab uses the GPU but the `dcgm_metrics` feature is off (WSL2, no NVIDIA
driver loaded): the chosen exporter runs, or the play stops before anything
changes; the other exporter never runs in its place.

Preflight runs with the same choices as bootstrap's: `--nvidia-driver` with
the machine's `install_nvidia_driver`, and `--accept-mok-enrollment` when the
host profile records that consent. If
`install_nvidia_driver` differs from what bootstrap gave preflight (for
example a templated value bootstrap cannot read), the play stops with signal 77.

## Facts it sets

| Fact | Content |
| --- | --- |
| `pinka_host_profile` | the fresh host profile |
| `pinka_features` | its feature flags (`gpu_inference`, `gpu_training`, `vm_targets`, `dcgm_metrics`) after the plan's switches: `gpu_inference` only where vLLM serves, `gpu_training` only where training jobs run on the GPU |
| `pinka_training` | where training jobs run: `gpu`, `cpu` (the CPU-only variant, `training: cpu`) or `off` |
| `pinka_training_caps` | `training_caps` with `memory_max: auto` (or left out) replaced by the cap preflight computed from this host |

The switches and the cap come from the fresh profile's
`requirements.switches`, so every role follows what preflight checked with
the same plan.

The entry point `facts` (`tasks/facts.yml`) sets them from the profile in
`preflight_gate_profile`. `main` passes its fresh profile; `restore.yml`,
which runs as its own play without the gate, imports `facts` with the
profile bootstrap passes (`host_profile`), so a restore re-verifies the
model and re-renders the vLLM deployment exactly where vLLM serves.

## Variables

See `meta/argument_specs.yml`.

## Idempotency

Read-only: preflight runs with `--no-write` even outside check mode.
