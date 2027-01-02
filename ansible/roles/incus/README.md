# incus

Incus for benchmark targets and personal sandboxes:

- **Install:** the LTS line (6.0) from the source of
  `ansible/component-sources.yml` (Zabbly's repository on Debian and Ubuntu,
  the distribution or EPEL/COPR/OBS elsewhere; community repositories need
  `--allow-community-repos`), pinned and held. Source and channel (`lts` or
  `non_lts`) are written to `/etc/pinka/incus-source.json` for the
  fingerprint.
- **Ownership:** an Incus that someone else configured is only touched with
  `--adopt-incus`; `/etc/pinka/managed-incus` marks a Pokus Infrastructure (pinka) installation.
- **Settings:** the server's `core.https_address`, and on an Incus pinka
  installed the default project's own `images.auto_update_interval: 0` (no
  image of the default project, whose store holds the golden images, updates
  itself: pinned images never need it, and the periodic update would move
  the aliases of a copy a client of the shared image store downloaded; the
  server's interval, and with it the researchers' own projects, stays as it
  is). Pinka's own Incus is told apart as uninstall tells it (`incus_own`:
  the install record names it as pinka's, or this run installs it; a legacy
  record decides nothing). Any other Incus keeps its own interval; doctor's
  `incus.auto_update` warns when the interval in force for the default
  project is above 0. Every run
  sets them back when they differ. The install record notes each with its
  value before (first value wins; `incus:config:<key>` for the server,
  `incus:project:default:<key>` for the project): on an adopted Incus in
  `record.yml`, on pinka's own in `record_settings.yml`; uninstall sets them
  back on both (on pinka's own also `core.https_address`, unset before
  pinka).
- **Whose the pool and the projects are:** a target can read the names of the
  pool and of the projects, so `pool0`, `main` and `build` say nothing of
  pinka. The install record names each before it is created; one of these the
  record does not name stops the role before Incus changes (`owners.yml`), as
  preflight does before the play.
- **Storage:** one LVM thin pool `pool0` (ADR-0017), on a loop file
  (`incus_pool_size`, preallocated and watched by doctor; on btrfs created
  with No_COW from its directory) or a dedicated
  device, with a 1 GiB metadata volume and the image volume size
  `incus_pool_volume_size` (`volume.size`, the one setting kept on an existing
  pool). `main` and `build` have `limits.disk` and block snapshots; the
  personal projects' `limits.disk` (20 GiB) counts in the pool's size. A device
  is formatted only after these checks: the confirmation
  variable repeats the device, nothing is mounted, no signature
  (`wipefs --no-act`, `lsblk`) unless `incus_pool_device_force_wipe`, and an
  interactive confirmation after showing model, size and serial.
- **Networks:** no default `incusbr0`. `pinka-build0` (NAT) for image builds;
  one NAT bridge `incusbr-<uid>` per researcher. Run networks `r-<short>` are
  created by the platform; the ACL `pinka-run-default` has no rules, so
  everything that leaves a run bridge (to the host, to other run networks, to
  the outside) is rejected except Incus's DHCP and DNS.
- **Projects:** `main` (restricted; nesting and proxy devices
  allowed, snapshots blocked; VMs only with `vm_targets`; its memory, disk and
  `limits.processes` from `incus_concurrent_targets`, each target with a
  probe client), `build`
  (restricted to `pinka-build0`), and `user-<uid>` per researcher with the
  restrictions incus-user would set, resource limits and no GPU. Pokus Infrastructure creates
  the personal projects in advance because incus-user sets no limits and
  points its profile at a pool named `default`.
- **Profiles:** `target-container`, `target-vm` (with `vm_targets`),
  `probe-client` in `main`, `build` and `build-offline` in `build`, and the
  `default` profile of each personal project. Target profiles set
  `security.guestapi=false`. `target-container` and `probe-client` set
  `limits.processes` (4096 and 1024 by default); `target-vm` carries
  `target-container`'s, which a VM's kernel never sees, because Incus 6.8
  counts VMs in `main`'s `limits.processes`. `build-offline` is `build`
  without a network device, for builds without a network.
