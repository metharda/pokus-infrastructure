---
title: How to fix a failed doctor check
type: how-to
audience: [operator]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: What each failed pinka doctor check means and how to fix it, one section per check ID.
---

# How to fix a failed doctor check

`pinka doctor` prints one line per check with its ID, what it found and,
for failures, a remediation. This page has one section per check ID with
more detail. The checks themselves are listed in
[Doctor checks](../reference/doctor-checks.md). Most fixes end with running
bootstrap again: it converges everything it manages, and its last stage runs
doctor.

!!! note "Prerequisites"
    - A lab host provisioned by bootstrap.
    - An admin account on the host (member of `pinka-admin`).
    - The checkout bootstrap runs from and the host_vars file name
      (`<machine>` below).

## Run doctor and find the failed checks

1. Run doctor:

    <!-- qa:run env=E2 -->
    ```bash
    sudo pinka doctor
    ```

    Lines starting with `FAIL` are failed checks of severity error, `warn`
    failed warnings. Under each one, `->` gives the remediation.

2. For a machine-readable report, add `--json`.

3. Most fixes re-run bootstrap, either completely or for one role:

    <!-- qa:skip reason="provisions the host" -->
    ```bash
    sudo ./bootstrap/bootstrap.sh --machine <machine> --tags <role>
    ```

    `<machine>` is the host_vars file name, `<role>` the role named in the
    section below. Without `--tags` bootstrap converges everything.

## `install.record`: the install record is missing or damaged {#check-install-record}

`/var/lib/pinka/install-record.json` says what existed on the host before
pinka and what pinka added since; uninstall and every role that must leave a
pre-existing component alone read it (see
[Components that existed before pinka](../explanation/pre-existing-components.md)).
Doctor fails when it is missing, is not a JSON object, lacks one of its parts
(`created_at`, `legacy`, `preexisting`, `added`), or is not owned by root or
writable by anyone else.

- **Missing:** run bootstrap. On a host pinka provisioned before the record
  existed (its own files or units are already there) it writes a *legacy*
  record, which decides nothing: pinka's marks
  (its names, the managed `daemon.json` label, the `tag:pinka-*` tags) then
  say what is pinka's.
- **Damaged:** restore the file from the last backup of `/var/lib/pinka`.
  Never edit it by hand and never delete it: a new record would list
  everything pinka added as pre-existing, and uninstall would then keep it.
- **Wrong owner or mode:** `sudo chown root:root` and `sudo chmod 0600` the
  file.

## `preflight.outcome`: preflight no longer allows the lab {#check-preflight-outcome}

A fresh, read-only preflight decided `unsupported`, `needs_action` or failed.
Run `pinka preflight` to see why; its summary names every failed
requirement. Typical causes are a changed kernel or a new conflicting
package. See [How to check whether a machine can host the lab](check-a-host.md).

When the check passes, its detail also names what is pending verification, the
OS release or the environment; that is no failure
([Support matrix](../support-matrix.md)).

## `preflight.drift`: the host changed since bootstrap {#check-preflight-drift}

Outcome, provider or a feature flag differs from `/etc/pinka/host-profile.json`
(for example the GPU is no longer usable, so `gpu_inference` is off). If the
change is wanted, store the new profile with bootstrap's `--refresh-profile`;
otherwise restore the previous state (driver, hardware).

## `services.units`: a unit of the lab is not active {#check-services-units}

One of the units of `pinka-lab.target` failed or is stopped. Read its status
and log, fix the cause, then start the lab:

<!-- qa:skip reason="the unit name comes from the doctor output" -->
```bash
systemctl status <unit>
journalctl -u <unit> -b
sudo pinka start
```

`<unit>` is a unit named in the doctor output.

## `services.containers`: a container is missing, unhealthy or on another image {#check-services-containers}

A lab container does not run, its health check fails, or it runs an image
other than the digest pinned in `versions.lock.yml`. Look at the container
with `sudo docker ps --all` and `sudo docker logs <container>` (`<container>`
is the name from the doctor output). Bootstrap recreates containers from the
pinned digests: run it with the tag of the owning role (`postgres`, `opa` or
`observability`).

## `network.listeners`: something listens outside loopback {#check-network-listeners}

A process listens on an address other than `127.0.0.1` or `::1`. Only sshd
(firewalled), Tailscale, Incus's DNS and DHCP server on its bridges, DHCP
clients and time daemons may. Find the process with `sudo ss -lntup`, then
stop it or bind it to `127.0.0.1`. If a host service must listen, add its
process name to `doctor_listener_processes` in the host_vars file and run
bootstrap with `--tags doctor`. Split inference adds listeners on the node's
tailnet address (`tailscale ip`): ports 18704 and 18710 on an inference node,
4317 on its paired lab node; anything else there is unexpected.

