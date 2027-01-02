---
title: How to uninstall pinka
type: how-to
audience: [operator]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Remove what pinka installed from a host, keep the lab's data and everything that was there before pinka, and read the report.
---

# How to uninstall pinka

Uninstall removes what pinka installed and sets back what it changed. The
plan comes from the install record (`/var/lib/pinka/install-record.json`)
and the host as it is now, and it is removed in this order: the platform,
pinka's units, its containers and images, its Incus objects and the Incus
server and default project settings it changed (set back to their value
before, on an Incus pinka installed too, since its data stays), its firewall
tables, the Tailscale node pinka joined, the packages, holds, repositories
and keys pinka added, the memberships and keys pinka added to accounts that
were there before it, its drop-in files and settings (the No_COW attribute
it set on an existing Incus loop pool directory on btrfs included), and its
paths (a directory it created outside them goes only when empty). Its own
records go last: `/etc/pinka` (with the machine name and the lab's
description) and pinka's state with the install record, and only when
everything before them went, so that a run that did not finish can run again
and finish.

Uninstall keeps everything the record lists as there before pinka: Docker
Engine, Tailscale, LXD, Podman, Incus, an NVIDIA driver, accounts, packages
and the machine's access (see
[Components that existed before pinka](../explanation/pre-existing-components.md)).
Without `--purge-data` it also keeps the lab's data, wherever it lives:

