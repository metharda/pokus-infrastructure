---
title: How bootstrap works
type: explanation
audience: [operator, developer]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: The stages of bootstrap.sh, how it decides when to stop, and what it records.
---

# How bootstrap works

`bootstrap/bootstrap.sh` is the single entry point that turns a machine into a
Pokus lab host. It runs a fixed sequence of stages, stops with a documented
exit code whenever an operator has to act, and records what it applied. Every
stage is idempotent, so the answer to any stop is: deal with the cause, then
run the same command again. The options are listed in the
[bootstrap.sh reference](../reference/cli/bootstrap.md); what to do about each
exit code is in [How to troubleshoot a bootstrap run](../how-to/troubleshoot.md).

## The stages

```mermaid
flowchart TD
    args[Parse options] -->|invalid: 64| stop((stop))
    args --> root[Root check] -->|not root: 77| stop
    root --> log[Log file and lock]
    log --> git[Git checkout: commit, tree, dirty flag] -->|77| stop
    git --> pre[prepreflight.sh: systemd, glibc, arch, curl/wget, /opt] -->|20, 30, 75, 77| stop
    pre --> tools[Pinned uv and CPython in /opt/pinka] -->|50| stop
    tools --> front[Front-end: installer TUI or answers file] -->|64, 77| stop
    front --> preflight[Preflight and gate] -->|10, 11, 20, 30, 40, 77| stop
    preflight --> env[Ansible environment, collections, versions.yml check] -->|50, 77| stop
    env --> play[site.yml] -->|signal 75, 76, 77 or failure 60| stop
    play --> restore[restore.yml, only with --restore] -->|75, 76, 77, 60| stop
    restore --> doctor[pinka doctor] -->|0, 1, 2| stop
```

1. **Options and root.** Invalid options end with 64 before anything else
   happens. Bootstrap changes the host, so it must run as root (77 with a
   `sudo` hint otherwise).
2. **Log and lock.** All output is copied to
   `/var/log/pinka-bootstrap/<UTC timestamp>.log` (mode 0600, root only). A
   lock in `/run/lock` makes a second, concurrent run stop with 77.
3. **Git checkout or release package.** Bootstrap runs from a clone of the
   repository or from an unpacked release package. In a clone it records
   the commit, the tree hash of the repository and whether the repository
   has uncommitted changes; a dirty repository stops the run unless
   `--allow-dirty` is given, which is recorded. Bootstrap runs only from the
   root of its own checkout. The platform and its content packages are
   deployed from their own sources, not from the working tree. In a release
   package, which has no `.git`,
   it reads the tag, commit and tree hash from `release/RELEASE.json` and
   computes the tree hash of the unpacked files with git (without
   `release/`); a difference counts as a dirty tree
   ([How to install from a release package](../how-to/install-from-a-release-package.md)).
   Git runs as root in a checkout that usually belongs to the admin who
   called `sudo`. The checkout or the unpacked package must be owned by
   root or by that admin, so files prepared by another account cannot run
   code as root through a git configuration; the fsmonitor hook is disabled
   in addition. `--ref` must name the checked-out commit, or the package's
   tag or commit.
4. **Pre-preflight.** `bootstrap/lib/prepreflight.sh` is plain POSIX `sh`
   and checks only what is needed before anything is installed: root, systemd
   as PID 1, glibc, `x86_64` or `aarch64`, `curl` or `wget` and `tar`, and a
   writable `/opt`. A missing tool ends with 30 and the exact install command
   for the host's package manager. On WSL without systemd it can add
   `[boot] systemd=true` to `/etc/wsl.conf` after asking, and then ends with
   75 because the distribution must restart.
5. **Pinned tooling.** Bootstrap downloads the uv release pinned in
   `versions.lock.yml`, checks its sha256, and installs it to
   `/opt/pinka/bin/uv`. uv then installs the pinned CPython into
   `/opt/pinka/python`. Everything after this point uses that interpreter,
   never the distribution's Python.
