---
title: How to configure the firewall backend and SELinux
type: how-to
audience: [operator]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Choose the firewall backend, open SSH on an extra interface, inspect pinka's rules, and work with SELinux enforcing.
---

# How to configure the firewall backend and SELinux

Pokus Infrastructure (pinka) applies one firewall policy with the backend the host already uses:
SSH (and the Grafana serve port, if enabled) only on `tailscale0`, DHCP and DNS
from Incus instances to the host, and nothing else inbound. It only ever
changes its own table, zone or rules. This guide shows how to choose the
backend, allow SSH on another interface, inspect the result, and keep SELinux
enforcing.

!!! note "Prerequisites"
    - A provisioned lab host and an admin account on it.
    - The infra checkout bootstrap ran from.
    - For a different backend: that firewall manager installed and enabled.

!!! warning "Do not flush other tables"
    Never flush the ruleset or tables owned by Docker, Incus, firewalld or
    ufw (`nft flush ruleset`, `iptables -F`): it breaks container networking
    and the lab's isolation until the services restart.

## Choose the backend

1. See which backend preflight detected:

    <!-- qa:run env=E2 -->
    ```bash
    jq .firewall /etc/pinka/host-profile.json
    ```

    `active_manager` is the firewall manager that was running (`firewalld`,
    `ufw` or `null`); `backend` is what Pokus Infrastructure uses with
    `firewall_backend: auto`: firewalld if active, else ufw if active, else
    pinka's own nftables table. ufw counts as active when `sudo ufw status` says
    so and `systemctl is-enabled ufw` says `enabled`, so that it filters after
    the next boot too. Ubuntu starts `ufw.service` on every host, but ships ufw
    turned off.

2. To use another backend, set it in
   `ansible/inventory/host_vars/<machine>.yml`, and to accept SSH on an
   interface besides `tailscale0` (for example a management network), list it:

    <!-- qa:skip reason="example of a host_vars file" -->
    ```yaml
    firewall_backend: nftables
    ssh_extra_allowed_interfaces: [<interface>]
    ```

    `<machine>` is this host's host_vars name and `<interface>` a network
    interface name from `ip link`.

3. Apply the firewall role, and let doctor know the backend:

    <!-- qa:skip reason="provisions the lab host" -->
    ```bash
    sudo ./bootstrap/bootstrap.sh --machine <machine> --tags firewall,doctor
    ```

    `<machine>` is this host.

## Turn ufw or firewalld on later

If you turn on a firewall manager after the lab was installed, both filter:
pinka's table keeps the lab closed as before, and the new one also drops what
it has no rule for, such as DHCP and DNS for targets. Doctor reports it
(`network.firewall`).

1. Allow your own SSH access first, if it does not come over the tailnet (for
   ufw: `sudo ufw allow in on <interface> to any port 22 proto tcp`), then turn
   the manager on, also for the next boot (for ufw: `sudo ufw enable` and
   `sudo systemctl enable ufw`).
2. Run bootstrap again. It puts the lab's rules into that firewall and removes
   the table `inet pinka_filter`:

    <!-- qa:skip reason="provisions the lab host" -->
    ```bash
    sudo ./bootstrap/bootstrap.sh --machine <machine> --tags firewall,doctor
    ```

`<interface>` is the interface you log in through and `<machine>` this host.
When you turn the manager off again, the same command brings pinka's table back.
Until it has run, the lab has no firewall, so run it right away.

## Inspect the rules

Each backend shows pinka's part with its own tool:

| Backend | Command | What you should see |
| --- | --- | --- |
| nftables | `sudo nft list table inet pinka_filter` | input policy `drop`, `tcp dport { 22 }` on `tailscale0` |
| firewalld | `sudo firewall-cmd --zone=pinka-tailnet --list-all` and `--zone=pinka-run` | interface `tailscale0`, port `22/tcp`; interface `r-+` with the services `dhcp`, `dhcpv6`, `dns` |
| ufw | `sudo ufw status verbose` | `22/tcp on tailscale0 ALLOW IN` and DHCP/DNS rules on `r-+`, all with comment `pinka` |

On every backend, `sudo nft list table inet pinka_access_guard` shows the
access guard: empty unless something that was reachable before pinka was
closed with the owner's consent, then one `drop` rule per closed listener
and for the install's access path once it closed
([Access to the host](install-next-to-existing-components.md#access-to-the-host)).

Run networks (`r-*`) only get DHCP and DNS from the host; the build bridge
and the researchers' bridges (`incusbr-*`) are trusted as Incus documents.
On every backend `pinka-docker-incus-compat.service` keeps Incus bridges
working next to Docker by adding `ACCEPT` rules to Docker's `DOCKER-USER`
chain. How runs are kept apart is explained in
[How benchmark targets are isolated](../explanation/target-isolation.md).

## Work with SELinux enforcing

On Fedora, RHEL-compatible and some openSUSE hosts SELinux stays enforcing;
Pokus Infrastructure never switches it to permissive. The `mac` role adds persistent file
contexts for the research space (`state/` writable by containers, `models/`
and `services/` read-only for containers) and relabels it.

1. Check the mode and the pinka labels:

    <!-- qa:run env=E2 -->
    ```bash
    getenforce
    sudo semanage fcontext -l | grep /srv/pinka
    ls -Zd /srv/pinka/state /srv/pinka/models
    ```

2. If a lab service fails with a permission error, look for denials from the
   last minutes instead of disabling SELinux:

    <!-- qa:run env=E2 -->
    ```bash
    sudo ausearch -m avc -ts recent
    ```

    Report denials that name a pinka path or container; files you copied into
    the research space by hand may need `sudo restorecon -R /srv/pinka`.

    `sudo pinka doctor --smoke` fails on every denial recorded since its
    first throwaway target was started (the check
    [`selinux.avc`](fix-doctor-checks.md#check-selinux-avc)).

## Verify the policy

From another device in the tailnet, SSH to the host's tailnet name works;
from the local network, the host's LAN address does not accept SSH (unless
you listed that interface):

<!-- qa:skip reason="runs on a second machine" -->
```bash
ssh <user>@<machine>
ssh -o ConnectTimeout=5 <user>@<lan-address>
```

`<user>` is your account, `<machine>` the host's tailnet name and
`<lan-address>` its address on the local network. The first command logs you
in; the second times out. On a shared host, or while the install's access
path is still open, the second may still log you in: what was reachable
before pinka stays reachable until it is closed with consent.