| What | Where |
| --- | --- |
| The database, the telemetry stores (Prometheus, Loki, Tempo, Grafana) | `/srv/pinka/state/<service>/`: every container of pinka's keeps its data in a bind mount there, none in a Docker volume |
| Models, registered adapters, datasets, training runs | `/srv/pinka/models/`, `/srv/pinka/models/adapters/`, `/srv/pinka/datasets/`, `/srv/pinka/training/` |
| The platforms' releases, state and restricted data; golden images; shared files, the published signing keys, the researchers' directories | `/srv/pinka/platforms/`, `/srv/pinka/restricted/`, `/srv/pinka/images/`, `/srv/pinka/shared/` (`shared/signing-keys/`), `/srv/pinka/users/` |
| Local backup staging (database dumps) | `/srv/pinka/backups/` |
| The data of a Docker, Incus or Tailscale pinka installed | Docker's data root (what `docker info` names, `/var/lib/docker` by default) and `/var/lib/containerd`; `/var/lib/incus`; `/var/lib/tailscale` |
| A researcher's personal Incus project with instances or volumes | the project, its network and its storage pool, which `/var/lib/pinka/kept-accounts.json` names so that the next install knows it; Incus itself stays installed for it, and when it [does not answer](#incus-that-does-not-answer) |
| What is not pinka's in a Docker or an Incus pinka installed, also with `--purge-data` | other people's containers, volumes, projects, instances: Docker or Incus stays installed for them, with its data ([What is not pinka's in Docker or Incus](#not-ours)) |
| The accounts and groups that own the data: pinka's, the platforms', the researchers' | kept, the accounts locked: the password locked, a login shell that lets nobody in, expired; noted in `/var/lib/pinka/kept-accounts.json` (root only), which stays in `/var/lib/pinka` |
| The researchers' homes, also with `--purge-data` | `/home/<name>`: uninstall never deletes a home or anything in it; it only takes the SSH keys pinka added out of `~/.ssh/authorized_keys` |
| Records, attestations, verification results | copied to `/var/lib/pinka-kept/qa/` and `/var/lib/pinka-kept/records/` before `/etc/pinka` and `/var/lib/pinka` go |
| The backups' key and settings, the restic binary, the vault password bootstrap stored | copied to `/var/lib/pinka-kept/backup/` and `/var/lib/pinka-kept/vault-pass`, also with `--purge-data` |
| The logs; the backups | `/var/log/pinka-bootstrap`, `/var/log/pinka-uninstall`; the restic repository, wherever it is |
| The configuration files of the packages pinka installed, on Debian and Ubuntu, also with `--purge-data` | where each package put them; `dpkg -l` lists the package as `rc`. Only a package whose purge uninstall checks (Tailscale's, Incus's `incus-base`) is purged, with `--purge-data` and when its purge deletes nothing that stays |

Two more differences from the host before pinka stay, also with
`--purge-data`:

- A system account or group (an ID below 1000) that a package pinka
  installed created: distributions keep those when they remove the
  package, and so does uninstall, except the account and group
  `nvidia-persistenced` of the NVIDIA driver on the RHEL-compatible
  releases, which go with the driver as pinka's own accounts do (the table
  above) when the install record names the package as pinka's; otherwise
  the plan names the account and keeps it. pinka's own accounts and groups
  and the platforms' are kept only as the table says.
- A package that was there before pinka, at another version now, as a
  rule a newer one: uninstall never downgrades a package, so one that a
  distribution update, or a package pinka installed, raised stays at its
  new version.

While packages are removed, the kept data directories are mounted read-only,
so that no package's removal script can delete them, and a package whose
purge deletes data (Tailscale's, Incus's `incus-base`) is removed without
purging. When a directory cannot be guarded, no package is removed.

Because the accounts and groups stay with the data, no UID or GID that owns
a kept file becomes free for another account: the data keeps its owners,
and nobody logs in as them. The lab root is also locked to root
(root:root 0700 without ACL entries) as an extra defense; the files inside
keep their owners, groups, modes and ACLs. When the lab root cannot be
locked (it is a system directory, or a directory above it is open to other
accounts), the plan and the report say why, and uninstall goes on. A lab
root that is not the one pinka recorded (its file system not mounted, for
example) refuses the whole uninstall before anything changes; see
[The lab root](#the-lab-root). A lab root whose lock
failed while uninstall ran (a read-only file system, for example) counts as
`1 to lock` in every later plan, until it is locked.

!!! note "Prerequisites"
    - Root on the lab host (`sudo`).
    - The checkout or the unpacked release package the lab was installed
      from; `pinka uninstall` finds it in `/etc/pinka/bootstrap-state.json`.
    - A terminal, or the machine name to pass with `--confirm-machine`.
    - No experiment you still need is running: uninstall's first step
      drains the platform and stops the lab.

## Look at the plan

1. Print the plan; nothing changes:

    <!-- qa:run env=E2 -->
    ```bash
    sudo pinka uninstall --dry-run
    ```

    ```text title="Output (shortened)"
    Uninstall plan for lab1 (install record: present; the lab's data: kept)

    units: pinka's units
      remove   pinka-lab.target                  pinka's unit
    firewall: firewall
      remove   inet pinka_filter                 pinka's table
      remove   inet pinka_access_guard           the access guard: listeners closed with consent are reachable again
    accounts: accounts, groups, memberships and keys
      lock     /srv/pinka                        the lab's data: its top locked to root (root:root 0700 without ACL entries) as an extra defense; ...
      remove   owner1 in pinka                   pinka added it
      lock     pinka-postgres                    pinka created it; kept with the lab's data, locked: ...
      lock     researcher1                       pinka created it; kept with the lab's data, locked: ...
    dropins: drop-in files and settings
      remove   /etc/ssh/sshd_config.d/10-pinka.conf  pinka wrote it
      restore  /etc/ssh/sshd_config              the line pinka added goes: Include /etc/ssh/sshd_config.d/*.conf
    ...
    Kept:
      keep     pinka                             pinka created it; kept with the lab's data, so its GID stays taken; ...
      keep     /srv/pinka                        the lab's data: ...; --purge-data removes it

    59 to remove, 4 to restore, 20 to lock, 33 kept.
    ```

2. Read each phase: `remove` items go, `restore` items are set back as they
   were before pinka (a file, a setting, a membership, a service's state),
   `lock` items are the accounts that stay locked with the data and the
   lab root locked to root, and the `Kept:` list says why each item stays. A line `Refused:` means
   uninstall would stop here; [exit code 80](troubleshoot.md#exit-code-80)
   says what to do.

## Uninstall

1. Run uninstall:

    <!-- qa:skip reason="removes the lab from the host" -->
    ```bash
    sudo pinka uninstall
    ```

    It shows the plan again. When a restic repository is configured it
    offers a backup first (`pinka backup now`; `--skip-backup` does not
    offer it), and a failed backup stops it before anything is removed. Then
    type the machine name the plan shows. Without a terminal, pass the name:

    <!-- qa:skip reason="removes the lab from the host" -->
    ```bash
    sudo pinka uninstall -- --non-interactive --confirm-machine <machine>
    ```

    `<machine>` is the machine name in the plan's first line. From the
    checkout, `sudo ./bootstrap/bootstrap.sh --uninstall` does the same;
    the installer offers it as *Uninstall pinka from this host* on its
    *Install mode* screen, then shows the dry run, the backup offer and the
    machine name fields. Uninstall runs whatever preflight's outcome (it stops
    only when preflight fails): on an unsupported host, or one where preflight
    asks for an action or a consent, the installer goes on to it without
    *Force* or the consent, and
    neither bootstrap nor the installer records an override for an
    uninstall (bootstrap refuses `--force-unsupported`, `--accept-degraded`,
    `--accept-experimental`, `--accept-mok-enrollment` and
    `--refresh-profile` with `--uninstall`):

    ![The Uninstall screen](../assets/installer/uninstall.svg)

2. If you are connected over the tailnet and pinka joined the node, logging
   the node out ends your session. Uninstall goes on without its terminal;
   connect again another way and read the report.

3. Read the last lines. `reboot needed:` says why the host needs a
   reboot (the initramfs was rebuilt without pinka's nouveau blacklist, a
   Machine Owner Key to delete, WSL's `/etc/wsl.conf` set back): reboot
   then, since uninstall never reboots. `kept backups:` names the kept key
   (see [Open the backups afterwards](#open-the-backups-afterwards)).

4. Do what the lines `afterwards:` name, the first one first. When
   uninstall did not finish, that line says so: see
   [If uninstall did not finish](#if-uninstall-did-not-finish). Then
   [take the kept secrets off the host](#take-the-kept-secrets-off-the-host);
   delete the node in the Tailscale admin console (*Machines*) when pinka
   joined it, since a logout does not take it off the tailnet; and revoke
   the platform's read-only deploy key on its Git host. A locked account
   whose session was open before the lock still runs its processes: end
   them (`sudo pkill -KILL -u <account>`); locking does not end a session.

## If uninstall did not finish

When an item could not be removed or locked (bootstrap ends with
[exit code 81](troubleshoot.md#exit-code-81)), uninstall keeps its own
records: `/etc/pinka` with the machine name and the lab's description, and
`/var/lib/pinka` with the install record and the note of the kept accounts.
Deal with each failed item the report names, then run uninstall again; it
takes the plan from these records and finishes. Only a run in which nothing
before them failed removes them.

Such a run has removed `/opt/pinka`, and with it the `pinka` command, so
run uninstall again from the checkout. On the command line it reads the
machine name from the kept records:

<!-- qa:skip reason="removes the lab from the host" -->
```bash
sudo ./bootstrap/bootstrap.sh --uninstall
```

Its preflight run only reads the host: no finding of it stops the
uninstall. The installer can run it too: start it from the checkout
(`sudo ./bootstrap/bootstrap.sh`, as in
[How to install a lab with the installer TUI](install-with-the-tui.md)).
Its *Preflight* screen checks the default research space, `/srv/pinka`;
the kept lab at, in or above it (`kept_lab`, see
[Install again on this host](#install-again-on-this-host)) does not hold
the screen when it is the only action preflight asks for: go on and choose
*Uninstall pinka from this host*.

## Take the kept secrets off the host

`/var/lib/pinka-kept` holds the restic repository's password and location,
the SFTP key of the backup server and the vault password bootstrap stored
(each when the lab had it), next to the backup server's host keys, the
restic binary, the records and the attestations. The password and the key
grant access to the backups, and the vault password opens the vault that
holds the repository's password. Uninstall keeps them so the backups stay
usable; they should not stay on this host.

1. Copy the directory off the host, as a stream so that no other copy lands
   on its disk:

    <!-- qa:skip reason="runs after the lab was removed" -->
    ```bash
    sudo tar -C /var/lib -cf - pinka-kept | ssh <you>@<safe-host> 'umask 077; cat > pinka-kept.tar'
    ```

    `<you>@<safe-host>` is an account on a machine you trust; removable media
    works as well (`sudo cp -a /var/lib/pinka-kept /media/<stick>/`).

2. Check the copy there (`tar -tvf pinka-kept.tar` lists
   `pinka-kept/backup/secrets/password`), then delete the directory here,
   all but the record of removed accounts:

    <!-- qa:skip reason="deletes the kept secrets" -->
    ```bash
    sudo find /var/lib/pinka-kept -type f ! -path /var/lib/pinka-kept/removed-accounts.json -exec shred -u {} +
    sudo find /var/lib/pinka-kept -mindepth 1 ! -type d ! -type f -delete
    sudo find /var/lib/pinka-kept -mindepth 1 -depth -type d -empty -delete
    ```

    Leave `/var/lib/pinka-kept/removed-accounts.json` on the host. It holds
    no secret: the name, UID, primary group and GID and the home of each
    account uninstall removed, noted before it went. A later install reads it
    and gives new researchers, their primary groups and the groups `pinka`
    and `pinka-admin` (when it creates them) UIDs and GIDs above every one in
    it; a later uninstall keeps those accounts' homes that are still there.

3. On an SSD or a copy-on-write file system (btrfs), `shred` cannot reach
   every old copy of a file. There, also change the repository's password
   from the copy (`restic key passwd`) and replace the SFTP key on the backup
   server. If the copy also holds `password.new`, a change of the password
   stopped, and the repository takes `password`, `password.new` or both: try
   each. If only one opens the repository, change that one. If both do, find
   the key of `password`: run `restic key list` with it, and the line with
   `*` is its key. Remove that key with `restic key remove`, run with
   `password.new`, and then change `password.new`. Leave every other key
   alone: it can belong to another machine.

## Also delete the lab's data

Add `--purge-data` to remove the lab's data as well, and with it the
accounts and groups that own it: `/srv/pinka`, the data of the components
pinka installed (for example `/var/lib/docker`), and the accounts and
groups pinka and the platforms created. Accounts, groups and data go only
together. A Docker or an Incus that pinka installed stays, with its data, while
it holds something that is not pinka's
([What is not pinka's in Docker or Incus](#not-ours)), or does not tell all
that it holds ([Docker](#docker-that-does-not-answer),
[Incus](#incus-that-does-not-answer)). Uninstall asks for the machine name a
second time. The backups stay.

The homes of the researchers stay where they are, also with
`--purge-data`: an administrator can keep anything in a home (a backup
repository, the source of a bind mount, data of a component pinka does not
know), so uninstall never deletes the home of an account in `/etc/passwd`
or anything in one. One rule holds for every path uninstall deletes, the
lab's data, pinka's state, records, configuration and fixed paths
included: the path stays when, as written or with its links resolved, it
is a home, holds one or lies inside one, when a mount point lies at it
or below it in the host's mount table at that moment, or when it is or holds
the data of a Docker, an Incus, a Tailscale or somebody's storage pool that
stays. When the mount table
or `/etc/passwd` cannot be read, every path stays. The one exception is
the home of an account of pinka's or of a platform once this uninstall has
removed that account; not while the account is still there, not when its
removal failed, and not when its name appears more than once in
`/etc/passwd`. An empty or relative home in `/etc/passwd` counts as `/`:
every path stays until that entry is fixed. On the Debian family, only a
package whose purge is known to delete certain paths is purged, and only
when those paths and its configuration files (as dpkg lists them) all pass
the rule; every other package is removed without purging, and the report
lists the packages left with their configuration files. The rpm and pacman
families never purge: their removal keeps changed configuration files as
they are. `/opt/pinka`, where bootstrap's tools live, follows the rule
too, except when this run created it: then it is bootstrap's own working
directory and goes last, never across a mount point. The plan and the
report give the reason for each path that stays.

The plan and the report list each kept home with its path, the UID that
owns it and the UID of the removed account. They print no command: look
inside the home first and remove by hand only what was the account's. The
UID of a removed account becomes free: until the home is gone, an account
created later with that UID owns it.

The rule covers the accounts of packages too. On Debian and Ubuntu, Incus's
package makes `/var/lib/incus` the home of its account `incus`, and that account
stays: so `/var/lib/incus` stays there too, with what is left of a storage pool on a
loop file, `incus-base` is removed without purging, and the group `incus`
stays with its account. When you need nothing in it any more, restart the host
and delete `/var/lib/incus` yourself: until then the next install on this host
stops with
[`leftover_incus_data`](troubleshoot.md#exit-code-30).

Accounts known only through a directory service (LDAP, sssd) and not in
`/etc/passwd` are outside this guarantee: uninstall does not see their
homes. Before `--purge-data` on such a host, check that no such home lies
in the lab's paths (`/srv/pinka`, `/var/lib/pinka`, `/etc/pinka`).

<!-- qa:skip reason="deletes the lab's data" -->
```bash
sudo pinka uninstall --purge-data
```

After an uninstall without it, `pinka` is gone; run it from the checkout,
with the machine name the host was installed as (the state file that
recorded it is gone). Uninstall reads the kept accounts, the groups, the
lab root and its identity from `/var/lib/pinka/kept-accounts.json`. Without the install
record it cannot tell which components pinka installed: name each with
`--remove-component` (`docker`, `incus`, `tailscale`, `nvidia`), or it
stays, with its data, and so do Docker's and Incus's groups (`docker`,
`incus`, `incus-admin`):

<!-- qa:skip reason="deletes the lab's data" -->
```bash
sudo ./bootstrap/bootstrap.sh --uninstall --purge-data --machine <machine> --remove-component docker --remove-component incus
```

`<machine>` is the name this host was installed as; leave out the
components pinka did not install. What happens to Docker and Incus depends on
whether the first uninstall kept them:

- **Still installed:** the component goes with its data, unless it holds
  something that is not pinka's ([below](#not-ours)); Incus's directory stays
  on Debian and Ubuntu, as above.
- **Docker is gone:** its data goes, unless a container or a volume is left in
  it.
- **Incus is gone:** nobody can tell any more what `/var/lib/incus` holds, so
  it stays. If you need nothing in it, restart the host and delete it yourself.

## What is not pinka's in Docker or Incus {#not-ours}

Others on the host may use the Docker or the Incus that pinka installed for
their own work. Uninstall removes pinka's own objects from it, but the
component itself stays, with its packages and its data, with and without
`--purge-data`, while it holds one of these:

| Component | What keeps it |
| --- | --- |
| Docker | a container that is not pinka's, running or not; a volume that no container of pinka's uses |
| Incus | a project that is not pinka's, also an empty one; an instance, a volume or a storage bucket in Incus's own project `default`; a storage pool `pool0` that is not pinka's |

pinka's in Incus are its projects `main` and `build` and its storage pool
`pool0`, when they carry the description pinka gave them, and the personal
projects (`user-<uid>`) of the lab's researchers. Incus makes such a project
for everyone in its group `incus`: that of an account that is no researcher of
the lab is not pinka's. On a host without an install record no personal project
counts as pinka's. A network, an access list or a storage pool of pinka's that
somebody else's work still uses stays too. In Docker, a container is pinka's when
its name begins with `pinka-` or it belongs to one of pinka's Compose projects.

Images, networks and profiles that are not pinka's keep neither component, and
nor do Docker's swarm secrets and build cache, or containers that somebody runs
with containerd alone. When the component goes, they go with its data: save an
image you still need first (`sudo docker image save`, `sudo incus image export`).

The NVIDIA driver and container toolkit that pinka installed go also when Docker
stays: a container of somebody else's that uses the GPU then needs them installed
again.

The plan names what it found. Uninstall looks again right before it removes
anything: when something came after it made its plan, it stops with
[exit code 80](troubleshoot.md#exit-code-80). The installer shows the plan of a
dry run, and the uninstall it starts makes its own: what came between the two stays
as well, and the report names it. To let the component go:

1. Answer no to the plan, and look at what is there:

    <!-- qa:skip reason="only on a host others use too" -->
    ```bash
    sudo docker ps --all
    sudo docker volume ls
    sudo incus project list
    sudo incus list --all-projects
    sudo incus storage volume list pool0 --all-projects
    ```

2. Move what you need to another machine, and delete the rest:

    <!-- qa:skip reason="deletes somebody's work" -->
    ```bash
    sudo docker rm --force --volumes <container>
    sudo docker volume rm <volume>
    sudo incus delete --force --project <project> <instance>
    sudo incus storage volume delete --project <project> <pool> <volume>
    sudo incus storage bucket delete --project <project> <pool> <bucket>
    sudo incus project delete --force <project>
    ```

    `<container>`, `<volume>`, `<instance>`, `<bucket>`, `<project>` and
    `<pool>` are the names the plan gives; it writes an Incus volume or bucket as
    `<pool>/<name>`. `--force` stops what still runs, and `--volumes`
    also deletes the volumes without a name that the container made, which would keep
    Docker too; `incus project delete
    --force` also deletes all the project holds, after a question (empty the
    project first when your Incus does not know the option). Incus's own project
    `default` cannot be deleted: empty it. A storage pool `pool0` that is not
    pinka's goes with `sudo incus storage delete pool0` once nothing uses it.

3. Start the uninstall again.

If you confirmed the plan already, pinka is gone and the component is yours
now: you update it, and its version stays pinned until you remove pinka's lines
from your package manager's pin or lock file. To remove it with pinka's tools all
the same, delete what the report names and run the uninstall from the checkout
with `--remove-component` ([above](#also-delete-the-labs-data)); after
[exit code 81](troubleshoot.md#exit-code-81) the install record is still there, and
the option is left out.

An install of pinka on this host takes a Docker or an Incus that is there for
yours: it changes nothing in Docker's own settings, and asks before it uses the
Incus. After `--purge-data` no note of pinka's storage pool is left. When `pool0`
stayed because somebody's project uses it, take it out of use before that install:
`sudo incus storage show pool0` lists the instances, volumes and profiles that use
it. Move each to another pool (a stopped instance with
`sudo incus move <instance> --project <project> --storage <pool>`) or delete it,
then `sudo incus storage delete pool0`.

When `docker_data_root` puts Docker's data below the lab root, the whole lab root
stays while Docker does, also with `--purge-data`: delete the lab's directories
beside it yourself. The same holds for a storage pool of somebody else's there,
and while an Incus that stays does not say where its storage pools are.

## Docker that does not answer {#docker-that-does-not-answer}

Uninstall asks Docker for its containers, volumes, networks and images. When
Docker does not answer, or one of these questions fails, it may hold something
that is not pinka's. So nothing in it is removed, and Docker and its data stay,
with `--purge-data` too. The plan says which question failed.

1. Answer no to the plan, and start Docker:

    <!-- qa:skip reason="only when Docker does not answer" -->
    ```bash
    sudo systemctl start docker.socket docker.service
    sudo docker ps --all
    ```

    When the second command lists the containers, Docker answers. If not,
    `sudo journalctl -u docker.service` says why.

2. Start the uninstall again.

If you confirmed the plan already, run the uninstall from the checkout again
once Docker answers, as for Incus below: after
[exit code 81](troubleshoot.md#exit-code-81) without `--remove-component`, after
0 with `--remove-component docker`, and only if pinka installed this Docker.

## Incus that does not answer {#incus-that-does-not-answer}

Uninstall asks Incus for its projects, storage pools, instances, volumes,
images, profiles, networks, network ACLs and certificates. When Incus does not
answer, or one of these lists fails, it may hold something that is not
pinka's. So nothing in it is removed, and Incus and `/var/lib/incus` stay,
with `--purge-data` too. When Incus does not say where its storage pools are, the
lab root stays as well: one of somebody else's could be in it. The plan says which
question failed.

1. Answer no to the plan, and start Incus:

    <!-- qa:skip reason="only when Incus does not answer" -->
    ```bash
    sudo systemctl start incus.socket incus.service
    sudo incus list --all-projects
    ```

    When the second command lists the instances, or an empty table, Incus
    answers. If not, `sudo journalctl -u incus.service` says why.

2. Start the uninstall again.

If you confirmed the plan already, run the uninstall from the checkout again
once Incus answers ([above](#also-delete-the-labs-data)). When that run ended
with [exit code 81](troubleshoot.md#exit-code-81), look whether
`/var/lib/pinka/install-record.json` is still there. If it is, it says what pinka
installed: leave `--remove-component` out, it is refused. If it is not, run it with
`--remove-component incus` only if pinka installed this Incus, because that
option removes Incus itself; without it if Incus was there before pinka, and
only pinka's own objects go. Without
the record, uninstall takes no researcher's project (`user-<uid>`) for
pinka's: delete those you do not need first.

If pinka installed this Incus and it cannot be started any more, look into `/var/lib/incus` for what you
still need, for example with the help of its backups. Then remove the
packages whose names begin with `incus` with your package manager, restart
the host, and delete `/var/lib/incus`. A storage pool on a disk of its own
also leaves its LVM volume group `pool0` there (`sudo vgs`). To delete the lab's
data too, run the uninstall with `--purge-data` once more after that.

## The lab root {#the-lab-root}

The first bootstrap run records which directory is the lab root
(`pinka_root`) in the install record: its path, where its symbolic links
lead, whether it is a mount point of its own, and the id of a marker it
writes inside it (`.pinka-lab-root`, root's, mode 0600). From then on,
preflight, every bootstrap run, uninstall and doctor (`lab.root`) check
that the lab root is still that one, before anything changes. When it is
not, they name the path and each difference, and change nothing: no lock,
account, group, home or file. This catches:

- a lab root on a disk of its own whose file system is not mounted (the
  empty directory below the mount point has no marker, and is no mount
  point);
- another file system mounted there;
- a symbolic link in the path that leads somewhere else now;
- a path another account could change, with a symbolic link in it or
  without: every directory on the way to the lab root, and on the way to
  every link's target, must be root's and writable by neither group nor
  others, and every symbolic link on the way must be root's. The problem
  names the directory or the link; a directory on the way that does not
  exist or cannot be looked at is named too. So a lab root below `/tmp`,
  below another account's home, or below any directory another account
  owns or can write to is refused; put it below directories only root can
  change, such as `/srv/pinka`;
- `pinka_root` in the host_vars file changed to another directory.

Preflight reports it as `lab_root` ([exit code 30](troubleshoot.md#exit-code-30)),
a bootstrap run stops before the first change with no override
(`--refresh-profile` does not pass it), and uninstall refuses with
[exit code 80](troubleshoot.md#exit-code-80). Make the recorded lab root
the lab root again (mount its file system, check `/etc/fstab`, or put the
link back). For each directory or link on the way that the problem names,
first check what the directory holds and where the link leads: another
account could have changed them. Then give it to root (`chown -h root`)
and take group's and others' write access from a directory
(`chmod go-w`), but only where no other account needs to write: never
change `/tmp` or another account's home for this, because a lab root
cannot stay below one. A link can instead be removed and made again by
root. Then run it again. A lab root pinka already recorded below `/tmp` or
another account's home stays refused, by bootstrap, doctor and uninstall
alike.

Before pinka has recorded the lab root (a first install, or the first run
of an install made before pinka recorded lab roots), preflight checks the
directories and links on the way that exist already, under the same rule,
and reports `lab_root` before anything changes. A directory on the way
that does not exist yet, also on the way to where a symbolic link leads,
is no problem: the layout role creates it, root's and mode 0755, before
it creates the research space. Only when a `..` follows it, in the path
or in a link's target, is it refused: a lookup cannot pass a directory
that does not exist. When preflight refuses, set `pinka_root` in the
machine's host_vars file below directories only root can change, such as
`/srv/pinka`, and run bootstrap again. A part on the way that preflight
cannot look at stops the run later, in the layout role, after the roles
before it have run: when the role looks for the missing parents or
creates the research space, or at the latest when it records the lab
root (`cannot record the lab root`). Nothing is recorded. A parent of
the lab root that an earlier version of pinka created has the lab root's
group and mode (group `pinka`, 2775) and is refused too; take the group's
write access from it (`chmod go-w`).

A lab root without a marker but with an install record that names it
stays refused until the marker is back. Write it again only when you know
the directory is the lab's: the marker was deleted by hand, or you
restored the lab onto a new disk at the same path. First print what the
record names and what is mounted at the recorded path:

<!-- qa:skip reason="needs an install record" -->
```bash
sudo python3 -c 'import json; print(json.load(open("/var/lib/pinka/install-record.json"))["lab_root"])'
sudo findmnt --target "$(sudo python3 -c 'import json; print(json.load(open("/var/lib/pinka/install-record.json"))["lab_root"]["real"])')"
```

Go on only when `findmnt`'s TARGET is the recorded `real` path exactly when
`mount_point` is true, and its FSTYPE and SOURCE are the recorded `mount`'s
(for a new disk, the SOURCE differs: check that the restored data is there
first). Then write the marker from the recorded id into the recorded path.
The command stops when the path's symbolic links lead elsewhere than
recorded or a file is at the marker's name already; it creates the marker
as root's, mode 0600, never through a link:

<!-- qa:skip reason="changes the lab root" -->
```bash
sudo python3 -c 'import json, os, sys; r = json.load(open("/var/lib/pinka/install-record.json"))["lab_root"]; os.path.realpath(r["path"]) == r["real"] or sys.exit("the links lead elsewhere than recorded"); m = os.path.join(r["real"], ".pinka-lab-root"); os.path.lexists(m) and sys.exit(m + " is there: check it, move it away, then run this again"); fd = os.open(m, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600); os.write(fd, (json.dumps({"schema_version": 1, "id": r["id"]}) + "\n").encode()); os.close(fd)'
```

A marker in the research space without an install record that names it
belongs to a lab an uninstall kept there: preflight refuses it as
`kept_lab`, as below.

A host installed before this check has no identity recorded: the next
bootstrap run records it, as the lab root is then, so make sure the lab
root's file system is mounted for that run. Until then nothing is
refused, and an uninstall locks the lab root as it finds it: if its file
system was not mounted, the lock is on the empty mount point; lock the lab
root yourself once it is mounted (`chown root:root`, `chmod 0700`,
`setfacl -b`).

An uninstall with `--purge-data` marks the lab root's identity as being
purged (in the install record and in the kept-accounts note) right before
it deletes it, and does the same for a lab root kept elsewhere. An
uninstall interrupted after that finishes when run again with
`--purge-data`; without it, it is refused. Until it has finished, preflight
refuses an install and a bootstrap run and doctor refuse the lab root. If
the recorded identity is marked so, never write a marker by hand: finish
the uninstall. A lab root that is a file system of
its own is not deleted (nothing across a mount point): its data and its
marker stay, and a later install there is refused as `kept_lab` until you
move or delete that data yourself and remove the marker on purpose.

### Another lab root after a reinstall

An install with another `pinka_root` than the lab an uninstall kept
leaves the old lab root as kept data. Bootstrap names it when it starts,
doctor's `lab.root` lists it, nothing writes into it, and new researchers
get UIDs and GIDs above those of the accounts kept with it. Preflight
refuses a research space at it, inside it or above it (`kept_lab`), also
after later installs and uninstalls without `--purge-data`. Uninstall keeps it, and `--purge-data` deletes it,
under the same rule as the other data (nothing across a mount point, no
home of an account in `/etc/passwd`), and, when that install recorded an
identity, only while it is still that lab root (its marker, its mount) or
an interrupted `--purge-data` was deleting it; otherwise it stays, named in
the plan. A lab root kept before this check
existed has no identity and is deleted by its path. An uninstall with
`--purge-data` of the later install also stops tracking a kept lab root it
could not delete (a file system of its own): its data and marker stay,
and an install there is refused as `kept_lab`.

## Install again on this host

Nothing takes the kept data over yet: an install into the kept lab root
would start on part of the old data with new secrets. Preflight refuses
it (`kept_lab`, [exit code 30](troubleshoot.md#exit-code-30)) while the
lab root that `/var/lib/pinka/kept-accounts.json` names exists and the
research space the install would use (`pinka_root` in the machine's
host_vars file, the installer's *Research space*) is that directory, lies
inside it or holds it, also with symbolic links followed. A restore is
refused the same way. Either way forward ends the refusal:

- To bring the lab back from its backups, restore it into the research
  space it had: a restore puts the files back below the research space it
  is given, where the backups found them.

    1. Move the kept lab root out of the way, for example
       `sudo mv /srv/pinka /srv/pinka.kept`. When the lab root is a
       symbolic link, move the directory it leads to and remove the link.
       When it is a file system of its own, unmount it (and remove its line
       from `/etc/fstab`) and remove the empty mount point. Preflight
       refuses while anything is at the lab root's path, an empty directory
       or a newly mounted file system included.
    2. Check that `pinka_root` in the machine's host_vars file names the
       kept lab root.
    3. Restore as in [Restore a snapshot](backup-and-restore.md#restore-a-snapshot)
       with that host_vars file
       (`sudo ./bootstrap/bootstrap.sh --machine <machine> --restore`). The
       restore writes the lab to the file system that holds the lab root's
       parent directory: it needs room there for the whole lab, and for the
       moved directory as well where that stayed on it. For an SFTP
       repository the run creates a new key when the host has none: it
       stops where it lists the snapshots; authorize the key it printed, as
       in [Configure the repository](backup-and-restore.md#configure-the-repository),
       then run the restore again.
    4. Once the restored lab is verified, delete the moved directory.
       Nothing names it any more; only its own lock (root:root 0700, where
       uninstall could set it) keeps the accounts out of it.

- To delete the kept data on purpose, uninstall again with `--purge-data`
  from the checkout ([Also delete the lab's data](#also-delete-the-labs-data)):
  that removes the lab root together with the kept accounts and groups.
  For a lab root that is a symbolic link it removes the link: delete the
  directory it leads to as well.

If the uninstall did not finish, finish it first
([If uninstall did not finish](#if-uninstall-did-not-finish)).

An install on this host takes the kept accounts and groups over from
`/var/lib/pinka/kept-accounts.json` (each that still has its noted UID or
GID): they are pinka's again, and the play names them. The lock of an
account the lab names again is undone as noted, right before the account
is managed: infra's accounts and the researchers in `researchers`
(`users_groups`), and the accounts of the platform it deploys. The login
shell and the expiry come back as they were, and the password is unlocked
only where uninstall locked it. A kept account the lab no longer names (a
researcher left out of `researchers`, a replaced platform's account)
stays locked: add it again to bring it back, or remove it with a later
uninstall with `--purge-data`. A researcher named again gets that account
back as it was, with its home, its password and its keys: give a new
person a new name. An account whose lock someone changed since is left as
it is. The note counts only as a regular file of root's that
nobody else can write: the install stops at another one, and uninstall
ignores it with a warning.

## Open the backups afterwards

Uninstall never deletes the backups, and keeps what opens them in
`/var/lib/pinka-kept` (root only, also with `--purge-data`): the
repository's location, its password and the SFTP key, the backup server's
host keys and the restic binary they were written with.
`/var/lib/pinka-kept/README.txt` repeats these commands; run them before you
[take the kept secrets off the host](#take-the-kept-secrets-off-the-host), or
from the copy:

<!-- qa:skip reason="runs after the lab was removed" -->
```bash
sudo env RESTIC_REPOSITORY_FILE=/var/lib/pinka-kept/backup/secrets/repository \
  RESTIC_PASSWORD_FILE=/var/lib/pinka-kept/backup/secrets/password \
  /var/lib/pinka-kept/backup/restic snapshots
```

For an SFTP repository, add
`-o sftp.args='-i /var/lib/pinka-kept/backup/secrets/ssh_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/var/lib/pinka-kept/backup/config/known_hosts'`
before `snapshots`. The public halves of the platforms' signing keys stay in
`/srv/pinka/shared/signing-keys/`.

## Uninstall from a host without an install record

On a host whose install never wrote a record (an install interrupted early,
or one from before the record existed), uninstall removes only what carries
pinka's names, and keeps Docker Engine, Incus, Tailscale and an NVIDIA
driver with the reason "origin unknown". Others may use the
names of pinka's Incus storage pool (`pool0`) and projects (`main` and
`build`) too, so each of these goes only when it carries the description
pinka gave it, a project with what it holds; the plan lists any other as
kept. Name each component pinka installed
to remove it too. One that holds something that is not pinka's, a personal
project (`user-<uid>`) in Incus included, stays all the same, with its data:
the plan names what it found, and the component goes once you have deleted
that yourself ([What is not pinka's in Docker or Incus](#not-ours)):

<!-- qa:skip reason="removes components from the host" -->
```bash
sudo ./bootstrap/bootstrap.sh --uninstall --machine <machine> --remove-component docker --remove-component incus
```

`<machine>` is the name the host was installed as. `--remove-component`
takes `docker`, `incus`, `tailscale` or `nvidia`, and is refused on a host
with a record, which already says what pinka installed.

## Read the report

Every run that removed something writes a report, readable by root only:

<!-- qa:run env=E2 -->
```bash
sudo ls -t /var/log/pinka-uninstall/
```

The newest file lists every item of the plan with its result: `removed`,
`restored`, `locked`, `kept` (with the reason), `already_gone` or `failed`; and
`reboot_needed` with its `reboot_reasons`, `backup_access` (where the kept
key is) and `follow_ups` (what to do outside the host). `--json`
prints the plan (with `--dry-run`) or the report on standard output
instead. Bootstrap ends with exit code 0 when everything went as planned,
[80](troubleshoot.md#exit-code-80) when uninstall was refused or not
confirmed (nothing was removed), and [81](troubleshoot.md#exit-code-81) when
items could not be removed or locked.

## Verify the result

Uninstall can run again at any time: what is already gone is reported as
such. After a complete uninstall, `pinka` itself is gone; from the checkout,
a dry run finds nothing left to remove, restore or lock:

<!-- qa:skip reason="runs after the lab was removed" -->
```bash
sudo ./bootstrap/bootstrap.sh --uninstall --dry-run
```

```text title="Output (the plan's last line, for example)"
0 to remove, 0 to restore, 0 to lock, 33 kept.
```

The kept items are the lab's data, its locked accounts and groups and their
note, the two log directories and `/var/lib/pinka-kept`.