On a shared host, a listener the host had before pinka is expected when it
matches the install record exactly: the same protocol, address and port,
the same owning unit and the same process. The check names such listeners
with `kept` (the firewall keeps them reachable as found) or `closed by the
firewall` (closed with the owner's consent); pinka never stops them. A
listed listener is one that appeared after the install, or a recorded one
that moved to another address or now belongs to another unit or program.
pinka's own services never count as pre-existing, a dedicated host gets no
such exception, and none applies while the install record can be changed
by anyone but root (then `install.record` fails too). See
[Access to the host](install-next-to-existing-components.md#access-to-the-host).

## `network.install_path`: the install's access path is still open {#check-network-install_path}

A warning. The install came over SSH from outside the tailnet (from the LAN,
for example), and that path is still open: pinka closes it only with the
owner's consent (`firewall_close_install_path: true`, or the checkbox on the
installer's Remote access screen) and only after a researcher logged in with
a key over the tailnet in the same run.
Give the consent if it is missing, run bootstrap again and, while it runs,
log in as a researcher with their key from another device on the tailnet
(`ssh researcher1@<machine name>`); a login from before the run, from the
host itself or without a key does not count. The run closes the path at its end; the session you started it from
stays open until you leave it. If the path is meant to stay open, the
warning stays.
The check is skipped when the install ran on the console or over the
tailnet, and where the install record is missing or legacy (one marked so
[by mistake](troubleshoot.md#locked-out-after-a-stopped-first-run) counts).

## `network.firewall`: firewall rules are missing {#check-network-firewall}

The nftables table `inet pinka_filter`, the firewalld zones `pinka-tailnet`
and `pinka-run` or ufw are missing or inactive, the access guard's table
`inet pinka_access_guard` (every backend; it drops what the owner consented
to close) is missing, or the `DOCKER-USER` rules that let Incus bridges pass
Docker's forwarding policy are missing. Run bootstrap with
`--tags firewall,doctor` (`doctor` writes down which firewall the lab uses) and
see [How to configure the firewall backend](firewall-and-selinux.md).

"filters too, without the lab's rules" means that ufw or firewalld was turned
on after the last bootstrap run, or does not start at boot (`systemctl
is-enabled ufw`), and drops what the lab needs. Once it starts at boot, the same
command puts the lab's rules into that firewall
([Turn ufw or firewalld on later](firewall-and-selinux.md#turn-ufw-or-firewalld-on-later)).

## `network.tailscale`: Tailscale is not as expected {#check-network-tailscale}

Tailscale is not logged in, the host name or tags differ from what is
expected, or Funnel or Tailscale SSH is on. What is expected depends on who
logged the node in:

- **pinka joined the node:** the host name and tag of the host_vars file.
  Log in again with bootstrap's Tailscale step (`--tags tailscale`).
- **The node was logged in before pinka** (an adopted node): the host name
  and tags the install record noted at the first install. pinka never logs
  such a node in or out and never changes its name or tags; restore them in
  the Tailscale admin console or with `tailscale set` yourself.

Funnel and Tailscale SSH must never be on. Remove them:

<!-- qa:skip reason="changes the Tailscale configuration" -->
```bash
sudo tailscale funnel reset
sudo tailscale set --ssh=false
```

## `network.tailscale_identity`: an adopted node lacks the lab's tag or its key expires {#check-network-tailscale_identity}

A warning, only on an adopted node. The node does not carry the lab's tag
(`tag:pinka-lab` by default), or its node key expires, as it does for a
node logged in with a personal account. Neither stops the lab, but:

- without the tag, the tailnet ACL has to name the node another way (its
  host name or address) to let researchers reach SSH and nothing else;
- when the key expires, the lab leaves the tailnet until the owner signs in
  again.

Tag the node or disable its key expiry in the Tailscale admin console, or
accept the warning. [Security model](../security.md) explains the trade-off.

## `gpu.docker`: no GPU visible in a container {#check-gpu-docker}

A container of the pinned CUDA image does not see the GPU. Check the driver
with `nvidia-smi` (on WSL `/usr/lib/wsl/lib/nvidia-smi`), then run bootstrap
with `--tags nvidia_container_toolkit`. After a driver update on bare metal a
reboot is often needed.

## `gpu.cdi`: Docker does not give containers the GPU through CDI {#check-gpu-cdi}

A GPU feature is on, and `docker info` lists no CDI spec directories. Docker
Engine 28.2 and later enable CDI unless `daemon.json` turns it off.

- **A Docker pinka installed:** run bootstrap with `--tags docker`. On a
  Docker without CDI support bootstrap records the NVIDIA runtime instead,
  and this check passes with that method.
- **A Docker that existed before pinka:** pinka never changes it. Remove
  `"features": {"cdi": false}` from `/etc/docker/daemon.json` (on Docker
  older than 28.2 add `"features": {"cdi": true}`), then restart Docker
  yourself at a time that suits its other containers.

Check the result:

<!-- qa:run env=E2 -->
```bash
docker info --format '{{json .CDISpecDirs}}'
```

It prints a list of directories, not `null` or `[]`.

## `gpu.driver_cuda`: the driver is too old for the vLLM image {#check-gpu-driver_cuda}

The NVIDIA driver supports an older CUDA version than the one the pinned vLLM
image is built on (`cuda` of `containers.images.vllm` in `versions.lock.yml`;
doctor compares major and minor), or `nvidia-smi --version` does not report
it. Preflight makes the same comparison and turns `gpu_inference` off.

- **Bare metal or a VM with passthrough:** install a driver branch that
  supports that CUDA version with your distribution's packages, then reboot.
  pinka never upgrades an installed driver on its own.
- **WSL2:** update the NVIDIA driver on Windows. Never install a Linux NVIDIA
  driver inside WSL.

Check the result with `nvidia-smi --version` (on WSL
`/usr/lib/wsl/lib/nvidia-smi --version`): its `CUDA Version` line must be at
least the image's major and minor version.

## `docs.service`: the docs service does not serve the release {#check-docs-service}

A documentation release is configured (`docs_release`), but no release is
installed in `/usr/local/share/pinka/docs` or `pinka-docs.service` is not
active. Install the release (`sudo pinka docs install TARBALL --sha256 SUM`,
or run bootstrap with `docs_release` set), then start the service with
`sudo systemctl start pinka-docs.service` and read its log with
`journalctl -u pinka-docs.service -b`. See
[How to serve a documentation release on the lab](install-docs-release.md).
Skipped while `docs_release` is null.

## `gpu.vllm`: vLLM does not answer {#check-gpu-vllm}

A deployment is active but vLLM's `/health` does not answer 200. Read the
log with `journalctl -u pinka-inference.service -b` and
`sudo docker logs pinka-vllm`. Loading a model can take minutes; check again
before acting. See [How to add a model](add-a-model.md) for activating a
deployment again.

## `gpu.exporter`: the GPU exporter does not answer, reads no GPU, or another one answers {#check-gpu-exporter}

Full and inference nodes that use the GPU. The exporter that
`observability_gpu_exporter` names (`nvidia_smi`, the default, or `dcgm`)
runs in the container `pinka-gpu-exporter` and serves its metrics on
`127.0.0.1` at the `gpu_exporter` port. No other exporter stands in for the
one you chose, so the check fails when:

- nothing answers there, or the answer is not 200;
- the metrics are not that exporter's (`nvidia_smi_*` for `nvidia_smi`,
  `DCGM_FI_DEV_*` for `dcgm`), or both exporters' are there;
- the nvidia-smi exporter serves no `nvidia_smi_gpu_info`: it read no GPU
  (it still serves its own status metrics when nvidia-smi fails);
- `/etc/pinka/lab.json` has no `gpu.exporter` or `gpu.exporter_metrics`
  (written by an older bootstrap): run bootstrap with `--tags doctor`.

Read the container's log with `sudo docker logs pinka-gpu-exporter` and run
bootstrap with `--tags observability`, which starts the chosen exporter and
only that one. The DCGM exporter runs without capabilities, so it collects
no profiling metrics; if it cannot start on this GPU or driver, its log says
why, and `observability_gpu_exporter: nvidia_smi` in `host_vars` switches to
the nvidia-smi exporter.

## `inference.pairing`: a split-inference node is not paired as configured {#check-inference-pairing}

Lab and inference nodes only (`node_role: lab` or `inference`). One of these
is wrong:

- `/etc/pinka/inference/self.crt` or `self.key` is missing: run bootstrap
  with `--tags inference_control`.
- `self.key` has the wrong owner or mode: it is `root:root 0600` on a lab
  node (only the root-run forwarder uses it) and `root:pinka-inference 0640`
  on an inference node (the control endpoint's account reads it). Run
  bootstrap with `--tags inference_control`, which sets them.
- The node is paired, but its host_vars file does not name the peer: set
  `inference_lab_node` (inference node) or `inference_remote_node` (lab node)
  to the node in `/etc/pinka/inference/peer.json` and apply it as
  [How to pair an inference node](pair-inference-node.md) describes.
- The host_vars name another node than the pairing, or `peer.crt` is missing:
  pair the nodes again.
- A certificate expires within `doctor_certificate_renew_days` (30): delete
  `self.crt` on that node, run bootstrap with `--tags inference_control`
  (it issues a new certificate) and pair the nodes again.

The check is skipped on a node that is neither paired nor configured (the
key's owner and mode are checked even then).

## `inference.split_guard`: another tailnet node can reach the split-inference ports {#check-inference-split_guard}

Lab and inference nodes only. The table `inet pinka_split_guard` admits
only the paired node's tailnet address to the split-inference ports on
`tailscale0` (an inference node: the vLLM API and the control port; a lab
node: OTLP gRPC); before a pairing it admits nobody. One of these is wrong:

- The table is not loaded: run bootstrap with `--tags firewall`, or reload it:

    <!-- qa:skip reason="changes the firewall of a split node" -->
    ```bash
    sudo systemctl restart pinka-split-guard.service
    ```

- The pairing record has no tailnet address (a pairing made before the
  guard existed): pair the nodes again, as
  [How to pair an inference node](pair-inference-node.md) describes.
- The guard admits another address than the record's: reload it as above.
  If the peer's tailnet address changed (the node joined the tailnet
  again), pair the nodes again.
- The pairing port is open: `pinka pair show` is waiting, or was stopped
  less than a minute ago; the port closes by itself.

## `inference.remote`: the paired inference node does not answer {#check-inference-remote}

Lab nodes only (`node_role: lab`), once `inference_remote_node` is set and
the nodes are paired (`/etc/pinka/inference/peer.crt` exists; before that,
`inference.pairing` says what is missing). Doctor asks the paired inference
node for `GET /health` through the inference forwarder on
`127.0.0.1:18710`, and the message names the node.
One of these is wrong:

- Nothing answers: the inference node is powered off, off the tailnet, or
  its control endpoint is down; or the forwarder here is not running. While
  this lasts, the platform's requests through the forwarder fail rather than
  hang, and nothing falls back to another node or model. On the inference
  node:

    <!-- qa:skip reason="needs a split-inference pair" -->
    ```bash
    systemctl status pinka-inference-control.service
    tailscale status
    ```

    and here:

    <!-- qa:skip reason="needs a split-inference pair" -->
    ```bash
    systemctl status pinka-inference-forwarder.service
    ```

  When the node answers again, nothing needs pairing again: the next
  requests succeed, and platform services the health gate held back start
  with the next `pinka start`.
- The node answers, but its vLLM does not while a deployment is active
  there: run `pinka doctor` on the inference node (its `gpu.vllm` check)
  and reactivate the deployment.
- Another answer than the control endpoint's health report: the port is
  not the forwarder's; check that `pinka-inference-forwarder.service` owns
  `127.0.0.1:18710` (`sudo ss -ltnp`).

The check passes when the node answers and no deployment is active there.

## `gpu.arbiter`: the GPU arbiter's socket, mode or log is wrong {#check-gpu-arbiter}

One of these is wrong:

- `/run/pinka/gpu.sock` is missing, or it does not belong to the active
  platform's controller (`root` before the platform is deployed,
  `pinka-inference` on an inference node) with mode 0600.
- `/var/lib/pinka/gpu/state.json` holds no valid mode.
- The GPU is `training` a run whose unit `pinka-gpu-job@<run>.service` is
  not running.
- `/var/lib/pinka/gpu/transitions.jsonl` has a line that is not JSON.

Read the arbiter's log, then install the arbiter again; the boot unit
settles a run whose unit is gone:

<!-- qa:skip reason="changes the lab host" -->
```bash
journalctl -u 'pinka-gpu-*' -b
sudo ./bootstrap/bootstrap.sh --machine <machine> --tags gpu_arbiter
sudo systemctl restart pinka-gpu-arbiter.service
```

`<machine>` is the name of this host's host_vars file. Never edit
`state.json` or `transitions.jsonl` by hand. See
[The GPU arbiter](../explanation/gpu-arbiter.md). Skipped on a `lab` node,
which has no arbiter.

## `training.containers`: a training job's container has other options {#check-training-containers}

A running `pinka-job-<run>` container has a network, a writable root file
system, a capability, no `no-new-privileges`, an unconfined profile, a host
namespace, runs as root, or has a mount other than the base model and
datasets (read-only) and the run's `output/` and `checkpoints/`. The arbiter
never starts such a container: something else started or changed it. Stop
the run and install the arbiter again:

<!-- qa:skip reason="stops a training run on the lab host" -->
```bash
sudo pinka gpu idle
sudo ./bootstrap/bootstrap.sh --machine <machine> --tags gpu_arbiter
```

`<machine>` is the name of this host's host_vars file. Treat the run's
adapter as untrusted: it is not registered when the run did not end
`succeeded`. [GPU arbiter requests](../reference/gpu-arbiter.md#the-jobs-container)
lists the options. Skipped while no run is running.

## `training.adapters`: a registered adapter is damaged {#check-training-adapters}

An adapter directory below `/srv/pinka/models/adapters/<name>/<sha256>/`
is not root's with mode 0555, has no `MANIFEST.json` or `LINEAGE.json`, its
manifest names another hash, or its files no longer match the hash in its
name. A registered adapter is never changed; remove the damaged directory
and train it again (a deployment that names it is refused until then):

<!-- qa:skip reason="removes an adapter on the lab host" -->
```bash
sudo rm -rf /srv/pinka/models/adapters/<name>/<sha256>
```

`<name>` and `<sha256>` are the adapter's name and hash from doctor's
message. [How to run a training job](run-training-job.md) shows how to train
it again. Skipped while no adapter is registered.

## `training.datasets`: a published dataset is damaged or lists test instances {#check-training-datasets}

A dataset below `/srv/pinka/training/datasets/<sha256>/` has no
`PROVENANCE.json`, its provenance names another hash, it lists an instance
of the `test` split, its files no longer match its hash, or it is not
`root:pinka-datasets` 0750. The arbiter refuses to mount it either way.
Remove it and have the platform publish it again (a dataset with test
instances is a platform defect: report it to the platform's developers):

<!-- qa:skip reason="removes a dataset on the lab host" -->
```bash
sudo rm -rf /srv/pinka/training/datasets/<sha256>
```

`<sha256>` is the dataset's hash from doctor's message. Skipped while no
dataset is published, and on hosts that do not train.

## `training.caps`: a training job exceeds this host's caps {#check-training-caps}

A warning: a job of the active platform asks for more memory, CPUs or run
time than this host's `training_caps` allow, so the GPU arbiter refuses
every run of it (bootstrap printed the same warning when the platform was
deployed). With `memory_max: auto` (the default) the memory cap follows this
host's memory and what else runs on it (`sudo pinka preflight` shows how,
[Capacity planning](../explanation/capacity-planning.md)). Either set the
caps in the machine's host_vars (an explicit `memory_max` such as `12G` wins
over the computed one) and apply them, or deploy a release whose jobs ask for
less:

<!-- qa:skip reason="changes the lab host" -->
```bash
sudo ./bootstrap/bootstrap.sh --machine <machine> --tags gpu_arbiter,doctor
```

`<machine>` is the name of this host's host_vars file, in which
`training_caps` holds the new values. Skipped on hosts that do not train and
while the platform declares no job.

## `training.availability`: whether this host trains {#check-training-availability}

A notice, not an error: training runs only on a `full` node. On a `lab` or
`inference` node the arbiter refuses `train` and `publish-dataset`, and
`pinka status` says so. Training on a lab and inference pair is future work;
to train, use a `full` node ([Node roles](../node-roles.md)).

On a `full` node training is off where the training switch says so:
`training: off`, or `training: auto` on a host without a usable GPU
(`sudo pinka preflight` names the reason). To run the jobs' CPU-only
variant there, set `training: cpu` in the machine's host_vars and run
bootstrap again ([Capacity planning](../explanation/capacity-planning.md)
shows what it adds to the recommended memory).

## `inference.isolation`: the inference guard admits the wrong accounts {#check-inference-isolation}

Only root, infra's own clients (`pinka_inference_clients`: the scrapers,
vLLM's own health check as `pinka-vllm` and, on an inference node, the
control endpoint) and the active platform's controller and inference broker
reach the inference API on `127.0.0.1` (vLLM, or on a lab node the inference
forwarder); only root and the controller reach the forwarder's control port.
Doctor checks that the nftables table `inet pinka_inference_guard` is loaded
and that its sets `inference_clients` and `inference_control_clients` admit
exactly the UIDs of those accounts on their ports. The guard resolves the
platform's accounts when it loads, so a deployment that did not reload it
leaves the old ones. Load the guard again:

<!-- qa:skip reason="changes the firewall of the lab host" -->
```bash
sudo systemctl restart pinka-inference-guard.service
sudo ./bootstrap/bootstrap.sh --machine <machine> --tags firewall,platform
```

`<machine>` is the name of this host's host_vars file; run bootstrap when
the restart does not help. `systemctl status pinka-inference-guard.service`
shows why the guard did not load. See
[ADR-0016](../adr/0016-telemetry-query-isolation.md) for why accounts, not
vLLM's API key, decide.

## `disk.free_space`: a mount point is filling up {#check-disk-free_space}

A file system the lab uses (the research space, Docker's data root, the
Incus pool's loop file, `/opt/pinka`) has less than
`doctor_disk_warn_free_percent` (15 %) free, or the free space doctor
recorded on its runs over the last week shrinks fast enough to fill it within
`doctor_disk_full_within_days` (7 days). Doctor keeps the record in
`/var/lib/pinka/doctor/disk-history.json`. `sudo pinka preflight` shows what
grows and how much the retention settings allow; lower them
(`observability_prometheus_retention` and `_size`, `observability_loki_retention`,
`observability_tempo_retention`, `backup_pgdump_keep`), delete training runs
or datasets that are no longer needed, or give the file system more space.

## `incus.pool`: the pool has another driver {#check-incus-pool}

The Incus pool `pool0` uses another driver than LVM thin, the only
one pinka creates
([ADR-0017](../adr/0017-lvm-thin-only-for-the-incus-pool.md)). Bootstrap
never recreates a pool, so a pool made before (or by hand) keeps its driver.
Move the instances and images you need elsewhere, delete the pool
(`incus storage delete pool0` once nothing uses it), and run
bootstrap again: it creates the pool as an LVM thin pool.

## `incus.pool.undersized`: the pool is smaller than its requirement {#check-incus-pool-undersized}

The thin pool's data is smaller than the sum of everything that may be
written to it, less the thin pool's metadata and LVM's overhead, which lie
outside it. Preflight computes the sum for the stored plan: the projects'
disk limits, the image volumes, the metadata, LVM's overhead and the
headroom ([Capacity planning](../explanation/capacity-planning.md)). Doctor
measures the thin pool, not the volume group or the loop file: a volume
group grown without extending the thin pool holds space the pool cannot use.
pinka never resizes a pool, so a pool created before a change of the plan
(more researchers, a larger `incus_user_limits` `limits.disk`, a larger
`incus_pool_volume_size`) keeps its size. Grow it, or lower the projects'
limits (`incus_concurrent_targets`, the profiles' root disks, the
researchers' `incus_user_limits` `limits.disk`, `incus_pool_volume_size`)
and run bootstrap again:

- **A loop pool:** `sudo incus storage set pool0 size=<size>`,
  with the size doctor names; Incus grows the file and the thin pool. The
  size must be larger than the pool's current size: Incus refuses a smaller
  size. Run bootstrap again: it preallocates the grown file.
- **A dedicated device:** add a disk to the pool's volume group
  (`sudo vgextend pool0 <device>`) and extend the thin pool into it
  (`sudo lvextend -l +100%FREE pool0/IncusThinPool`).

`<size>` and `<device>` are the size doctor names and the added disk's
`/dev/disk/by-id/` path. Then run `sudo pinka doctor` again.

## `incus.pool.space_low`: the uncommitted space is low {#check-incus-pool-space_low}

The pool's uncommitted space, its thin pool's data size minus everything
that may still be written to it, is below three image volumes (three times
the pool's `volume.size`): room for two more images and a build's temporary
one. The projects' disk limits are caps; what fills the headroom is images:
images researchers import into their personal projects and use, and images
the platform derives in `build`
([How doctor counts the Incus pool](../explanation/incus-pool-accounting.md)).
Doctor's message names the count by part.

1. List the images and the projects' instances and snapshots:

    <!-- qa:skip reason="needs a lab host with Incus" -->
    ```bash
    sudo incus image list --all-projects
    sudo incus list --all-projects
    ```

2. Delete images no one uses (`sudo incus image delete <fingerprint>
   --project <project>`), lower a project's `limits.disk` if it is larger
   than it needs, or grow the pool as under
   [`incus.pool.undersized`](#check-incus-pool-undersized).

## `incus.pool.overcommitted`: the pool cannot hold what is promised {#check-incus-pool-overcommitted}

The uncommitted space is at or below zero: if the projects' instances grew
to the limits they were given, the thin pool would fill, and a full thin
pool stops every volume at once. Besides images, a likely cause is a backup
import: Incus restores a backup's snapshots, which no limit counts, and a
VM's disk at the backup's own size
([How doctor counts the Incus pool](../explanation/incus-pool-accounting.md#what-incus-does-not-count)).
Doctor's message names the count by part. Free space now as under
[`incus.pool.space_low`](#check-incus-pool-space_low): list the snapshots too
(`sudo incus snapshot list <instance> --project <project>`) and delete the
imported ones nobody needs (`sudo incus snapshot delete <instance>
<snapshot> --project <project>`), or grow the pool.

## `incus.pool.metadata_high`: the thin pool's metadata is 80 % used {#check-incus-pool-metadata_high}

The thin pool's metadata volume is at or above 80 % (lvmthin(7): LVM's own
first warning), or its usage cannot be read (see
[`incus.pool.metadata_full`](#check-incus-pool-metadata_full)). Each volume and snapshot takes metadata; delete unused
images, snapshots and instances. To make room, extend the metadata volume
(`sudo lvextend --poolmetadatasize +1G pool0/IncusThinPool`, which
needs free space in the volume group).

## `incus.pool.metadata_full`: the thin pool's metadata is 90 % used or unreadable {#check-incus-pool-metadata_full}

The metadata volume is at or above 90 %, or its usage cannot be read (the
thin pool is not active). A full metadata volume stops every thin volume of
the pool: extend it now as under
[`incus.pool.metadata_high`](#check-incus-pool-metadata_high). If the usage
cannot be read, check the pool with `sudo lvs -a pool0` and
`sudo incus storage info pool0`.

## `incus.pool.loop_allocated`: the loop file is not fully allocated {#check-incus-pool-loop_allocated}

A loop pool's file has fewer blocks allocated than its size: part of the
pool is not backed by the file system it lives on, and if that file system
fills, the thin pool fails. Bootstrap preallocates the file (`fallocate`)
when it creates the pool and whenever it finds the file sparse, for
instance after `incus storage set pool0 size=...` grew it. Check the
file and run bootstrap again:

<!-- qa:skip reason="needs a lab host with Incus" -->
```bash
sudo stat --format='%s bytes, %b blocks of %B' /var/lib/incus/disks/pool0.img
sudo ./bootstrap/bootstrap.sh --machine <machine> --tags incus
```

`<machine>` is the name of this host's host_vars file. If bootstrap cannot
allocate the file, its file system lacks the space: free space there or
move the pool to a dedicated disk.

## `incus.pool.discards`: the loop pool passes discards down {#check-incus-pool-discards}

A loop pool's thin pool must not pass discards down to its loop file: a
discard would punch a hole in the preallocated file, and the space it gives
back would no longer be the pool's. With `nopassdown` the thin pool
still frees the discarded blocks for reuse inside the pool. Bootstrap sets
it on new and existing loop pools; LVM changes it on an active pool. Check
and set it:

<!-- qa:skip reason="needs a lab host with Incus" -->
```bash
sudo lvs -o lv_name,discards pool0
sudo lvchange --discards nopassdown pool0/IncusThinPool
```

Then run [`incus.pool.loop_allocated`](#check-incus-pool-loop_allocated)'s
fix if the file has holes. A pool on a dedicated device keeps LVM's default
and is not checked.

## `incus.pool.loop_space_low`: the reserve beside the loop file is in use {#check-incus-pool-loop_space_low}

The file system that holds a loop pool's file has less free space than the
reserve preflight leaves beside the file (50 GiB by default); preflight warns
of the same in its summary. A loop pool's
file is preallocated, but the host's file system can still take space under
it: on btrfs a snapshot of the subvolume that holds the file, a scrub or a
balance makes later writes into the file take new space; and anything else
on that file system (logs, packages, the lab's other stores) shares the
same free space
([How doctor counts the Incus pool](../explanation/incus-pool-accounting.md#under-a-loop-pool)).
Free space on that file system (delete old snapshots of its subvolume, logs
and files nobody needs), or move the pool to a dedicated device
(`incus_pool_source: device`), which does not depend on the host's free
space. On WSL this check measures the distribution's ext4, not the Windows
drive that holds its virtual disk: keep at least the pool's size free on
that drive ([WSL2 hosts](../providers/wsl2.md)).

## `incus.pool.loop_space_full`: the loop file's file system is nearly full {#check-incus-pool-loop_space_full}

The file system that holds a loop pool's file has less free space than three
image volumes (three times the pool's `volume.size`, 9 GiB by default): a
write into the pool that needs new space there may fail, and a thin pool
whose backing write fails stops its volumes. Preflight reports the same
before bootstrap changes anything (`needs_action`). Free space now as under
[`incus.pool.loop_space_low`](#check-incus-pool-loop_space_low).

## `incus.pool.loop_nocow`: the loop file on btrfs has no No_COW {#check-incus-pool-loop_nocow}

A loop pool's file on btrfs lacks the No_COW attribute: every write into it
can take new space on the file system. Bootstrap creates a new pool's file
with No_COW (it sets the attribute on its directory first), but No_COW
cannot be set on a file that already holds data. Check it, then re-create
the pool's file, or move the pool to a dedicated device:

<!-- qa:skip reason="needs a lab host with Incus" -->
```bash
lsattr /var/lib/incus/disks/pool0.img
```

To re-create it, Incus must find nothing that uses the pool:

1. Export the instances and custom volumes you need (`sudo incus export
   <instance> --project <project>`, `sudo incus storage volume export
   pool0 <volume> --project <project>`), then delete them.
2. Remove the root disk on this pool from every profile that has one
   (`sudo incus profile device remove <profile> root --project <project>`;
   `incus storage show pool0` lists them under `used_by`).
3. Delete the pool (`sudo incus storage delete pool0`); Incus deletes
   its file.
4. Run bootstrap again: it creates the pool with a No_COW file and gives the
   profiles their root disks back; then import what you exported.

`<instance>`, `<volume>`, `<profile>` and `<project>` are the names
`incus storage show pool0` lists. Avoid snapshots of the subvolume
that holds the file (snapper, timeshift): after one, writes into the file
take new space even with No_COW.

## `incus.pool.buckets`: a storage bucket is on the pool {#check-incus-pool-buckets}

A storage bucket exists on the pool. No project limit counts buckets, so a
bucket could fill the pool past what is promised to the projects; pinka
installs no MinIO, which Incus needs to serve buckets, and doctor fails on
any bucket. Find and delete them:

<!-- qa:skip reason="needs a lab host with Incus" -->
```bash
sudo incus storage bucket list pool0 --all-projects
sudo incus storage bucket delete pool0 <bucket> --project <project>
```

`<bucket>` and `<project>` are a bucket's name and project from the list.

Doctor recognizes a bucket by its LVM volume (`buckets_...`); see
[How doctor counts the Incus pool](../explanation/incus-pool-accounting.md).

## `doctor.periodic`: the periodic run's report is old or missing {#check-doctor-periodic}

Doctor's periodic run (`pinka-doctor.timer`, every
`doctor_periodic_interval_minutes`) writes its report to
`/var/lib/pinka/doctor/last.json`. The report is missing or unreadable, or
older than twice the interval: the timer stopped, or the run fails.

<!-- qa:skip reason="needs a lab host" -->
```bash
systemctl status pinka-doctor.timer pinka-doctor.service
journalctl -u pinka-doctor.service -n 50
sudo systemctl start pinka-doctor.service
```

Exit status 3 means doctor itself failed (its message is in the journal);
1 and 2 are results, listed in the report and by `sudo pinka status`.

## `incus.objects`: a project or profile is missing {#check-incus-objects}

The `main` or `build` project or one of the lab's profiles is missing. Run
bootstrap with `--tags incus`; it creates missing objects and never deletes
any.

## `lab.root`: the lab root is not the one pinka recorded {#check-lab-root}

The install record names the lab root's identity: its path, where its
symbolic links led, whether it was a mount point, and the id of the marker
inside it. Doctor changes nothing. The detail names each difference:

- the file system is not mounted (no mount point, no marker), or another
  one is mounted there;
- a link leads elsewhere;
- a directory on the way to the lab root or to a link's target belongs
  to another account, is writable by group or others, or does not exist
  or cannot be looked at;
- a link on the way belongs to another account;
- the marker is missing or another lab's.

Make the recorded lab root the lab root again: mount its file system at
its path (check `/etc/fstab`), or put the link back. For each directory or
link on the way that the detail names, first check what the directory
holds and where the link leads: another account could have changed them.
Then give it to root (`chown -h root`) and take group's and others' write
access from a directory (`chmod go-w`), but only where no other account
needs to write: never change `/tmp` or another account's home for this,
because a lab root cannot stay below one. A link can instead be removed
and made again by root. If an uninstall with `--purge-data` did not finish, run it again with `--purge-data`. Until then, stop the
lab's services: anything they wrote meanwhile went to the wrong place.
Then run doctor again. See [The lab root](uninstall.md#the-lab-root),
also for a marker deleted by hand.

The detail also lists the lab roots an uninstall kept under another path
before this install: kept data, which nothing writes into. The check needs
root, and skips without an install record.

## `incus.networks`: a network no source of the lab accounts for {#check-incus-networks}

Every network in the projects pinka manages (Incus's `default` project,
where pinka's networks live, and pinka's own projects) must be accounted
for by one of the lab's own records, by its exact name, whatever the name
looks like:

- the networks the install record notes pinka created: the image build
  network and each researcher's personal network (one that stays after its
  researcher left the settings stays pinka's); none of them has an uplink
  (`bridge.external_interfaces`), which pinka never sets;
- a run network the run-network helper created and has not deleted since,
  as its log `/var/lib/pinka/run-networks/operations.jsonl` records it, with
  exactly the helper's settings and no other: `ipv4.address` (the IPv4
  subnet Incus chose), `ipv4.nat=false`, `ipv6.address=none` and
  `security.acls=pinka-run-default`. Any other setting, an uplink
  (`bridge.external_interfaces`) included, or a missing one is listed as a
  change. A creation the log records as failed does not count: if Incus
  created the network anyway, the helper refuses to take it over, and it
  stays listed here until it is removed (by the platform, through the
  helper's `delete`, or by an administrator).

Remove a run network only through the platform (the helper's `delete`):
the helper's log then records that it is gone. A run network removed any
other way stays the helper's in its log, so the name is accepted again if
something else creates it with the other three settings and any IPv4
address (one that overlaps a network of the host's included).

A run network whose deletion did not finish (Incus refused it, for example
while instances still used it, or the helper stopped before its last entry)
is no longer the helper's either: the helper wrote that it was being
deleted before it asked Incus. It is listed here until it is removed (by
the platform, through the helper's `delete`, once nothing uses it, or by an
administrator).

When doctor cannot read the helper's log (`cannot read the run-network
helper's log`), or the helper refuses every creation because its log is
damaged, never edit the log: a line removed by hand can make a name the
helper's again. Move the log aside (`sudo mv` it next to itself with a date
suffix) and keep it. Every run network then counts as unknown, and the
helper refuses to take over any of them: they stay listed here until the
platform deletes them through the helper (each one once nothing uses it)
and creates new ones.

The detail names each other network, and each one whose settings changed,
with its project. Doctor changes nothing. For each one, find out who created
or changed it and why:

- `sudo incus network show NAME --project PROJECT`: its description, its
  settings (an uplink in `bridge.external_interfaces`, NAT) and what uses it;
- `journalctl -u incus` around the time it appeared;
- whether the active platform created it without the run-network helper:
  a run network the helper did not create has none of its fixed settings
  (no NAT, no uplink, the run ACL) guaranteed, and the helper refuses to
  take over a network of that name; its refusal is in its log and the
  journal.

A network the lab does not know is outside its run ACL and isolation rules;
whoever owns it decides what happens to it. The check is an error and runs
in doctor's periodic run too.

On an Incus pinka did not install (`--adopt-incus`), the managed networks
it had when pinka adopted it are its owner's. The install record notes them
once, on the run that adopts it, and doctor lists them as pre-existing,
never as a failure; pinka never changes them. Without an install record, or
with a legacy one, doctor cannot tell pinka's networks from others and skips
the check (see [`install.record`](#check-install-record)).

## `images.golden`: an alias is not the golden image of its export {#check-images-golden}

An alias `<blueprint>/<version>` of one of the lab's blueprints is not the
golden image of its export: it has no export record in
`/srv/pinka/images/<blueprint>/<version>/build.json`, or it points to
another image than the record names, or to an image with an update source
(an image infra built or imported from its export never has one), or its
record has another schema than 2 (an older record names only some of the
image's properties), or its record names a fingerprint that is not 64
lowercase hexadecimal digits. The projects `build` and `main` share the
image store, so a client allowed to create images there (a platform
controller) can create the alias of a version before infra builds it; an
earlier run that stopped between the build and its export leaves an alias
without a record too. Bootstrap refuses such an alias for the version a
blueprint is at, doctor names every alias of that form, and doctor's smoke
test launches only golden images. Delete the alias:

<!-- qa:skip reason="needs an alias that is not golden on the lab host" -->
```bash
sudo incus image alias delete <alias>
```

`<alias>` is the alias the check names. The check prints an alias with
characters a terminal could act on in quotes with JSON escapes; find its
exact name with `sudo incus image alias list --format json`. Then build or
import the images again: bootstrap imports a version's export if there is
one, replacing any copy of that image already in the store, and builds the
image otherwise.

<!-- qa:skip reason="builds images on the lab host" -->
```bash
sudo pinka images build
```

When the check names a record of another schema, or a fingerprint that is
not 64 lowercase hexadecimal digits, build that version again instead; the
build writes a record of schema 2 with the image's fingerprint:

<!-- qa:skip reason="rebuilds an image on the lab host" -->
```bash
sudo pinka images build <blueprint> --rebuild
```

`<blueprint>` is the part of the alias before the `/`. The command builds
the version the blueprint is at; for an older version, delete its alias as
above and its export directory `/srv/pinka/images/<blueprint>/<version>`.

To find the client that created the alias, read the alias's
`image-alias-created` event in the journal of
`pinka-incus-events.service` (`sudo journalctl -u pinka-incus-events.service
-g image-alias-created`): its `requestor` names a client certificate by its
fingerprint, which `sudo incus config trust list` names.

## `images.properties`: a client changed a golden image's record {#check-images-properties}

A golden image of any exported version (its alias and fingerprint as its
export recorded) lacks a property its build published, has another value of
one, has a property its build did not set (such as a `requirements.*` key
that stops every instance created from it), is public, or has its
`auto_update` on. A client allowed to create images in the projects `build`
and `main` can rewrite an existing image's record this way, through a new
image request that names its fingerprint; it cannot change the image's
files, so the image is still the golden one. The export record holds every
property the build published, read from the export's own files; bootstrap
sets the image's properties to exactly those, and `public` and
`auto_update` to false, for every exported version of the blueprints it
processes:

<!-- qa:skip reason="needs a changed golden image on the lab host" -->
```bash
sudo pinka images build
```

Such a request can also set the image's profiles in the client's project;
that is not put back. Infra's own launches (the image builds, doctor's smoke
test) name their profiles; a platform's launches should name theirs too.

## `incus.auto_update`: Incus would update images by itself {#check-incus-auto_update}

The interval in force for the default project, whose image store holds the
golden images, is above 0: its own `images.auto_update_interval`, else
the server's, else Incus's default of 6 hours. Incus then updates every
image of the default project with `auto_update` on and an update source that
often and moves its aliases to the new image. Pinka's images have no update
source, but an alias a client of the shared image store created on a copy
it downloaded would move between two bootstraps.

On the Incus pinka installed, bootstrap sets the default project's own
interval back to 0; the server's interval, and with it the researchers' own
projects, it leaves alone:

<!-- qa:skip reason="changes the lab host" -->
```bash
sudo ./bootstrap/bootstrap.sh --machine <machine> --tags incus
```

`<machine>` is the name of this lab host's host_vars file.

On an Incus pinka did not install (one that existed before pinka, adopted
with `--adopt-incus`, or one its install record cannot place), pinka leaves
the setting to you, since it also governs the default project's other
images. The check warns there too when the interval is Incus's default:
doctor has no lower severity than a warning. If nothing else in the default
project needs Incus to update its images, set the default project's
interval to 0:

<!-- qa:skip reason="changes the lab host" -->
```bash
sudo incus project set default images.auto_update_interval 0
```

## `incus.certificates`: a client certificate is missing or untrusted, or an old one is trusted {#check-incus-certificates}

A service's client certificate or key under `/etc/pinka/incus/` is missing,
has the wrong owner or mode, or Incus does not trust the certificate in that
file. Run bootstrap with `--tags incus`.

`Incus also trusts` names the start of the fingerprint of another certificate
with the service's name: whoever holds its key still has the service's access
to Incus. A rotation that stopped before its end leaves one. Rotate the
certificates (again), which removes every other certificate with these names:
[How to rotate secrets and certificates](rotate-secrets.md).

## `incus.metrics`: Prometheus does not scrape Incus {#check-incus-metrics}

Prometheus has no `incus` target or it is down. Check the metrics
certificate (`/etc/pinka/incus/metrics/`) and the target page through
[Grafana and Prometheus](reach-grafana.md); run bootstrap with
`--tags incus,observability`.

## `incus.events`: the Incus event feed is not running {#check-incus-events}

`pinka-incus-events.service` copies Incus lifecycle events into the journal.
Restart it with `sudo systemctl restart pinka-incus-events.service` and read
its log if it fails again.

## `layout.tree`: a directory has the wrong owner, mode or ACL {#check-layout-tree}

A directory of the research space or of `/etc/pinka` differs from the layout
in [Lab host architecture](../architecture.md). Run bootstrap with
`--tags layout`; it restores owners, modes and default ACLs.

## `accounts.groups`: an account is in a privileged group {#check-accounts-groups}

A researcher is in `docker` or `incus-admin`, or a service account is in
`docker`. Pokus Infrastructure (pinka) never adds anyone there; remove the membership:

<!-- qa:skip reason="changes group memberships" -->
```bash
sudo gpasswd -d <user> <group>
```

`<user>` and `<group>` are named in the doctor output. An admin who needs
Docker on purpose goes into `break_glass_docker` in the host_vars file
instead (logged loudly).

## `deploy.provenance`: a deployed path has `.git` or restricted content outside the restricted area {#check-deploy-provenance}

A release or content package under `/srv/pinka/platforms/<platform>/` or
`/srv/pinka/restricted/<platform>/` contains a `.git` directory, or the
provenance record (`DEPLOYED_FROM.json`) of a restricted content package
appears outside `/srv/pinka/restricted/<platform>/` (resolution B2,
[Restricted data](../contracts.md#restricted-data)). `<platform>` is the
platform's name. Remove that deployment and deploy again from the mirror
with bootstrap.

## `platform.manifest`: the active release's manifest changed or no longer validates {#check-platform-manifest}

The manifest of the active release (`platform-manifest.yaml` in the release
directory `active.json` names) must have the SHA-256 that
`/etc/pinka/platform/active.json` and the release's `DEPLOYED_FROM.json`
record, and must still pass `pinka-platform validate` against the installed
contract. A changed hash means someone edited a deployed release; a refusal
after an infra update means the release needs a version that follows the
contract. Never edit a deployed release: deploy it again from its mirror with
bootstrap (`--tags platform`), or deploy a newer release. Skipped when no
platform is active.

## `systemd.hardening`: a platform unit lacks its hardening {#check-systemd-hardening}

A platform service's systemd properties differ from what its profile
requires: the account, the baseline of `NoNewPrivileges`, `ProtectSystem` and
the rest, `PrivateNetwork` and `RestrictAddressFamilies` of the agent, or the
`InaccessiblePaths` that hide infra's internals. The expected values are in
`hardening` of `/etc/pinka/platform/rendered.json`, written when the platform
is rendered; compare with `systemctl show UNIT`. A drop-in under
`/etc/systemd/system/UNIT.d/` that overrides a property is the usual cause:
remove it, then run bootstrap with `--tags platform`. On an inference node the
check covers `pinka-inference-control.service`; run bootstrap with
`--tags inference_control` there. Skipped when neither applies.

## `sockets.permissions`: a platform socket has the wrong owner, mode or ACL {#check-sockets-permissions}

A platform socket differs from its rendering (`sockets` of
`/etc/pinka/platform/rendered.json`: owner, group, mode and ACL entries).
With ACL entries, `ls -l` shows the ACL mask in the group bits;
`getfacl SOCKET` shows the entries. The check's result lists the dedicated
agent sockets (`untrusted_clients`). Restart the owning socket unit, which sets
them again when it starts; if that does not help, run bootstrap with
`--tags platform`. A socket that fell back to 0666 is reported by
[`sockets.acl_fallback`](#check-sockets-acl_fallback) instead. Skipped until
the platform is deployed.

## `sockets.agent_view`: the agent sees beyond its allowlist {#check-sockets-agent_view}

Doctor walks the running `untrusted-agent` service's file system through
`/proc/<pid>/root`, which resolves paths in the agent's own mount namespace,
and lists every socket it finds. The agent may see only its dedicated sockets,
the agent telemetry socket and sockets in its own runtime and state
directories (`agent_view` in `hardening` of
`/etc/pinka/platform/rendered.json`). Doctor also lists what the agent sees
of the release: only its own package and its own environment
(`release_paths`); a manifest, another package, migrations or the shared
`.venv` in that list fail the check too. Anything else means its allowlist leaks:
run bootstrap with `--tags platform` and restart the platform
(`sudo pinka stop && sudo pinka start`); if the socket is still visible,
report it as a bug, because the agent must never reach it. Skipped while no
agent runs.

## `sockets.acl_fallback`: a platform socket fell back to mode 0666 {#check-sockets-acl_fallback}

A platform socket that researchers or admins may use gets ACL entries for
their groups (`pinka`, `pinka-admin`) when its unit starts. Where `/run` has
no ACL support, the helper makes the socket 0666 instead, records it in
`socket_acl_fallback` of `/etc/pinka/platform/rendered.json`, and the
platform's peer-credential check alone separates researchers, admins and
services. Doctor warns about each such socket, recorded or found at mode
0666. Use a kernel whose tmpfs supports POSIX ACLs (`CONFIG_TMPFS_POSIX_ACL`),
then restart the platform:

<!-- qa:skip reason="restarts the lab on the lab host" -->
```bash
sudo pinka stop && sudo pinka start
```

At the next start the helper sets the ACL entries and removes the socket
from the record. Skipped until the platform is deployed, or when no socket
has researchers or admins among its clients.

## `telemetry.isolation`: the telemetry guard, the query link or a telemetry socket is wrong {#check-telemetry-isolation}

Only infra's own clients (`pinka_telemetry_clients`: root, the collector,
Prometheus, Loki, Tempo and the query proxy) reach the telemetry stores
directly, and only root and Grafana (`pinka_query_port_clients`) the query
proxy's loopback port; everyone else queries through the query proxy and
sends to the collector. Doctor checks that the nftables table
`inet pinka_telemetry_guard` is loaded, that its sets `telemetry_clients`
and `query_port_clients` admit exactly the UIDs of those accounts and that
each set's rule covers its ports; that `/run/pinka/query.sock` is a
link to `query/query.sock`, whose directory `/run/pinka/query` is
`pinka-query-proxy:pinka-query` 0750; that `/run/pinka/query/query.sock` is
0660 with group `pinka-query`; and that the agent OTLP socket exists. Load
the guard and recreate the sockets:

<!-- qa:skip reason="changes the firewall of the lab host" -->
```bash
sudo ./bootstrap/bootstrap.sh --machine <machine> --tags firewall,observability
```

`<machine>` is the name of this host's host_vars file.
`systemctl status pinka-telemetry-guard.service pinka-otlp-agent.socket` and
`docker logs pinka-query-proxy` show why one of them is not running. See
[How telemetry flows through the lab](../explanation/telemetry.md).

## `postgres.roles`: database roles or settings are wrong {#check-postgres-roles}

A database role is missing, the reader or Grafana role can use the ground
truth schema `gt`, or a durability setting is off. Run bootstrap with
`--tags postgres`; it recreates roles and revokes. Never turn off `fsync`
or `synchronous_commit`.

## `opa.authz`: OPA accepts writes or does not answer {#check-opa-authz}

OPA must answer `/health` and reject policy and data writes (resolution C6).
Run bootstrap with `--tags opa`, which installs the authorization policy and
restarts OPA.

## `telemetry.roundtrip`: the telemetry probe did not arrive {#check-telemetry-roundtrip}

Doctor sent a log record, a span and a metric to the collector and at least
one store did not show it in time. Read `journalctl -u pinka-observability.service -b`
and `sudo docker logs pinka-otel-gateway`; check that Loki, Tempo and
Prometheus run (`services.containers`). A just-started stack can need a
minute; check again before acting.

## `time.sync`: the clock is not synchronized {#check-time-sync}

The clock is not NTP-synchronized or its offset is too large. Check
`timedatectl status` and the time daemon (systemd-timesyncd or chrony). On
WSL the clock often jumps after Windows resumes from sleep; run
`wsl --shutdown` on Windows and start the distribution again.

## `backup.recent`: backups are missing or old {#check-backup-recent}

No backup repository is configured, the last successful backup is older than
`doctor_backup_max_age_hours`, or the repository does not answer. See
[How to back up the lab](backup-and-restore.md); the backup log is in
`journalctl -u pinka-backup.service`.

## `backup.platform_state`: a platform state directory is not backed up {#check-backup-platform_state}

The platform's manifest declares state directories for its services, and
lists in `backup.paths` those that backups include. Doctor names every
state directory that `backup.paths` leaves out. If its data matter, add it
to `backup.paths` in the platform's manifest and deploy the release; if not
(a cache, for example), the warning stays as a reminder.

## `lab.window`: a maintenance window is recorded {#check-lab-window}

On production, `/etc/pinka/maintenance-window.json` exists: a staging lab may
be using this machine's hardware, and production stays stopped (also after the
window's end) until an admin runs `sudo pinka window close` and then
`sudo pinka start`. On staging with `staging_shared_hardware: true`, the check
fails when the recorded window is not open now, and notes when none is
recorded: staging starts only inside an open window. See
[How to run a QA maintenance window on staging](staging-window.md#staging-on-productions-hardware).

## `lab.health_gate`: the startup health gate did not pass {#check-lab-health_gate}

The health gate has not run since boot or one of its checks failed; the
failing checks are named. Read `journalctl -u pinka-health-gate.service -b`,
fix the cause, then `sudo pinka start`. See
[How the lab comes up](../explanation/lab-session.md).

## `lab.session`: this boot has no complete session record {#check-lab-session}

The session record of this boot is missing or was written without some
fields (its `errors` say why, for example the fingerprint could not be
computed). Fix the cause, then write the record again:

<!-- qa:skip reason="rewrites this boot's session record" -->
```bash
sudo systemctl restart pinka-session-start.service
```

## `lab.rolling_drift`: the system changed during the session {#check-lab-rolling_drift}

On a rolling release the environment fingerprint differs from the one
recorded at session start, usually because packages were updated. Results
before and after the change are not comparable for latency and resources.
Update only with [`pinka update-host`](update-host.md), which records the
change, and start a new session by restarting the lab.

## `resources.cpusets`: lab services are not on their CPUs {#check-resources-cpusets}

`cpuset_services` or `cpuset_targets` (host_vars) names CPUs that this host
does not have, `pinka-services.slice` runs on other CPUs than
`cpuset_services`, or the two threads of one core are in different sets. On WSL the number of CPUs comes from `processors=` in
`.wslconfig`. Set both lists to CPUs the host has (they must not overlap),
run bootstrap, then restart the lab so that the services and containers start
in the slice again:

<!-- qa:skip reason="restarts the lab" -->
```bash
sudo pinka stop
sudo pinka start
```

"No lab service is running" means the lab is stopped; start it first.

"SMT siblings of one core are split" names the cores whose two threads are
in different sets: targets on one thread share the core with lab services
on the other. Move both threads of each named core into the same set (the
pairs are in `/sys/devices/system/cpu/cpu<n>/topology/thread_siblings_list`),
run bootstrap and restart the lab as above. See
[How benchmark targets are isolated](../explanation/target-isolation.md#cpu-sets).

## `wsl.config`: WSL settings differ from the expectation {#check-wsl-config}

`/etc/wsl.conf` has interop or automount enabled or systemd disabled, or the
memory, CPUs or `/dev/kvm` differ from host_vars `expected`. Bootstrap writes
`wsl.conf`; memory, CPUs and nested virtualization come from `.wslconfig` on
Windows. Copy the recommended file (`pinka wsl-helpers` shows where it
is), then run `wsl --shutdown` on Windows. See [WSL2 hosts](../providers/wsl2.md).

## `smoke.<blueprint>`: a throwaway target failed {#check-smoke}

With `--smoke`, doctor launches the newest golden image of every blueprint
(an alias that is not golden is left out; see
[`images.golden`](#check-images-golden)). A failure names the image and the
problem: systemd degraded or a service inactive (inspect the image with
[How to build golden images](build-golden-images.md)), no log line in Loki
(the image's telemetry agent or the proxy device), the internet or the lab
host reachable from the target (the run ACL `pinka-run-default` and the
firewall; run bootstrap with `--tags incus,firewall`). `<blueprint>` is the
blueprint's name.

## `selinux.avc`: SELinux denied something during the smoke test {#check-selinux-avc}

On an SELinux host, the last check of `--smoke` reads the audit log for AVC
denials (`AVC` and `USER_AVC` records) since the first throwaway target was
started. Every denial in that window counts, whichever process it names,
and a permissive one too (it is what enforcing mode would block).
The detail names each kind of denial: the denied subject's context type
(with its process for a kernel record), the denied permissions, the
object's class and type, and for a userspace record the object manager that
checked it (such as systemd). Non-printable characters from a record or
from `ausearch` are shown escaped, and long values and lines are cut. The
contexts and the class are the record's own, except in a userspace record
whose long command line pushed them out (the record holds 1024 bytes): the
detail then shows `?` or what that command line held, so read the record
itself (step 1).

1. Read the denials of the test window in full, as the check reads them:

    <!-- qa:skip reason="the start time comes from the doctor output" -->
    ```bash
    sudo env LC_ALL=C TZ=UTC ausearch -m AVC,USER_AVC -ts <MM/DD/YY> <HH:MM:SS> -i
    ```

    `<MM/DD/YY> <HH:MM:SS>` is the start the detail names, in UTC: for
    `since 2026-01-01T12:00:00Z`, `-ts 01/01/26 12:00:00`.

2. A denial on a path below the research space usually means a file that
   lost its label: run `sudo restorecon -R -v /srv/pinka` and run
   `sudo pinka doctor --smoke` again. Any other denial of a lab component
   is a defect of the lab's SELinux setup; report it with the `ausearch`
   output. A denial of a process that is not the lab's (it ran on the host
   during the test) fails the check too; run the smoke test again when the
   host is quiet.

Never set SELinux to permissive or disabled to make the check pass. The
check also fails when `auditd` is not active (start it with
`sudo systemctl enable --now auditd`), when `ausearch` is missing (it comes
with the package `audit`, `auditd` on Debian and Ubuntu), fails or prints a
warning or an error (such as a log it cannot open, which the detail names),
and when its output cannot be read. It is skipped on a host without SELinux
and when no throwaway target was started.

## Verify the fix

1. Run doctor again:

    <!-- qa:run env=E2 -->
    ```bash
    sudo pinka doctor
    ```

    The check now shows `ok` (or `skip` where it does not apply). Doctor exits
    with 0, or 1 if only warnings remain.
