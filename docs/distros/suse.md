---
title: SUSE family (openSUSE and SLES)
type: explanation
audience: [operator]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Sources, holds, updates, firewall, MAC and NVIDIA notes for openSUSE Leap, openSUSE Tumbleweed and SLES.
---

# SUSE family

The `suse` family covers openSUSE Leap 15.6 and 16.0 and openSUSE Tumbleweed
(`tested`), and SLES (experimental). Tumbleweed is a rolling release. The
[support matrix](../support-matrix.md) has the details.

## Package sources and pins

| Component | Source |
| --- | --- |
| Docker Engine, Compose, buildx | the distribution's repositories (`docker`, `docker-compose`, `docker-buildx`) |
| NVIDIA Container Toolkit | NVIDIA's rpm repository, added with zypper |
| Incus | Leap 15.6: the distribution's Backports; Tumbleweed: the distribution's, the newest; Leap 16.0 has no Incus package, so a full or lab node stops at the Incus role |
| Tailscale | Tailscale's rpm repository |
| NVIDIA driver | Leap 16.0: openSUSE's signed open kernel module from the distribution's repositories and NVIDIA's compute packages from NVIDIA's repository; see [NVIDIA driver](#nvidia-driver) |

On SLES, and on any other distribution that takes this family's sources
through `ID_LIKE`, the vendor repositories (Tailscale, the NVIDIA Container
Toolkit) use the pins of the Leap release with the same version, but the
distribution's own repositories have not been read: Docker, Incus and the
NVIDIA driver, which come from them there, stop as unverified until they
are. Only openSUSE's own are verified: Leap's are read by the lock tools,
and Tumbleweed's package names were checked.

Repository keys are imported explicitly with `rpm --import` after their
fingerprint has been checked, before the repository is added; Pokus Infrastructure (pinka) never
uses `zypper --gpg-auto-import-keys`. Leap releases are pinned under
`opensuse-leap-<version>` in `versions.lock.yml`; Tumbleweed is not pinned
(see below). Details: [Component sources](../reference/component-sources.md).

## Holds and updates

- **Holds:** `zypper addlock` for every pinka-managed package.
- **Automatic updates (Leap):** `pinka-security-patch.timer` runs
  `zypper --non-interactive patch --category security` daily without a
  reboot.
- **Tumbleweed:** packages are installed at their current version, held, and
  their versions recorded in the fingerprint. There are no automatic updates;
  update with `pinka update-host`, which keeps the holds and shows the
  fingerprint difference. Results are comparable only within one fingerprint.

## Firewall and MAC

- **Firewall:** firewalld is active by default on openSUSE; Pokus Infrastructure adds the
  `pinka-tailnet` zone as on the [Red Hat family](redhat.md#firewall-and-selinux).
- **MAC:** AppArmor on Leap 15.6; newer installations may use SELinux.
  Preflight records which one is active; with SELinux the `mac` role labels
  the research space as on the Red Hat family (its package names on openSUSE
  are being verified).

## NVIDIA driver

`install_nvidia_driver: auto` is `tested` on this family. On Leap 16.0 it
installs openSUSE's signed open kernel module package from the
distribution's repositories and NVIDIA's compute packages from NVIDIA's
repository for openSUSE, each at the version the lock pins. The kernel
module package is built for one kernel and loads only into a kernel build
that provides every kernel symbol it uses: the lock names the oldest
`kernel-default` build from which on every build does
(`nvidia_driver_kernels`), and bootstrap stops with exit code 77, before it
installs anything, when the running kernel (the package that provides its
`kernel-uname-r`) is another package or an older build; boot a
`kernel-default` of that build or later (update it with zypper and reboot
into it) and run bootstrap again. The lock tools check the signature of
NVIDIA's `repomd.xml`; zypper's own check of it follows the host's
`/etc/zypp/zypp.conf` (`repo_gpgcheck`), which pinka does not change; pinka
turns `gpgcheck` on for its repositories. The packages' own scripts change
the boot configuration and undo it on removal: `nvidia-common-G06` adds
`rd.driver.blacklist=nouveau` to the kernel command line (`pbl`) and a
tmpfiles file, and the kernel module package rebuilds the initrd. Bootstrap
stops with exit code 77 and asks you to install the driver yourself on Leap
15.6 (its signed kernel module has no build of the pinned driver release),
on Tumbleweed (the kernel module and NVIDIA's packages come from two
repositories that move apart, so the newest of each may not match), and on
SLES and the other distributions above. The initramfs is rebuilt with
`dracut`; Secure Boot uses the MOK flow.

## Known issues

- Incus has no package on Leap 16.0, and the repositories of SLES and of
  other distributions that take this family's sources have not been read;
  the play refuses unverified entries rather than guessing.