- **API and trust:** HTTPS on `127.0.0.1:8443`; one restricted client
  certificate per platform service whose profile has Incus access, generated
  on the host from the active platform's rendering (`controller` for
  `main` and `build`, `sandbox-operator` and `restricted-operator` for
  `main`), in `/etc/pinka/incus/<platform>-<service>/` (0600, owned by the
  service's account, with the server certificate); a metrics-only
  certificate in `/etc/pinka/incus/metrics/`. The platform role issues the
  certificates (`tasks_from: certificates`) once the accounts exist;
  `rotate.yml` replaces them (`tasks_from: rotate_certificates`) and removes
  every other trust entry under their names.
- **Run-network helper:** `pinka-run-network.socket`
  (`/run/pinka/run-network.sock`, 0600, owned by the active platform's
  controller account, root without a platform) starts one root helper per
  connection (`pinka-run-network@.service`, no network, only `AF_UNIX`, no
  capabilities). It checks the peer's UID, accepts exactly
  `create r-<12 letters or digits>` and `delete r-<...>`, creates the bridge
  in the `default` project with fixed settings (`ipv4.address=auto`,
  `ipv4.nat=false`, `ipv6.address=none`, `security.acls=pinka-run-default`,
  nothing else, so no uplink). It answers that a network exists only when
  its log shows it created that network and has not deleted it since, and
  the network has exactly these four settings (Incus replaces `auto` with
  the subnet it chose and, with all four set, adds none); any other network
  of that name is refused, and so is every creation while the log is not
  UTF-8. Only a creation makes a network the helper's. The request is read
  first; then one request at a time holds the log locked, from reading it
  to writing its entry. A deletion is written to the log (`deleting`,
  synced) before Incus is asked to delete, so a deletion is never missing
  from it; a last line a crash left unfinished is ended before the next
  entry. The ACL's name is fixed, not a setting. Every operation, every
  refusal included, goes to `/var/lib/pinka/run-networks/operations.jsonl`
  (0600) and the journal (only the journal when the log cannot be written:
  the answer is then an error, even when Incus already made the change).
  Doctor's `incus.networks` counts a run network by the same rules.
- **Events:** `pinka-incus-events.service` runs
  `incus monitor --all-projects --type=lifecycle --type=logging --format=json`
  into the journal with the identifier `pinka-incus-events` (blank lines
  between events).
- **Access:** researchers join the `incus` group (incus-user socket); nobody
  is added to `incus-admin`, and service accounts use TLS only.

A new installation is initialized once from `incus/preseed.yaml.j2`; every
run then converges the same objects with the role's module
`pinka_incus_object` (create or update through `incus query`; it never
deletes), the projects before their profiles. A project that gets
`limits.processes` for the first time (`main` on a lab installed before it
had one) gets its profiles' process limit first: Incus refuses the project's
limit while a container there has none (on Incus 6.8 a VM too). The run
still stops with Incus's error when a container in `main` (on Incus 6.8 a VM
too) has no process limit from those profiles or its own, or when the
instances there add up to more than the new limit. The
rendered preseed is kept in `/etc/pinka/incus/preseed.yaml`.

## Variables

See `meta/argument_specs.yml`; group names and paths per family are in
`vars/<family>.yml`.

## Feature flags

`vm_targets` (VM limits and the `target-vm` profile).

## Idempotency

The module compares only the fields Pokus Infrastructure manages; the pool and the networks
are created once and never rewritten (their addresses are chosen by Incus);
certificates are issued once and trusted by fingerprint.

## Check mode

Check mode verifies the source and the repository key, but cannot resolve
packages from a repository it did not really add. While Incus is not
installed (`incus` is missing when the play starts), the role ends after
its repository step in check mode.