6. **Front-end.** The installer environment `/opt/pinka/installer-venv` is
   synchronized from the hash-locked `installer/requirements.lock`. On a
   terminal of at least 80x24, bootstrap releases its lock and hands the
   terminal to the installer TUI, which collects the settings, writes the
   files after its Review screen and runs bootstrap again with
   `--non-interactive --no-tui` for the installation itself, following its
   event stream. With `--answers`, bootstrap instead replays the answers file:
   it checks it, writes the same files with the vault password of
   `--vault-password-file`, and continues with the machine of the file (see
   [How to install a lab from an answers file](../how-to/install-without-the-tui.md)).
   With neither, `--machine` names an existing `host_vars` file.
7. **Preflight and gate.** Preflight writes the new host profile to
   `/run/pinka/bootstrap/host-profile.json`. The gate applies the outcome, as
   described below. The profile is then compared with the stored
   `/etc/pinka/host-profile.json`, and if consistent it replaces it.
8. **Ansible environment.** The hash-locked `bootstrap/requirements.lock` is
   synchronized into `/opt/pinka/ansible-venv`, the pinned collections are
   installed into `/opt/pinka/ansible-collections`, and
   `ansible/group_vars/all/versions.yml` must carry the sha256 of
   `versions.lock.yml` (77 if it is out of date). Every collection,
   dependencies included, is pinned in `ansible_collections.artifacts` of the
   lock with the URL and sha256 of its artifact, and the repository holds the
   artifacts themselves in `third_party/collections/`, so bootstrap does not
   need Ansible Galaxy. When
   `ansible-galaxy collection verify --offline` finds the installed
   collections intact, nothing is done; otherwise each artifact's sha256 is
   checked, and the artifact itself with
   `tools/lockcheck/pinka_lockcheck/artifact.py`, the rule
   `make lock-collections` and `make setup` apply too (`MANIFEST.json` and
   `FILES.json`; a symbolic link only when its target is relative and stays
   inside the collection; no hard links, devices or FIFOs). Then all are
   installed with `ansible-galaxy collection install --offline --no-deps`,
   and the result is verified again: every file against the collection's
   `FILES.json`. An artifact that is missing, whose sha256 differs or is not
   verified yet, or that the check refuses, ends bootstrap with 50
   before anything is installed.
9. **The play.** `ansible-playbook` runs `site.yml` with `-e machine=<name>`
   and the host profile and bootstrap options as variables, followed by
   `restore.yml` with `--restore`.
10. **Doctor.** `pinka doctor` checks the result and writes its report;
    its exit code (0, 1 or 2) becomes the exit code of bootstrap, and the
    IDs of the checks that failed go into the state file. A report that is
    missing or does not agree with the exit code counts as failures (2),
    with no IDs. In check mode (`--check`) the doctor is skipped.

## The preflight gate

Preflight decides one of five outcomes (see
[How the preflight gate decides](preflight-gate.md)); bootstrap acts on them:

| Preflight result | Bootstrap |
| --- | --- |
| `supported` | continues |
| `degraded` | lists every disabled feature and its research impact; continues with `--accept-degraded` or a `y` at the prompt, otherwise stops with 10 |
| `unsupported` | stops with 20; `--force-unsupported` continues unless an operator action is also required |
| `needs_action` | prints the remediation and stops with 30 |
| `preflight_error` | stops with 40; the traceback is in the log |
| tier `experimental` | continues with `--accept-experimental` or a `y` at the prompt, otherwise stops with 11 |

Consent given at a prompt is written into the host profile like the
corresponding option, so the profile and every environment fingerprint show
it.

A host whose capabilities change silently must not be provisioned as if
nothing happened. If outcome, provider or a feature flag differs from the
stored profile, bootstrap prints the differences and stops with 77; after
review, `--refresh-profile` accepts them. One case is accepted without the
option: when the previous run ended with a signal from the play (a WSL
restart, a reboot or another operator action that the play asked for),
because the change is the expected result of that action.

## Signals from the play

Some conditions can only be detected inside Ansible: a changed `wsl.conf`
needs a WSL restart, a new driver needs a reboot, a Secure Boot key must be
enrolled. A role then writes `/run/pinka/bootstrap-signal.json`:

```json
{"code": 76, "message": "Reboot required: enroll the MOK at the blue MOK Manager screen, then re-run bootstrap."}
```

