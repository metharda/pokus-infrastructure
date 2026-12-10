---
title: Red Hat family (Fedora, RHEL and compatibles)
type: explanation
audience: [operator]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Sources, holds, updates, firewall, SELinux and NVIDIA notes for Fedora, RHEL, AlmaLinux, Rocky Linux, CentOS Stream and Oracle Linux.
---

# Red Hat family

The `redhat` family covers Fedora (the current and the previous release),
RHEL, AlmaLinux, Rocky Linux and CentOS Stream 9 and 10 (all `tested`), and
Oracle Linux (experimental). RHEL-compatible major 8 is unsupported: it boots
with cgroup v1 by default. The [support matrix](../support-matrix.md) has the
details.

## Package sources and pins

| Component | Source |
| --- | --- |
| Docker Engine, Compose, buildx | Docker's rpm repositories: `linux/fedora` on Fedora, `linux/centos` on RHEL-compatible releases |
| NVIDIA Container Toolkit | NVIDIA's rpm repository |
| Incus | Fedora: the distribution's repositories (`updates` first); RHEL-compatible releases: none (no Incus build in EPEL or Zabbly for EL 9 and 10), so a full or lab node stops at the Incus role |
| Tailscale | Tailscale's rpm repository |
| NVIDIA driver | RHEL-compatible releases: NVIDIA's CUDA repository, compute packages only, with `dkms` from EPEL; Fedora: RPM Fusion `akmod-nvidia` (community repository, not verified yet) |

All RHEL-compatible releases share the release keys `el-9` and `el-10` in
`versions.lock.yml`. Repository keys are imported with `rpm --import` after
their fingerprint has been checked, and every repository has `gpgcheck=1`.
Details: [Component sources](../reference/component-sources.md).

## Holds and updates

- **Holds:** `dnf versionlock` (the plugin is installed by the `pkg` role).
- **Automatic updates:** `dnf-automatic` with `upgrade_type = security`,
  `reboot = never`, and `exclude = kernel*` on bare metal unless
  `allow_kernel_updates` is `true`. Fedora is a fast-moving release model:
  move to a new Fedora release with `pinka update-host` and expect the
  fingerprint to change.

## Firewall and SELinux

- **Firewall:** firewalld, which is active by default on this family. Pokus Infrastructure (pinka)
  adds the zone `pinka-tailnet` for `tailscale0` and puts the image build
  bridge into the `trusted` zone; Docker's own `docker` zone is left alone.
- **SELinux stays enforcing.** The `mac` role installs
  `policycoreutils-python-utils` and `container-selinux`, adds persistent file
  context rules for the research space, and runs `restorecon` when they
  change. See [How to configure the firewall backend and SELinux](../how-to/firewall-and-selinux.md).

## NVIDIA driver

`install_nvidia_driver: auto` is `tested`, not `supported`, on this family.

On the RHEL-compatible releases it installs the open kernel module built by
DKMS (`kmod-nvidia-open-dkms`) and the CUDA driver without the graphics
stack (`nvidia-driver-cuda` and the packages it requires) from NVIDIA's CUDA
repository, and `dkms` from EPEL, each at the version the lock pins; dnf
takes only these packages from the two repositories (`includepkgs`). DKMS
builds the module for the running kernel only, so the same dnf transaction
installs the development package of the running kernel at its version
(`kernel-devel-matched`, or the variant's: `kernel-64k-devel-matched`,
`kernel-debug-devel-matched`, `kernel-rt-devel`, `kernel-rt-debug-devel`)
with the kernel packages excluded: dnf fails rather than install another
kernel. A kernel of another variant stops with exit code 77. The development
package is not held, and uninstall removes it with the driver. A `dkms`
that was installed before pinka stays at its own version, neither pinned
nor held; dnf fails if it is older than the module needs (3.1.8).
EPEL's `dkms` requires `kernel-devel-matched` whenever the standard
`kernel-core` is installed, so on a host that runs another variant and also
has the standard kernel installed, dnf may add the development package of
an installed standard kernel as well (never a kernel). Oracle Linux and the
other distributions that take this family's sources through `ID_LIKE` stop
with exit code 77 and ask you to install the driver yourself: the
development packages above are those of the kernels of RHEL and its
rebuilds, not Oracle Linux's UEK.

On Fedora it would use RPM Fusion's `akmod-nvidia`, which needs
`--allow-community-repos`; that method is not verified yet, so bootstrap
stops with exit code 77 and asks you to install the driver yourself
(`install_nvidia_driver: manual`). The initramfs is rebuilt with `dracut`.

The driver's packages change the boot configuration themselves, and undo it
when they are removed: `nvidia-kmod-common` runs `nvidia-boot-update`, which
adds the options that keep `nouveau` from loading to the kernel command line
of every boot entry. `nvidia-persistenced` creates the system account and
group `nvidia-persistenced`, which the package's removal leaves; uninstall
removes them with the driver when the install record names the package as
pinka's, and otherwise keeps them and names the account in its plan.

## Known issues

- NVIDIA's own repository file for the container toolkit sets `gpgcheck=0`.
  Pokus Infrastructure configures the repository with `gpgcheck=1`, so unsigned packages
  are refused.
- Minimal images may lack the `dnf` Python bindings for the interpreter
  Ansible uses; ansible-core switches to the system interpreter for package
  tasks, which the distribution provides.
