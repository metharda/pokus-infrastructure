---
title: How to add, remove or lock a researcher
type: how-to
audience: [operator]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Add a researcher account, rotate an SSH key, or lock a researcher who left, on a provisioned lab host.
---

# How to add, remove or lock a researcher

Researcher accounts, their groups and their SSH keys are managed by the
`users_groups` role from two inputs on the lab host: the `researchers` list in
the machine's host_vars and one public key file per researcher. Changing
either and re-running bootstrap for that role applies the change. Accounts are
never deleted: a researcher who leaves is locked and their files are kept.

!!! note "Prerequisites"
    - A provisioned lab host and an admin account on it (member of `pinka-admin`).
    - The researcher's SSH public key (for a new researcher or a key rotation).
    - The checkout that bootstrap runs from.

!!! warning "Keys and names stay on the host"
    Key files and the real researcher list are installation data. They live
    only in the lab's own configuration (`users/*.pub` and
    `ansible/inventory/host_vars/<machine>.yml` are excluded by `.gitignore`)
    and are never committed to the public project.

## Add a researcher

!!! tip "Shortcut"
    `sudo pinka user add <name> --key-file <key-file>` (with `--admin` for
    sudo) does steps 1 and 2 and prints the command of step 3. It needs the
    `researchers` list written with one `{name: ...}` entry per line, as below,
    and never changes the host itself.

1. Copy the researcher's public key into the infra checkout, one file per
   researcher (it may hold several keys, one per line):

    <!-- qa:skip reason="changes the lab host's configuration" -->
    ```bash
    cd <checkout>
    sudo install -m 0644 <key-file> users/<name>.pub
    ```

    `<checkout>` is the checkout bootstrap runs from, `<key-file>`
    the key you received, and `<name>` the new account name (lowercase letters
    and digits).

2. Add the researcher to `researchers` in
   `ansible/inventory/host_vars/<machine>.yml`. The list in host_vars replaces
   the default list completely, so it must contain every researcher:

    <!-- qa:skip reason="example of a host_vars file" -->
    ```yaml
    researchers:
      - {name: researcher1, admin: true, shell: /bin/bash, keys_file: users/researcher1.pub}
      - {name: researcher2, admin: false, shell: /bin/bash, keys_file: users/researcher2.pub}
      - {name: <name>, admin: false, shell: /bin/bash, keys_file: users/<name>.pub}
    ```

    `<name>` is the account name from step 1; `<machine>` is the name you pass
    to bootstrap with `--machine`. Set `admin: true` only for researchers who
    need sudo, and give each of them a password afterwards (see
    [Give an admin a password for sudo](#sudo-password)).

3. Apply the accounts and create the researcher's directory:

    <!-- qa:skip reason="provisions the lab host" -->
    ```bash
    sudo ./bootstrap/bootstrap.sh --machine <machine> --tags users_groups,layout
    ```

    `<machine>` is the name of this lab host's host_vars file.

    On a host an earlier uninstall removed accounts from (with
    `--purge-data`), `/var/lib/pinka-kept/removed-accounts.json` names their
    UIDs and GIDs. A new researcher and their primary group then get the next
    free UID and GID above every one in it (and at least 1000), and so do the
    groups `pinka` and `pinka-admin` when bootstrap creates them. A new
    researcher whose name is already a group's is refused (its primary group
    could not get such a GID): remove or rename that group first (also when
    an earlier, interrupted bootstrap created it). The record
    must be root's own, writable by root only and well formed, or bootstrap
    stops before it changes anything.

4. Tell the researcher how to name their Incus instances
   ([How to connect to the lab](connect.md#name-your-instances)). Every
   target that is a container can read the name of each running instance, those
   in the researchers' own projects included, and the project's name,
   `user-<uid>`. A name that speaks of a scenario, a fault or a test could
   tell a target what is being measured. pinka neither hides the names nor
   checks them.

## Give an admin a password for sudo {#sudo-password}

A researcher with `admin: true` may use `sudo`, which asks for the account's
own password. Bootstrap creates the accounts without one: they log in with
their SSH keys. So the host's administrator sets it once, from an account
that can use `sudo` already, such as the one the host was installed with:

<!-- qa:skip reason="sets a password on the lab host" -->
```bash
sudo passwd <name>
```

`<name>` is the researcher's account. Agree on the password with them in
person, or let them type it. Later runs of bootstrap leave it as it is, and it
opens no login over SSH, which accepts keys only.

## Rotate a researcher's SSH key

`sudo pinka user keys <name> --key-file <key-file>` replaces the key file
for you. Either way, replace the key file and apply the role again. The file is the only source of
the account's `authorized_keys`: a key that is no longer in the file is
removed from the host.

<!-- qa:skip reason="changes the lab host's configuration" -->
```bash
sudo install -m 0644 <key-file> users/<name>.pub
sudo ./bootstrap/bootstrap.sh --machine <machine> --tags users_groups
```

`<key-file>` is the new key, `<name>` the account and `<machine>` this host.

## Lock a researcher who left

!!! tip "Shortcut"
    `sudo pinka user remove <name>` does step 1 and prints the command of
    step 2.

1. In `ansible/inventory/host_vars/<machine>.yml`, remove the researcher from
   `researchers` and add the name to `researchers_removed`:

    <!-- qa:skip reason="example of a host_vars file" -->
    ```yaml
    researchers_removed: [<name>]
    ```

    `<name>` is the account to lock; `<machine>` is this host. The role
    refuses, before anything changes, a name of one of the lab's own
    accounts or groups (infra's or the active platform's), `root` and any
    account of UID 0, and an account the install record lists as existing
    before pinka (unless the record knows it as pinka's, a researcher kept
    by an earlier uninstall). On a host whose install record is legacy
    (written before the record existed), pinka cannot tell which accounts
    it created, so `researchers_removed` takes only names this run also
    lists in `researchers`. A record written again after it was lost lists
    every account then on the host as existing before pinka, so none of
    them can be locked this way. Lock any other account by hand, as root:

    <!-- qa:skip reason="locks an account on the lab host" -->
    ```bash
    usermod -L -e 1 -s /usr/sbin/nologin <name>
    ```

    `<name>` is the account to lock: password locked (`-L`), expired
    (`-e 1`), no login shell (`-s`), as uninstall locks one.

2. Apply the role:

    <!-- qa:skip reason="provisions the lab host" -->
    ```bash
    sudo ./bootstrap/bootstrap.sh --machine <machine> --tags users_groups
    ```

    `<machine>` is this host. The account's password is locked, its shell set
    to `nologin`, the account expired, and it is taken out of `pinka-admin`.
    Its home directory and `/srv/pinka/users/<name>/` are kept; move or
    archive them yourself if your data policy requires it.

## Verify the change

Check the account; for a new researcher the groups include `pinka`, for an
admin also `pinka-admin`, and never `docker` or `incus-admin`:

<!-- qa:run env=E2 -->
```bash
id <name>
sudo passwd -S <name>
```

`<name>` is the account you changed. The second field of the `passwd -S`
output is `P` (`PS` on some distributions) for an admin with a password, and
`L` (`LK`) for an account without one and for a locked researcher. For a new or rotated key,
the researcher should now be able to log in with `ssh <name>@<machine>` over
the tailnet, where `<machine>` is the host's tailnet name.
