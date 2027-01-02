---
title: How to install a lab with the installer TUI
type: how-to
audience: [operator]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Install or change a lab host by answering the installer's screens, then let it run bootstrap.
---

# How to install a lab with the installer TUI

The installer TUI asks for every setting of the lab host, shows all of them
for review, writes the configuration files and then runs bootstrap
non-interactively while it shows the progress. Nothing changes on the host
before you press **Install** on the Review screen.

!!! note "Prerequisites"
    - A host that preflight accepts (see
      [How to check whether a machine can host the lab](check-a-host.md)).
    - A clone of the pokus-infrastructure repository owned by your own user, with no
      uncommitted changes.
    - `sudo` rights on the host.
    - A terminal of at least 80 columns and 24 lines, with `TERM` set (any
      SSH session or WSL terminal works). Without one, use
      [an answers file](install-without-the-tui.md).
    - A Tailscale account: either a pre-approved auth key tagged
      `tag:pinka-lab`, or a browser to log in during the install.
    - The researchers' SSH public keys.
    - A vault password of at least 12 characters, which you keep safe: every
      later bootstrap needs it.

## Start the installer

1. Go to the infra component of your checkout and start bootstrap:

    <!-- qa:skip reason="interactive; provisions the host" -->
    ```bash
    cd <checkout>
    sudo ./bootstrap/bootstrap.sh
    ```

    `<checkout>` is the directory of your clone. Bootstrap checks the
    checkout, installs its pinned tools and then hands the terminal to the
    installer. Options you add here (for example `--allow-reboot` or
    `--skip-tags=images`) are passed on to the installation.

    ![The Welcome screen](../assets/installer/welcome.svg)

2. Press ++ctrl+n++ (or **Next**) to run preflight. The cards show what it
   found; a degraded host lists each missing feature with its consequence,
   and you tick each one to accept it. An unsupported host can only be forced
   by typing `FORCE UNSUPPORTED`, which every fingerprint then records. An
   action preflight asks for (`needs_action`) holds the screen until you have
   done it and pressed *Re-check* (for the MOK, the consent box runs preflight
   again), on a forced host too: bootstrap refuses it even with
   `--force-unsupported`. The one exception is the lab an earlier uninstall
   kept in the research space (`kept_lab`) when it is the only action: it
   alone does not hold the screen, so that you can choose *Uninstall* and
   finish that uninstall if it did not finish; an install waits on the
   capacity plan and the Review screen while the research space you choose
   is the kept lab, lies inside it or holds it, also with symbolic links
   followed. On a host with a lab installed, nothing on this screen holds
   *Uninstall* unless preflight fails: bootstrap's uninstall runs whatever
   preflight's outcome and takes no override, so the screen goes on without
   Force or a consent, and the *Install mode* screen offers *Uninstall* while
   an install, a restore or a modification waits until this screen no longer
   holds it (also when you resume the installer there). With
   Secure Boot on and no NVIDIA driver, the screen explains the Machine Owner
   Key (MOK) enrollment: tick *Install the driver and enroll a MOK at the
   next boot* to consent (recorded), or press *Continue without the driver*.
   Preflight runs again with your choice.

    ![The Preflight screen](../assets/installer/preflight.svg)

## Answer the screens

Each screen checks its fields when you go on and shows a message next to a
wrong field. A dropdown whose value from `host_vars` or the saved progress is
not one of its choices starts empty, and the message names that value until
you choose one (an answers file with such a value is refused when it is
loaded). ++f1++ shows the screen's help. Screens
that do not apply to the host (the NVIDIA driver page without a GPU or on
WSL; Restore outside restore mode) are shown greyed out with the reason.

| Keys | Action |
| --- | --- |
| ++tab++, ++shift+tab++ | Next or previous field |
| ++enter++ | Press the focused button, choose the selected table row |
| ++ctrl+n++, ++ctrl+b++ | Next or previous screen (going back keeps your entries) |
| ++f1++ | Help for the screen |
| ++f2++ | Switch between the dark, light and high-contrast themes |
| ++ctrl+q++ | Quit; your choices so far are kept for the next start |

1. **Install mode**: *Fresh install*, *Restore from backup*, or *Modify the
   existing installation* (offered once a lab is installed here). While the
   Preflight screen holds an install, only *Uninstall pinka from this host*
   goes on; the screen says what holds the rest.
