---
title: How to troubleshoot a bootstrap run
type: how-to
audience: [operator]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Find out why bootstrap stopped, by exit code, and what to do before running it again.
---

# How to troubleshoot a bootstrap run

`bootstrap.sh` always ends with an exit code from the
[exit code table](../reference/exit-codes.md#bootstrapsh). This page has one
section per code. Every stage of bootstrap is idempotent, so after you have
dealt with the cause you run the same command again and it resumes.

!!! note "Prerequisites"
    - A host on which `sudo ./bootstrap/bootstrap.sh` has run and stopped.
    - Root access on that host (`sudo`).
    - Your pokus-infrastructure checkout on that host.

## Find the exit code and the log

1. Read the last lines bootstrap printed. They name the exit code, its
   meaning, and the log file, for example:

    ```text title="Output"
    2026-10-05T09:12:44Z [ERROR] bootstrap ended with exit code 77: operator action required: ...
    2026-10-05T09:12:44Z [ERROR] see docs/how-to/troubleshoot.md and the log /var/log/pinka-bootstrap/20261005T091201Z.log
    ```

2. If the terminal output is gone, open the newest log. Logs are readable by
   root only:

    <!-- qa:run env=E2 -->
    ```bash
    sudo ls -t /var/log/pinka-bootstrap/
    sudo less "/var/log/pinka-bootstrap/<log-file>"
    ```

    `<log-file>` is the first name the `ls` command lists.

3. The state file records the exit code, the stage in which bootstrap stopped
   and, for a signal from the play, its message. Bootstrap does not write it
   in check mode (`--check`):

    <!-- qa:run env=E2 -->
    ```bash
    cat /etc/pinka/bootstrap-state.json
    ```

Then go to the section of that exit code.

## Exit code 0: success {#exit-code-0}

Bootstrap finished and `pinka doctor` reported no warnings. Nothing to do.

## Exit code 1: doctor warnings {#exit-code-1}

Provisioning finished; `pinka doctor` found warnings. Each warning in the
doctor summary comes with a remediation, and
[How to fix a failed doctor check](fix-doctor-checks.md) has a section per
check ID. Act on the ones that matter for your lab, then check again:

<!-- qa:run env=E2 -->
```bash
sudo pinka doctor
```

## Exit code 2: doctor failures {#exit-code-2}

Provisioning finished, but `pinka doctor` reports failed checks; bootstrap
also reports 2 if doctor itself ended unexpectedly, or if its report
(`/run/pinka/bootstrap/doctor-report.json`) is missing or does not agree with
its exit code; the log then says so, and `sudo pinka doctor` shows the checks
again. Fix each failed check as
its remediation and its section in
[How to fix a failed doctor check](fix-doctor-checks.md) say, then run
bootstrap again (see
[Verify the fix](#verify-the-fix)) so that the play can repair what it manages.

## Exit code 10: degraded {#exit-code-10}

Preflight found that optional features are unavailable, for example no usable
GPU or no KVM, or that the memory is below what your choices recommend, and
nobody consented to continue. Bootstrap printed each disabled feature with its
consequence for research, and the memory reason with its largest parts and
the choices that would fit.

- If the missing feature can be provided (a driver, nested virtualization),
  provide it and run bootstrap again. A GPU feature the lab is not meant to
  use can be switched off (`inference: "off"`, `training: "off"` or `cpu`):
  a host is not degraded for a feature its switch turns off.
- If a `vram:` reason says the node serves nothing (`inference: auto`), the
  serving profile or the default model does not fit the GPU's memory: use a
  smaller model or another serving profile to serve, or set
  `inference: "off"` to go on without consent.
- If memory is the reason, change a choice the message names (fewer
  `incus_concurrent_targets`, a lower `training_caps.memory_max`,
  `training: "off"`) in the machine's host_vars, or add memory
  ([Capacity planning](../explanation/capacity-planning.md)).
- If the lab is useful without it, run bootstrap again with
  `--accept-degraded`, or answer `y` when bootstrap asks. The consent is
  recorded in the host profile.

## Exit code 11: experimental {#exit-code-11}

The distribution or the CPU architecture is on the experimental tier (see the
[support matrix](../support-matrix.md)) and nobody consented. Install a
supported release, or run bootstrap again with `--accept-experimental` (or
answer `y` when it asks); the consent is recorded in the host profile.

## Exit code 20: unsupported {#exit-code-20}

A core requirement failed, or the operating system, architecture or
environment is unsupported, or a blocking conflict exists, or the memory or a
disk is below what your choices require, or the node must serve and cannot
(`inference: on`, or any `inference` node): no usable GPU, a GPU the support
matrix refuses for `gpu_inference` (its memory, compute capability or the
driver's CUDA version), or a serving profile or default model that does not
fit its memory. The reasons are
printed above the exit line and stored in `unsupported_reasons` of the host
profile. Fix the cause, for example by installing a supported distribution or
by running the lab in a VM on this machine. A memory reason lists the parts
and the choices that would fit; a disk reason lists, per mount point, the
items that do not fit, the largest first: shrink one (for example
`incus_pool_size`), choose a smaller model, or free space; the free space
kept beside a loop pool's file is never shrunk, so where it carries the
shortfall, free space there or put the pool on a dedicated device
([Capacity planning](../explanation/capacity-planning.md)). A `vram:` reason
names what does not fit the GPU, by how much, and the remedy: a GPU with
more memory or another serving profile, or a smaller model. An `inference:`
reason names the unmet condition and its fix (a driver that supports the
vLLM image's CUDA, a newer GPU, a GPU with more memory, or what makes a GPU
that is not usable usable: an NVIDIA GPU, the driver installed, loaded or
repaired by hand, consent to the MOK enrollment, another
`install_nvidia_driver`, or the driver on Windows under WSL). Either says
what else there is:
`inference: auto` or `off`, or another node role for an inference node. A plan bootstrap
cannot write (a template value, a model not pinned in `models.lock.yml`)
stops it with exit code 77 and the setting's name. Only if you accept running
outside the support matrix, run bootstrap again with `--force-unsupported`;
this is recorded in the host profile and in every environment fingerprint.

## Exit code 30: needs action {#exit-code-30}

An operator action is required before bootstrap can continue. Bootstrap
printed the exact remediation, for example:

- install `curl` (or `wget`), `tar` or `git` with the command it printed;
- enable systemd for a WSL distribution in `/etc/wsl.conf`, then restart the
  distribution as described for [exit code 75](#exit-code-75);
- remove a conflicting installation named in the preflight summary;
- `secure_boot_mok`: Secure Boot is on and no NVIDIA driver is installed.
  Consent to the MOK enrollment (`--accept-mok-enrollment`, the installer's
  Preflight screen, or `gpu.accept_mok_enrollment: true` in an answers file),
  install the driver yourself, or set `install_nvidia_driver: skip`; see
  [Bare-metal hosts](../providers/baremetal.md#secure-boot-and-reboots).
- `lab_port_in_use` or `vm_collector_address_conflict`: another program uses
  a lab port or the VM collector address. Stop it, or
  [move the lab's port or address](move-a-lab-port.md).
- `foreign_pool`: an Incus storage pool, an LVM volume group or a loop file
  on this host has the name of pinka's pool, `pool0`, and the install record
  does not name it as pinka's. If it is yours, free the name: move a pool's
  instances and volumes to another pool and delete it (Incus cannot rename
  one), or rename a volume group of your own (`vgrename`). If pinka created
  it and the install record was lost, put
  `/var/lib/pinka/install-record.json` back, or
  [uninstall](uninstall.md#uninstall-from-a-host-without-an-install-record)
  first.
- `foreign_project`: Incus has a project `main` or `build`, the names of
  pinka's own projects, and the install record does not name it as pinka's.
  If it is yours, move its instances, volumes and images to another project
  and delete it, or rename it while it holds nothing
  (`incus project rename`). If pinka created it, do as for `foreign_pool`.
  The warning `incus_projects_unread` says that Incus did not answer the
  question; bootstrap asks again before it changes Incus.
- `incus_not_running`: the same question, for an Incus that holds data but
  does not run. Preflight does not start it: start Incus yourself
  (`sudo systemctl start incus`).
- `leftover_incus_data`: Incus is not installed, but `/var/lib/incus` holds
  the data of one that was. Installing Incus would open it again. If you need
  the data, install that Incus again and re-run with `--adopt-incus`; if not,
  move the directory away. The data that an uninstall of pinka without
  `--purge-data` left is not refused. One with `--purge-data` leaves the
  directory on Debian and Ubuntu, and no note of it: delete it
  ([why](uninstall.md#also-delete-the-labs-data)).
- `lab_root`: the lab root is not the one pinka recorded (its file system
  is not mounted, another one is, a symbolic link in its path leads
  elsewhere, or `pinka_root` changed), or a directory or link on the way
  to it is not root's alone, also on a first install; nothing was
  changed. See [The lab root](uninstall.md#the-lab-root).
- `kept_lab`: an uninstall without `--purge-data` kept a lab's data, and its
  accounts, in the research space this install would use, or in a
  directory inside it or above it; or the research space holds the marker
  of a lab root that no install record names. Move the kept data out of the way and
  restore the lab from its backups into the research space it had, or
  delete the kept data on purpose; see
  [Install again on this host](uninstall.md#install-again-on-this-host).

Do what it says, then run bootstrap again. `--force-unsupported` does not skip
a required action.

## Exit code 40: preflight error {#exit-code-40}

Host detection failed unexpectedly, or preflight refused its options or
the requirements plan. A refusal says so above the exit line ("preflight
refused its options or the requirements plan (exit status 2)"), after
preflight's own message, which names the setting: correct it in host_vars
and run bootstrap again. If preflight's message says "the host profile would
hold control characters", a value it read from the host (a firmware string
such as the product name, `/etc/os-release`, the CPU model or a GPU's name)
holds a control character; the message names each one by its path in the
profile and its code point, and nothing was written. Report it with the
named file's content (for example `cat /sys/class/dmi/id/product_name | od -c`). Otherwise the Python traceback is in the log. Run
preflight alone to reproduce it without changing anything:

<!-- qa:run env=E2 -->
```bash
cd <checkout>
sudo ./preflight/pinka-preflight --no-write --output /tmp/host-profile.json
```

`<checkout>` is the directory where you cloned the repository. Report
the traceback together with the output of `cat /etc/os-release`.

## Exit code 50: tooling failed {#exit-code-50}

Installing the pinned uv, CPython, the Ansible environment or the Ansible
collections failed. The lines above the exit line name the step.

- A download failed: bootstrap tried a transport error (no connection, a
  timeout, a connection that broke off, HTTP 408, 429 or 5xx) three times,
  5 and 15 seconds apart, and the lines above show every attempt; any other
  error (another HTTP status, a refused certificate) stopped it at once.
  Check that the host reaches `github.com`,
  `release-assets.githubusercontent.com`, `releases.astral.sh` and `pypi.org`
  (preflight lists unreachable endpoints), then run bootstrap again.
- A checksum did not match: do not work around it. The line names the
  expected and the actual sha256, and bootstrap did not try again: the
  download is not the file that `versions.lock.yml` pins. Check for a proxy
  that rewrites downloads, and report it if the problem stays.
- The artifact of an Ansible collection is missing, or its checksum does not
  match: bootstrap installs the collections from `third_party/collections/`
  of the repository. The checkout or the release package is incomplete or was
  changed: `git status` in the checkout shows it, and `git checkout --
  third_party/collections` puts the files back; download a package again,
  check its sha256 and unpack it into an empty directory.
- Git could not hash the files of a release package: bootstrap needs `git`
  to compute the package's tree hash; the line before names git's error.
- The artifact of a collection is refused (the line before names the
  member and why): it carries an absolute or escaping symbolic link, a hard
  link, a device or a FIFO, or its `MANIFEST.json` or `FILES.json` does not
  match its files. The pinned artifact is not what Galaxy built; report it.
- The installed collections do not match their `FILES.json`: bootstrap
  found a changed file below `/opt/pinka/ansible-collections`, installed the
  pinned artifacts again, and the check still failed right after. Something
  on the host changes the files as they are written; report it.

## Exit code 60: play failed {#exit-code-60}

The Ansible play failed without a bootstrap signal, or `pinka` is not
installed after the play. The failing task and its error are in the log, just
above the play recap.

If the first task failed with "values the play would render hold control
characters", a value of the host variables, the vault, the plan, the host
profile, a researcher's key file or `models.lock.yml`, or what one of its
templates renders to (a file it reads, an environment variable), holds a
control character (a
newline inside a value, a carriage return from a file saved with Windows
line ends, an escape): the message names each one by its path (for example
`researchers/0/name`) and its code point, never the value, and nothing on
the host changed. Correct the value and run bootstrap again; the installer
and preflight refuse the same in the answers file and the plan. Fix the cause and run bootstrap again; tasks that already
succeeded report no changes.

## Exit code 64: usage error {#exit-code-64}

The command line was invalid; the message names the option. List the options:

<!-- qa:run env=E1 -->
```bash
./bootstrap/bootstrap.sh --help
```

See also the [bootstrap.sh reference](../reference/cli/bootstrap.md).

## Exit code 65: platform release refused {#exit-code-65}

The platform release or its sources break contract v2. Bootstrap printed
every reason, one per line, as `<where>: <what> [<rule>]`; the deployment
changed nothing on the host, and a running platform keeps running. Fix the
cause and run bootstrap again:

- A rule of the manifest or the release (for example `secrets-forbidden`,
  `command-missing`): fix the release and tag a new version.
  `control-character`: a string of the manifest (`<where>` is its path)
  holds a control character such as a newline, a carriage return or an
  escape; the line names its code point, not the value. Only a job's
  command may carry newlines and tabs.
  [Platform manifest](../reference/platform-manifest.md) and
  [Platform privilege profiles](../reference/platform-profiles.md) describe
  every rule.
- `platform-active`: another platform is active. A release with a new name
  replaces it only with `--replace-platform <active name>`; see
  [How to plug a platform into the lab](deploy-platform.md).
- `source-*`, `content-*`, `tag-signature`, `moved-tag`: the `platform` and
  `content` settings in the host variables, or the repository, are wrong:
  an unknown ref or path, overlapping paths, an undeclared or missing
  content package, an unsigned tag, or a tag that now names another commit.
- `build-modified-release`: the release's build changed files of the release
  itself; the release must build without that.

To see the problems and the summary without deploying, run bootstrap with
`--inspect-platform`.

## Exit code 70: internal error {#exit-code-70}

A command failed that bootstrap did not expect to fail. The message names the
command and its location (`file:line`). Run bootstrap again once; if the error
repeats, report it together with the log.

## Exit code 75: WSL restart required {#exit-code-75}

The WSL distribution must restart, for example after systemd was enabled in
`/etc/wsl.conf`. Bootstrap cannot do this from inside because Windows interop
is disabled by design. In a Windows terminal run:

<!-- qa:skip reason="runs on the Windows side, not on the lab host" -->
```powershell
wsl --terminate <distro>
```

`<distro>` is the name of the WSL distribution; `wsl --list` shows it. Open the
distribution again and run bootstrap again.

## Exit code 76: reboot required {#exit-code-76}

A driver or kernel change needs a reboot, or a Machine Owner Key (MOK)
enrollment is pending; when bootstrap imported the key itself, it says so.
Reboot the host. If the blue MOK Manager screen appears, choose *Enroll MOK*,
*Continue* and *Yes*, and enter the one-time MOK password you chose. Then run
bootstrap again.

Bootstrap never reboots on its own. If you started it with `--allow-reboot`,
it schedules the reboot itself (`shutdown -r +1`) after writing its state
file, and still ends with exit code 76; cancel a scheduled reboot with
`shutdown -c`. In check mode it never reboots.

## Exit code 77: operator action required {#exit-code-77}

Bootstrap stopped and printed what to do. Common messages:

| Message | What to do |
| --- | --- |
| must run as root | Run it with `sudo`. |
| must run from a git checkout ... or from an unpacked release package | Run it from a clone of the repository or from an unpacked release package, not from a copy of either. |
| must be owned by root or by the user running sudo | Clone the repository, or unpack the package, as your own user or as root. |
| the repository has uncommitted changes (...) | The message names the files. Commit them, or add `--allow-dirty` (recorded). `ansible/group_vars/all/main.yml` may hold the researchers an earlier version wrote there: [move the list](manage-researchers.md#move-the-list). |
| --ref ... is not the checked-out commit | Check out that ref first, or leave out `--ref`. |
| the package's files differ from its release | A file of the unpacked package was changed, added or removed (`release/` does not count). Unpack the package again into an empty directory, or add `--allow-dirty` (recorded). |
| --ref ... is not this package's release | `--ref` names another tag or commit than `release/RELEASE.json`: unpack that release's package, or leave out `--ref`. |
| release/RELEASE.json of this package names no commit or tree | The package is damaged: download it again and check its sha256. |
| the host profile changed since the last bootstrap | Read the listed changes; if they are expected, add `--refresh-profile`. |
| host_vars/... does not exist | Create `ansible/inventory/host_vars/<machine>.yml` for this machine. |
| the vault needs a password | Add `--vault-password-file <file>`. |
| versions.yml does not match versions.lock.yml | Run `make generate` in the checkout and commit the result. |
| another bootstrap is running | Wait for the other run to finish. |
| the installer TUI cannot start | The terminal is smaller than 80x24, `TERM` is unset or `dumb`, or there is no terminal: use a larger terminal, or [an answers file](install-without-the-tui.md). |
| the answers file ... cannot be used | Fix every field listed above it (see the [answers file reference](../reference/answers.md)). |
| --answers needs --vault-password-file | Add `--vault-password-file <file>`; for a new lab, that password encrypts the new vault. |
| the answers could not be applied | Read the reason above it: a wrong vault password, or a secret the answers call *provided* is missing from `PINKA_SECRET_<NAME>`. |
| Stopped before the installation finished | You quit the installer TUI; run `sudo ./bootstrap/bootstrap.sh` again and choose *Resume*. |
| The host changed since bootstrap validated it | The play's preflight gate found a different outcome, provider or feature set. The message lists what changed and what preflight finds now, with what to do about it. Do that, or, if the changes are expected, add `--refresh-profile`. |
| the planned MOK enrollment needs a one-time password | Run bootstrap on a terminal, where it asks for the password, or pass it on standard input with `--mok-password-stdin`. |
| ... must be imported for enrollment and bootstrap has no one-time MOK password | Run `sudo mokutil --import <key>` with the key it names and choose a one-time password, reboot, enroll the key, then run bootstrap again. |
| mokutil --import ... failed | The same as the previous line; the error of `mokutil` is above the message. |
| install_nvidia_driver is ..., but bootstrap ran preflight with ... | Write `install_nvidia_driver` in host_vars as a plain value (`auto`, `manual` or `skip`) that bootstrap can read, then run bootstrap again. |
| install_nvidia_driver is ...; it must be auto, manual or skip | Correct the value in `ansible/inventory/host_vars/<machine>.yml`. |
| No usable NVIDIA driver is loaded | Install the driver as your distribution documents it, or set `install_nvidia_driver: skip` in host_vars. See [Bare-metal hosts](../providers/baremetal.md). |
| The NVIDIA driver for this distribution comes from a community repository | Add `--allow-community-repos` (recorded in the fingerprint), or install the driver yourself with `install_nvidia_driver: manual`. |
| Tailscale needs a login | Put an auth key into `vault_tailscale_authkey` in the vault, or run bootstrap interactively and open the login URL it prints. |

`<machine>` is the name you pass with `--machine`; `<file>` is a file that
contains the vault password; `<key>` is the key file the message names.

### Locked out after a stopped first run {#locked-out-after-a-stopped-first-run}

An older checkout could do this: the first run stopped in the play before it
had changed anything, for example with *The host changed since bootstrap
validated it*. The next run went through, and from then on only researchers
could log in over SSH. The account you installed with was refused, and
services that were reachable before were closed. That run had taken the
machine for one that pinka had provisioned earlier, so it kept no access that
existed before. This version does not. To get your access back:

1. Log in on the machine's console with your account; a console login is not
   affected. A researcher can still log in over SSH, but `sudo` asks for a
   password, which the accounts pinka creates do not have until
   [you set one](manage-researchers.md#sudo-password).
2. Update the checkout. The next run makes the services that were reachable
   before pinka reachable again. If one is to stay closed, name it in
   `firewall_close_listeners` first (see
   [Access to the host](install-next-to-existing-components.md#access-to-the-host)).
3. Run the whole bootstrap again, without `--tags`, as in
   [Verify the fix](#verify-the-fix). It names the ports that were reachable
   before pinka, and sets sshd and the firewall to what a clean first install
   leaves.
4. Check from another machine that your account can log in before you close
   the console. If it is still refused, restart the machine once: a run that
   failed on the way may not have reloaded sshd.

A machine that had no login account but the researchers' and no service of its
own lets only researchers in over SSH after a clean first install, too.

Doctor's `install.record` check goes on calling the record *legacy*, marked so by mistake. So an
uninstall on this machine removes only what carries pinka's names, as on
[a host without an install record](uninstall.md#uninstall-from-a-host-without-an-install-record).

## Exit code 80: uninstall refused {#exit-code-80}

`bootstrap.sh --uninstall` removed nothing. The message above the exit code
says why:

| Message | What to do |
| --- | --- |
| uninstall not confirmed | Type the machine name exactly as the plan shows it, or pass it with `--confirm-machine <machine>` when there is no terminal (`--non-interactive`). With `--purge-data` the name is asked a second time. |
| --confirm-machine ... is not this host's machine name | Pass the name the plan shows, the one `/etc/pinka/bootstrap-state.json` records. |
| --machine ... is not this host's machine | Leave out `--machine`, or pass the recorded name. |
| ... is missing, so the machine name is unknown | The state file is gone; pass `--machine <machine>`, the name this host was installed as. |
| the backup failed ... nothing was removed | Fix the backup (`sudo pinka backup now` shows the error), or add `--skip-backup` to uninstall without one. |
| uninstall refused: --remove-component applies only on a host without a usable install record | Leave out `--remove-component`: the install record already says which components pinka installed. |
| the host changed since the plan was shown | Right before it removes anything, uninstall looks once more. Somebody's container, project or storage pool came into Docker or Incus in the meantime, or one of them no longer answers. The next run's plan shows it. |

Then run the same `--uninstall` command again. See
[How to uninstall pinka](uninstall.md).

## Exit code 81: uninstall kept items {#exit-code-81}

Uninstall ran to the end, but some items it should have removed or locked
are still there. Its own records (`/etc/pinka`, `/var/lib/pinka` with the
install record) stay until a run finishes, so the next run continues from
them. The report names each item with the reason:

<!-- qa:run env=E2 -->
```bash
sudo ls -t /var/log/pinka-uninstall/
sudo grep -B3 -A2 '"result": "failed"' "/var/log/pinka-uninstall/<report>"
```

`<report>` is the first name the `ls` command lists. Deal with each reason
(for example a package another package still needs, or a path that is
busy), then run `sudo ./bootstrap/bootstrap.sh --uninstall` again: what is
already gone is reported as such, and uninstall continues with the rest.
Two reasons keep the lab's data safe and need you first: `the kept data
could not be guarded` (no package was removed, because a kept data directory
could not be mounted read-only; the guard's item names the `mount` error)
and `the kept copy of ... is missing` (a path that holds the backups' key or
a record was not removed, because its copy in `/var/lib/pinka-kept` failed;
the `keep` item names why).
When it ran from the installer, `/opt/pinka` is removed after the installer
has ended; if that fails, the report names it as well, and `sudo rm -rf
/opt/pinka` removes it.

## Verify the fix

1. Run bootstrap again with the same options:

    <!-- qa:skip reason="provisions the host; covered by the installation tutorials" -->
    ```bash
    sudo ./bootstrap/bootstrap.sh --machine <machine>
    echo "exit code: $?"
    ```

    `<machine>` is the name you passed before.

2. Check that it now ends with exit code 0 (or 1 if you accept the remaining
   doctor warnings), and that the state file says so:

    <!-- qa:run env=E2 -->
    ```bash
    grep '"result"' /etc/pinka/bootstrap-state.json
    ```

    ```text title="Output"
      "result": "success",
    ```