and fails the play. Bootstrap removes any old signal file before each play,
and when the play fails it reads the file: codes 75, 76 and 77 become the exit
code and the message is printed and recorded. A play that fails without a
valid signal ends with 60.

A 76 can also name a Machine Owner Key (`"mok_key"`): the driver's signing
key on a Secure Boot host, neither enrolled nor waiting for enrollment.
Bootstrap then imports it with `mokutil --import`, giving it the operator's
one-time password on standard input, before it exits; without the password,
or if `mokutil` fails, it ends with 77 and says how to import the key by hand.
Bootstrap has the password only when the operator consented to the MOK
enrollment; [Bare-metal hosts](../providers/baremetal.md#secure-boot-and-reboots)
describes the whole flow.

The play runs on the host it provisions, so it never reboots the host itself.
After signal 76, bootstrap schedules a reboot one minute later only if it was
started with `--allow-reboot` and not in check mode; the state file is written
before the reboot happens, and the next run continues where this one stopped.

## What bootstrap records

| Record | Where | Content |
| --- | --- | --- |
| Log | `/var/log/pinka-bootstrap/<UTC>.log` (0600) | everything bootstrap and Ansible printed |
| Host profile | `/etc/pinka/host-profile.json` (0644), archived in `/var/lib/pinka/preflight/` | the last accepted preflight result, with overrides |
| State | `/etc/pinka/bootstrap-state.json` (0644) | repository commit, tree hash and dirty flag, ref, start and end time, tags, overrides, last stage, result, exit code, doctor's failed warning and error checks, signal, log file ([Platform records](../reference/platform-records.md)) |
| Pending handlers | `/var/lib/pinka/pending-handlers.json` (0600) | the restarts and reloads the play still owes ([A run that stops halfway](#a-run-that-stops-halfway)) |
| Events | the file named by `PINKA_EVENTS_FILE`, if set | one JSON line per stage start and end, signal and final result, for the installer TUI |

The state is written at every exit once the checkout is known, also after a
failure, so `result` (`success`, `doctor_warnings`, `doctor_failures`,
`signal` or `failed`) tells whether the recorded commit was fully applied.
Check mode (`--check`) writes neither the state nor the host profile.

## A run that stops halfway

The play changes a configuration file first and restarts or reloads the
service that reads it later, in a *handler*, once for all changes. Ansible
remembers notified handlers in memory only. If a run stops in between,
because a task failed, the process was killed or the power went, the next
run finds the file as it should be and has no reason to reload anything:
sshd or the firewall would keep their old settings.

So the play writes each notification to
`/var/lib/pinka/pending-handlers.json` before the task that makes the change,
and takes it out again when the handler has succeeded, or when the unit it
is for is not installed. In the next run each role notifies what earlier
runs left of its handlers, and shows it in the output
(`An earlier run stopped before these handlers of ssh ran`). A handler that
fails stays in the file and stops the next runs too, until its cause is gone:
sshd, for example, is never reloaded with a configuration that `sshd -t`
refuses. Check mode shows what is pending and leaves the file as it is.

A handler runs with its role. What is left for a role that this run does not
apply, or for a part of it that is switched off now (`--tags`, another firewall
backend, `install_nvidia_driver: skip`), stays in the file, and the service
keeps its old settings, until a run applies that part again.

A few restarts are not handlers, because what follows in the same run needs
them: the telemetry, inference and split guards, the sockets of the GPU
arbiter and the run-network helper, journald and its new journal files, and the
platform when only its configuration changes. The file keeps those too, as names
of tasks, until the task has succeeded. The same holds for the package index after a new apt
repository, the SELinux labels of the research space and the request to restart
WSL after a change of `wsl.conf`. The next run names them in its first lines.

The rotation of secrets (`ansible/rotate.yml`) keeps no such file. Each part
looks at what is there instead: which password the database and the backup
repository take, which certificates Incus trusts, whether the signing key in
use is published. So running one that stopped halfway again completes it
([How to rotate secrets and certificates](../how-to/rotate-secrets.md)).

## Errors inside bootstrap

Every stage either returns or stops with one of the documented codes. A
command that fails unexpectedly is caught by an error trap that prints the
command and its location and ends with 70, so an unknown failure is never
reported as one of the documented conditions.