2. **Machine**: the machine name names `host_vars/<machine>.yml` and the
   tailnet host.
3. **Capacity plan**: everything that sizes the lab, and preflight's answer
   on whether it fits. After every change the installer writes the plan of
   your choices, as bootstrap will, and runs preflight with it; the bars at
   the top show RAM, the disk of each mount point and the GPU's memory for
   serving and for training. Green fits; red does not fit, and Next waits
   until it does, also on a host you forced on the Preflight screen. When
   preflight's outcome is degraded, the checkbox under the status line asks
   for your consent to it (it starts ticked only when you accepted each of
   its lines already, on the Preflight screen or here). Next also waits where
   preflight finds the host unsupported (unless you forced it on the
   Preflight screen) or asks for an action first, as bootstrap's preflight
   stage would stop there, and while preflight gives no answer (its exit code
   and last error line are shown). Press ++enter++ on a bar for its items,
   each number marked estimated, configured or measured; below the bars are
   the growth per day and week, the day the disk fills, and preflight's
   reasons word for word (see
   [Capacity planning](../explanation/capacity-planning.md)).
   The choices:

    - the node role: a *lab* node and an *inference* node are paired after
      both are installed (see
      [How to run inference on a separate GPU node](pair-inference-node.md));
    - the inference and training switches;
    - on bare metal or a VM with a GPU (not on WSL), the NVIDIA driver, on
      every node role (a lab node serves no model, but the installation
      installs the driver you choose there too): *Install the pinned driver*
      (`auto`), *I install it myself*
      (`manual`) or *No driver* (`skip`); preflight judges the GPU with it.
      With Secure Boot and no driver, *I install it myself* is refused until
      the driver is installed;
    - the serving profile and the default model (only the models that fit
      the GPU are listed). A model must be pinned in `models.lock.yml`: select
      it and press **Pin model** (this needs the Hugging Face Hub, and the
      token for a gated model, which the installation also needs to download
      it: the installer keeps the token in memory and writes it only to the
      encrypted vault, never to its resume state or the answers file). Until
      it is pinned the plan is refused and Next waits;
    - the Incus pool: a loop file, of a size or `auto`, or a dedicated disk,
      chosen on the next page;
    - the number of concurrent targets and the telemetry retention
      (Prometheus by time and by size, Loki, Tempo);
    - the CPU split between lab services and targets (the suggestion keeps
      both threads of a core in one set; a yellow warning shows when your
      split separates them), the expected memory and threads (on WSL, the
      values you set in `.wslconfig`) and Postgres's shared buffers.

    ![The capacity plan](../assets/installer/capacity.svg)

    Its sub-steps, each greyed out with the reason where it does not apply:

    - **Storage device** (a dedicated disk only): choosing a disk opens a red
      dialog in which you type its full `/dev/disk/by-id/` path; a disk with
      existing signatures also needs `WIPE`.

        !!! danger "Data loss"
            The disk you confirm is formatted as the Incus storage pool when
            the installation runs. Mounted and system disks cannot be chosen.

    - **NVIDIA driver** (bare metal or a VM with a GPU, on every node role):
      the driver chosen on the capacity plan, its pinned packages, and a GPU
      the pinned driver cannot serve, shown as not usable. With Secure Boot
      and no driver, *Install the pinned driver* needs the consent from the
      Preflight screen and a one-time MOK password, entered twice here: the
      installation imports the key with it, and you type it again in MOK
      Manager after the reboot. It is never stored.
    - **Serving** (with a GPU, not on a lab node): whether serving starts
      after the install; under *GPU arbiter*, whether the default deployment
      is served after boot or the GPU stays idle, whether the deployment
      served before a training run comes back when the run ends, and, on a
      full node, the caps on training jobs (run time, CPUs, memory, dataset,
      run storage and job tmpfs sizes). The arbiter refuses every run of a job
      over them.

4. **Researchers**: add each researcher with **Add**, paste their public keys
   (private keys are refused), and make at least one an admin. Removing a
   researcher from an installed lab locks the account; the data stays.

    ![The Researchers screen](../assets/installer/researchers.svg)

5. **Remote access**: the Tailscale tag and login. **Copy ACL** copies the
   lines your tailnet policy needs.
