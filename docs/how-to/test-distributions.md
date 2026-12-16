---
title: How to test the distributions
type: how-to
audience: [developer]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Run the full distribution tests in disposable Incus VMs, record their results in the support matrix, and run the CI fast lane locally.
---

# How to test the distributions

`make test-distros` proves that the lab installs on every `supported` and
`tested` distribution: for each target in `tests/distros/targets.yml` it
launches a disposable Incus VM, bootstraps the lab from the CI answers file,
runs bootstrap a second time (it must change nothing), backs up once and runs
`pinka doctor --smoke`. On the ufw and firewalld lanes it then checks the
access that existed before the install
([The access stage](#the-access-stage)). Then it deploys the reference platform `refplat`
(`tests/reference-platform/`) in the VM and tests it as described in
[What the reference platform stages check](#what-the-reference-platform-stages-check).
Last, it uninstalls the lab and compares the host with a snapshot taken
before the install ([The uninstall lane](#the-uninstall-lane)).
The CI fast lane runs instead, in a container per family: `make
check-mode`, a required lane on every push that changes more than docs or
records, checks the provider-agnostic roles in check mode, and `make
check-mode-extended`, a separate non-blocking workflow that runs weekly, on
demand and on pushes that change what it checks, checks the whole
provisioning play with the reference platform enabled.

!!! note "Prerequisites"
    - A developer machine with Incus and VM support (KVM), or a lab host whose
      lab is stopped (`sudo pinka stop`); the harness refuses to run while
      `pinka-lab.target` is active. The tests run one VM at a time, and each
      VM gets what preflight computes for what it installs
      (`tests/distros/targets.yml`): 8 vCPUs, 10 GiB of memory (preflight
      compares the guest's `MemTotal`, which the kernel's reservations keep
      below the assigned size, with the required 8 GiB) and a 130 GiB root
      disk (the 87.2 GiB the install needs, the 50 GiB a loop pool's file
      leaves beside it among them, the system's own 20 GiB and the growth of
      a run).
      The machine needs those 8 threads and 10 GiB besides its own, and an
      Incus storage pool that allocates disks thinly (`dir`, `btrfs`, `zfs`
      or LVM thin), so a VM takes only the space it writes.
    - A checkout of the repository with the development tools (`make setup`).
    - An ephemeral, pre-approved, reusable auth key of the tailnet for
      tests, tagged `tag:pinka-qa`: the test VMs are staging labs and join
      it, and the `access` stage joins a second node with it. The tailnet
      policy lets `tag:pinka-qa` reach `tag:pinka-qa:22`, `:8080` and
      `:8081`, and makes `tag:pinka-qa` an owner of `tag:pinka-qa-owner`,
      the own tag of the node the `ubuntu-24.04-preexisting` target logs in
      before pinka.

## Run the distribution tests

1. Commit what you want to test. The VMs get a clone of `HEAD`; uncommitted
   changes are not tested.

2. Export the auth key and run one target, or all of them without
   `TEST_DISTROS_ARGS`:

    <!-- qa:skip reason="launches VMs and joins a tailnet" -->
    ```bash
    export PINKA_TEST_TAILSCALE_AUTHKEY=<auth-key>
    make test-distros TEST_DISTROS_ARGS="--target debian-13"
    ```

    `<auth-key>` is the ephemeral key of the test tailnet. A full run takes
    two to three hours per target. A target runs only on the VM host
    architectures its `arches` names ([The image aliases](#the-image-aliases));
    any other selected target is reported as not run, and the run does not
    pass. Each VM is deleted when its test passes and
    kept for inspection when it fails (`--keep never|failed|always`); a kept
    VM is stopped, so that the next target's VM is the only one running
    (`incus start` it to inspect it, or pass `--keep-running`); logs,
    the bootstrap state files and the host profile are in
    `build/test-distros/<UTC time>/<target>/`.

3. List the targets and their last results:

    <!-- qa:run env=E0 -->
    ```bash
    PYTHONPATH=tools/test-distros:tools/platform:tools/lockcheck:preflight .venv/bin/python -m pinka_test_distros list
    ```

## The image aliases

Each target names its image by an alias of the `images` remote
(`images.linuxcontainers.org`), and its `arches` the VM host architectures
for which the remote has a VM image under that alias. `image_aliases` at the
top of `tests/distros/targets.yml` records when and where they were
verified. Check them against the remote's index again before a run:

<!-- qa:skip reason="reads the image remote's index over the network" -->
```bash
make test-distros-images
```

It lists every target whose `arches` differ from the index and fails; then
update `arches` and `image_aliases` to what the index has now. A release the
remote no longer publishes has `arches: []` and is never run. Without
`image_aliases`, or with a `verify` note, the harness runs only with
`--accept-unverified-images`.

## Run on an aarch64 host

aarch64 is an experimental architecture in the support matrix, so on an
aarch64 VM host every target is on the experimental tier, and bootstrap
stops without the operator's consent. The harness refuses such a run unless
you consent for those targets:

<!-- qa:skip reason="launches VMs and joins a tailnet" -->
```bash
make test-distros TEST_DISTROS_ARGS="--target debian-13 --accept-experimental"
```

Every bootstrap of those targets then runs with `--accept-experimental`
(the uninstall takes none), and their results record the architecture, the tier and the consent
(`arch`, `tier`, `accept_experimental`). Only x86_64 runs count for the
support matrix and the *Last test results* table; aarch64 runs are kept in
`tests/distros/results.yml` but not counted. The remote has aarch64 VM
images only for some releases (`arches`); the others are not run.

## The access stage

On the ufw and firewalld lanes, `prepare` starts two services of the
machine's owner before the install (`example-web-8080` and
`example-web-8081`, listening on every address) and admits both ports in
the owner's firewall (`ufw allow`, or `firewall-cmd --permanent
--add-port`); every bootstrap of the lane runs with
`remote_access.close_listeners: [tcp/8080]`, so the host is shared and
tcp/8080 is closed with consent. After `smoke`, the `access` stage checks,
once after the install and again after reloading the owner's firewall
(`ufw reload` or `firewall-cmd --reload`):

- the table `inet pinka_access_guard` is in place and drops tcp/8080;
- the harness host reaches tcp/8081 on the VM's address and not tcp/8080;
- over the tailnet, from a second Tailscale node inside the VM (a
  userspace `tailscaled`, unit `pinka-test-tailnet-client`, joined with the
  same auth key, so its connections arrive on the VM's `tailscale0`): SSH
  as the test researcher with its key works (through `tailscale nc`),
  tcp/8081 answers and tcp/8080 does not (HTTP through the node's SOCKS5
  proxy); the node logs out again.

On `ubuntu-24.04-preexisting` the stage checks the components that
existed before pinka ([The uninstall lane](#the-uninstall-lane)); on the
other nftables lanes it has nothing to do and passes.

## The uninstall lane

Every target runs the uninstall lane around the rest of its test:

- `snapshot`, after `prepare`: the VM reboots, and the harness records the
  host as it is before the install (`snapshot-before.txt`): the installed
  packages and their versions, holds, repositories and keys, accounts and
  groups, enabled and masked units, `nft list ruleset`, the listening
  ports, the files below pinka's paths, the settings pinka changes (its
  kernel settings, the time zone, `sshd_config`, `daemon.json`), Tailscale's
  state and preferences, and Docker's containers, networks and volumes.
- `uninstall`, after `restore`: the harness removes its own inference
  stand-in, then runs `bootstrap.sh --uninstall --non-interactive
  --confirm-machine <vm>`, which backs up first and must exit 0 (its report
  is kept as `uninstall-report.json`); a second run must find nothing of
  pinka's left. After another reboot the same snapshot
  (`snapshot-after.txt`) must equal the first, apart from what uninstall
  keeps on purpose: the lab's data below `/srv/pinka`, the logs below
  `/var/log/pinka-bootstrap` and `/var/log/pinka-uninstall`, the accounts
  and groups uninstall kept with the data and noted in
  `/var/lib/pinka/kept-accounts.json` (with the noted UID or GID, an account
  with the lock's shell), that note and `/var/lib/pinka`, which holds it,
  what uninstall copied to `/var/lib/pinka-kept`, on Debian's family the
  configuration files of packages removed without purging, system accounts
  and groups that packages created, and newer versions of packages that
  were there before (uninstall never downgrades); each is listed in
  [How to uninstall pinka](uninstall.md), and the harness's tests keep the
  two in step.
  `uninstall-differences.txt` lists every difference, each kept one with
  its reason; any other fails the stage.
  Before the snapshot, every noted account must be locked (its password
  locked, the lock's shell, expired), the lab root root:root 0700 without
  ACL entries, and PostgreSQL's kept account must read nothing below it
  ("Permission denied"); the note is kept as `kept-accounts.json`.

The target `ubuntu-24.04-preexisting` is the lane's variant. Before pinka,
`prepare` sets up what a machine's owner would have had: Docker Engine from
Ubuntu (`docker.io`, with `docker-compose-v2` and `docker-buildx`, which
preflight requires of an existing Docker) running a workload container (`example-workload`, the
lock's `refplat_job` image by digest, publishing tcp/8090), and Tailscale
from Tailscale's repository at the lock's version, its key checked against
the lock's fingerprint, logged in with the test tailnet's key as
`<vm>-owner` with the tags `tag:pinka-qa` and `tag:pinka-qa-owner`. The
`snapshot` stage, the `access` stage (after the install) and the
`uninstall` stage each check that the node's identity, state and
preferences are unchanged, that the Docker packages, `containerd`, `runc`
and `tailscale` keep their versions, and that the workload answers on tcp/8090
in the VM and from the harness host and reaches `pkgs.tailscale.com:443`.

## What the reference platform stages check

After `smoke`, each VM runs these stages in order; a failed stage ends the
test and the rest count as skipped. The VMs have no GPU, so the training
stages use the CPU-only job `tunecpu`; serving an adapter with vLLM is left
to GPU hosts.

| Stage | What it does | Passes when |
| --- | --- | --- |
| `platform` | While nothing serves on the vLLM port (the VMs have no GPU), installs a stand-in for the inference API there: an enabled root unit (`pinka-test-inference-standin`) that answers `/health` and `/v1/models` like vLLM, so the health gate passes for a platform that requires `inference`, and that outlives the reboot of `resume`; the inference guard decides who reaches it, as it does for vLLM. Then runs bootstrap with the CI answers plus `refplat` and its content package `cases` from the VM's clone at the tested commit (`file:///root/pinka`) and `mode: modify`: the installer inspects the release and generates the passwords of its database roles and its `api-token` secret into the vault, as for any lab (the answers of each stage are kept as `<stage>-answers.yml` in the results) | `refplat` is the active platform, `refplat status` reaches its database, `pinka doctor --smoke` exits 0, and `refplat infer` returns the stand-in's model list through the broker (`inference-broker`): the inference API answers the broker |
| `isolation` | Reads the probe report of the agent (`untrusted-agent`), then runs the probe as a transient unit for each loopback-capable profile, with that profile's rendered hardening and groups: as the controller's and the broker's own accounts, and as a temporary account from the platform UID range for the profiles `refplat` has no service of | the engines' sockets exist on the VM; the agent reached nothing, Docker's and Incus's sockets and the GPU device nodes included; no profile reached Prometheus, Loki or Tempo directly, Docker's or Incus's socket, or a GPU device node; the query proxy answered exactly the profiles that query; the inference API answered only the controller and the broker, and the GPU arbiter's and the run-network helper's sockets only the controller |
| `sandbox` | Copies the base image of the golden images (`incus_base_images` in `versions.lock.yml`, by fingerprint for the VM's architecture) unless the image store has it (the image server keeps only its newest builds: renew the pins with `make lock-pins` when a pinned build has left it, as `make lock-check` warns), has the run-network helper create two run networks, launches a target container on each in `bench` with the `target-container` profile, starts a listener in each and waits until it accepts (`guest.py sandbox`). A run network has no NAT, so nothing outside the VM could answer a target: a table of the check's own (`inet pinka_test_sandbox`) counts what the VM forwards from each run network, by the interface it came in on, before every forward filter (where the targets' probes must show) and after every forward filter. From the VM itself it then tries every address outside the run networks (the controls): each bridge's SSH port, the VM's own address (SSH), its LAN gateway (DNS port), its tailnet address (SSH) and `images.linuxcontainers.org` (HTTPS). Then each target, as root, runs the in-target probe (`target_probe.py`): DNS on its own bridge, its own listener, the other target's listener, the SSH port of its bridge and the same addresses and ports outside, and whether `/dev/incus`, Docker's or Incus's socket or a GPU or accelerator device node exists in it. Everything it created is removed again, also after a failure: the targets, the networks it asked the helper for (through the helper), the table and a copied image | every step and control succeeded; each target reached DNS on its own bridge and its own listener and nothing else it tried, and saw none of those paths; the counters saw each run network's packets before the forward filters and none after them; nothing was left behind. The VMs have no GPU, so the GPU check shows something only on a GPU host; VM targets, the telemetry endpoint, nesting and the platform's limits are checked by hand |
| `images` | For every set of projects a profile's Incus certificate is restricted to, and each project of it (`bench`, and `bench` and `build` for the controller), trusts a client certificate restricted the same way and tries the image store those projects share with the incus CLI (`guest.py image-store`): root imports a stand-in of a golden image with the alias `pinka-test-store/1.0.0` into the default project; the client imports an image of its own with an alias, creates another alias of the stand-in, sends a new image request that names the stand-in's fingerprint with a property of its own, and tries to create the stand-in's alias again, to point it at its own image (PUT and PATCH), to delete or rename it, to delete its own alias, to change a property of the stand-in through the image's API and to delete either image. Everything it created is removed again, each removal on its own; every incus call has 30 seconds. Then, as root, it launches an instance in `build` with only the `build-offline` profile (`guest.py build-offline`), from the golden images' pinned base image as the `sandbox` stage does, reads the devices Incus expanded for it and lists `/sys/class/net` inside it, and removes the instance and a copied image again | the client could import its image and create both aliases, which are in the default project's store; the new image request rewrote the stand-in's record (the property is set) and then failed with `Alias already exists`, as Incus 6.0.7 answers a request for an image that has aliases; every other attempt failed with `User does not have permission for project "default"` (creating an alias that exists, with `already exists`), the stand-in kept its aliases and description, every removal and listing succeeded and nothing was left behind. The texts are those of the pinned Incus 6.0.7; `images.json` names each server's version and the error of a run that gave no report. The images role and doctor's `images.golden` rely on this ([How golden images are built](../explanation/golden-images.md#exports)). The `build-offline` instance started, its only device is its root disk and its only interface `lo` (`build-offline.json`), as a platform's derived image build without a network needs |
| `training` | `refplat dataset`, then `refplat train --job tunecpu --wait` and `refplat lineage` | the run succeeded and its lineage names the registered adapter |
| `resume` | Starts a slow run, waits for its third checkpoint and reboots the VM | the arbiter suspended the run at the shutdown, resumed it at boot, and the run succeeded |
| `redeploy` | Runs bootstrap again with the same release | it changes nothing |
| `replace` | Makes a copy of the release renamed `refplatb` in a repository of its own in the VM and deploys it from the answers with `--replace-platform refplat` | `refplatb` is active, its controller answers, and its agent's probe reached nothing |
| `restore` | `refplat dataset`, `pinka backup now`, removes a controller record, and runs bootstrap with the answers in `mode: restore` with `restore.snapshot: latest` (and `refplatb`) | the record is back, the platform answers, and `pinka doctor --smoke` exits 0 |

Besides the logs, a test's directory holds the probe reports of every
profile (`isolation.json`), the sandbox report or its error
(`sandbox.json`), the image store reports (`images.json`), the offline
build report (`build-offline.json`), the arbiter's
transition log after the reboot (`transitions.jsonl`) and the active
platform after each deployment (`*-active.json`). The per-profile
expectations come from the profile flags in `contract/profiles.yml`
([Platform privilege profiles](../reference/platform-profiles.md)).

## Record the results

1. The harness adds the result of every target it ran to
   `tests/distros/results.yml`, after the earlier runs (no run is replaced):
   the date, the tested commit, the image fingerprint it used, the VM
   host's architecture, the target's tier there and whether the harness
   consented to it, and the result of every stage. The latest x86_64 run of
   each target counts. Regenerate the
   support matrix:

    <!-- qa:run env=E0 -->
    ```bash
    make generate
    ```

2. Commit `tests/distros/results.yml` together with what `make generate`
   changed: `docs/support-matrix.md`, and `preflight/support-matrix.json` and
   `README.md` when a pending verification changes. A result counts for 90
   days; the *Last test results* table shows the date until which it is
   valid. A release marked `pending_verification` in the support matrix
   (Ubuntu 26.04) is shown as "pending verification" unless the latest run
   of every target of the release passed every stage: a passing run clears
   it, a later failing run brings it back. The environment `vm` is shown so
   unless the latest x86_64 run of any target on a supported release passed
   every stage, since every test VM is one. Pending verification does not
   expire with the 90 days; only a later run changes it.

3. A result that clears or brings back a pending verification changes what
   preflight reports on that release or in a VM. In the same commit,
   update the expectations of the fixtures it concerns
   (`pending_verification_reasons` and the note, in
   `preflight/tests/fixture_defs.py`), their snapshots
   (`PINKA_UPDATE_SNAPSHOTS=1`, then review the diff), the installer's
   screen snapshots that show it, and the tests that
   name the state (`tools/gen/tests/test_gen.py`,
   `installer/tests/test_tui_flows.py`).

The environments `baremetal` and `wsl2` are verified on real machines
([How to record a full-install test on a real machine](record-real-machine-results.md)).

## Run the CI fast lane locally

The fast lane needs Docker and network access, and runs nothing on the host
itself: it builds a systemd container from a pinned base image of
`containers.ci_images` in `versions.lock.yml`, runs preflight inside it, and
runs a play with `--check` through Ansible's docker connection, the container
standing in for the host. It passes the variables bootstrap would pass (the
container counts as bare metal whose operator forced the installation, since
preflight classifies containers as unsupported), the example host variables
and the example vault with a local backup repository.

There are two runs, and CI has a job for each:

| Run | Play | Skips | In CI |
| --- | --- | --- | --- |
| `make check-mode` | `ansible/check-mode.yml`: the provider-agnostic roles `base`, `users_groups`, `ssh` and `layout` | none | required, blocking |
| `make check-mode-extended` | `ansible/site.yml`, the whole provisioning play, with the reference platform enabled as in the VMs | components whose sources are not verified yet | separate, non-blocking |

1. Run the required check:

    <!-- qa:skip reason="needs Docker" -->
    ```bash
    make check-mode CI_IMAGE=<image-key>
    ```

    `<image-key>` is a key under `containers.ci_images`, for example
    `debian_13` or `fedora_44`.

2. Run the extended check of the whole play:

    <!-- qa:skip reason="needs Docker" -->
    ```bash
    make check-mode-extended CI_IMAGE=<image-key>
    ```

    `<image-key>` is the same key as in item 1. Roles whose component source or package pins are not verified yet for the
    container's release are skipped by their tag, because the play refuses
    them. The run ends with a summary that lists every skipped component as
    *SKIPPED, not tested*, with the reason; a skipped component is never
    counted as passing. In CI the summary appears on the job's page. A skip
    disappears by itself once the component's sources are verified (see
    [How to update pinned versions](update-versions.md)).

    Components installed from vendor repositories (Docker, Incus, Tailscale,
    the NVIDIA Container Toolkit) are checked up to their repository: check
    mode downloads and verifies the repository key but cannot resolve
    packages from a repository it did not really add, so these roles end
    there in check mode. The reference platform is enabled with placeholder
    secrets: the platform role installs the deployment tool and sets up the
    sources; fetching, building and deploying the release need a real host
    and are tested by `make test-distros`.

The container is removed afterwards; the variables, the inventory, the
container's host profile and the extended run's summary stay in
`build/check-mode/`.

## Verify the tests

The harness's own tests run without Incus or Docker, against fake
command-line tools:

<!-- qa:run env=E0 -->
```bash
.venv/bin/pytest tools/test-distros
```

They check, among other things, that every `supported` and `tested` release
of the support matrix has a target and that every family has a CI image.