6. **Data & backups**: the restic repository and schedule. A generated restic
   password is shown once: store it outside the host and tick
   *I stored this safely*.
7. **Restore** (restore mode only): pick the snapshot.
8. **Platform**: *No platform* for a standalone lab, or *Deploy a platform
    release*: its repository, release (a tag is recommended), path and tag
    prefix. For an SSH URL, **Deploy key** creates this host's read-only key
    to add to the Git host, and **Test access** checks it; GitHub's host keys
    are pinned, another SSH host needs its `known_hosts` lines here. Tick
    *Deploy only signed tags* and paste the `allowed_signers` lines to accept
    only signed releases. **Inspect release** fetches and checks the release
    alone (its code never runs) and then lists what it needs: a source for
    each content package it declares, its secrets (leave a field empty to
    have it generated) and the settings of each service with a config schema,
    as YAML.
9. **Platform review**: the release, its content and its settings pass the
    deployment's own checks, or the screen lists why not. Read what the
    platform will be on this host (its accounts and privilege profiles, the
    sockets dedicated to its untrusted agent, its training jobs with their
    images and resources, its restricted content, the state that is backed
    up, what it requires) and tick the approval. Any later change on the
    Platform screen asks for a new review.

    ![The Platform review screen](../assets/installer/platform_review.svg)

10. **Golden images**: which images to build, now or later.
11. **Secrets & vault**: every service password and every platform secret you
    left empty is generated. Enter the vault password twice, or the path of a
    file that contains it.

## Review and install

1. The Review screen shows every setting with an **Edit** button, every file
   that will be written with its differences, and in red what cannot be
   undone. **Export answers only** writes `installer-answers/<machine>.yml`
   and nothing else, for a later
   [installation without the TUI](install-without-the-tui.md).

    ![The Review screen](../assets/installer/review.svg)

    When the last bootstrap stored a host profile here
    (`/etc/pinka/host-profile.json`), the Review screen also compares
    preflight's answer to your choices with it, as bootstrap does: it lists
    each change of outcome, provider or feature, and **Install** accepts them
    with bootstrap's `--refresh-profile`, which the run records and which
    accepts the profile bootstrap's own preflight run finds. Without a change
    the installer does not add the option (it is passed when you gave it to
    the first bootstrap).

2. Press **Install**. The installer writes the files (owned by your user,
   the vault encrypted) and runs bootstrap. The tree shows each stage and
   Ansible role; the Tailscale login URL and its QR code appear when the
   login waits for you, and a new deploy key when one was created.

    ![The Install progress screen](../assets/installer/progress.svg)

    - On a failure, the failed task and its error are shown with the exit
      code; fix the cause ([Troubleshoot a bootstrap run](troubleshoot.md))
      and press **Retry**.
    - If WSL must restart (75) or the host must reboot (76), the installer
      shows what to do and quits. Run `sudo ./bootstrap/bootstrap.sh` again
      afterwards and choose *Resume*: the installer asks for the vault
      password again (it never stores it, unless you chose to keep it in
      `/etc/pinka/secrets/vault-pass`) and continues the installation.

3. **Continue** runs doctor. Warnings are normal on a new lab (no backup
   yet); failures come with what to do. **Run smoke test** starts a
   throwaway target of every golden image.

    ![The Doctor screen](../assets/installer/doctor.svg)

4. The Finish screen shows how researchers connect and where the logs are.
   **Commit files** commits the written files on branch `machine/<machine>`
   with you as the author. Push that branch to your lab's private
   configuration repository, never to the public project.

5. Give each researcher you made an admin a password, which `sudo` asks them
   for; bootstrap creates the accounts without one:

    <!-- qa:skip reason="sets a password on the lab host" -->
    ```bash
    sudo passwd <name>
    ```

    `<name>` is the researcher's account (see
    [Give an admin a password for sudo](manage-researchers.md#sudo-password)).

## Verify the result

You should now have a lab that doctor accepts:

<!-- qa:skip reason="needs a provisioned lab host" -->
```bash
sudo pinka doctor
echo "exit code: $?"
```

The exit code is 0, or 1 when only warnings remain (see
[Fix a failed doctor check](fix-doctor-checks.md)). `git status` in your
checkout shows no uncommitted installer files after **Commit files**.
