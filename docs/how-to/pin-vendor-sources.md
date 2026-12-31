---
title: How to pin the vendor sources
type: how-to
audience: [developer]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: As a maintainer, pin the repository keys of Zabbly, Tailscale, openSUSE, Fedora, EPEL and NVIDIA's driver repositories, the apt and rpm packages of the vendor and distribution repositories and of the NVIDIA driver, the DCGM exporter image, the lab images' sizes, the Incus base images, the GPU list of the NVIDIA driver, the oldest kernel of openSUSE's kernel module package and GitHub's SSH host keys with make lock-pins, review its output and land the change only after the full gate and CI pass.
---

# How to pin the vendor sources

`make lock-pins` reads the sources that `versions.lock.yml` cannot verify
from its own data, checks them and prints their pins in the lock's format.
Only a maintainer runs it, when pinning or upgrading these sources; users
and bootstrap never do. It reads public URLs and prints; it installs nothing
and changes no file. It covers:

- **The Zabbly and Tailscale repository keys.** Each key is downloaded from
  every URL the lock lists for it, and its primary key fingerprint is
  computed; every URL must carry the same single key. The output names where
  each fingerprint was taken from and what it was checked against: the
  fingerprint Zabbly publishes in its README on GitHub, and the key that
  keyserver.ubuntu.com returns for that fingerprint (which shows that the
  key was published there, not who owns it). Tailscale publishes its
  fingerprint nowhere apart from the key files, which the output says.
- **The distributions' and the NVIDIA driver repositories' keys**, in the
  same way: openSUSE's (Leap's repositories), SUSE's (Leap 15.6's updates
  from SUSE Linux Enterprise) and openSUSE Backports', Fedora's and EPEL's
  of each release, and NVIDIA's for its CUDA repositories of RHEL 9 and 10
  and its openSUSE repository. SUSE's fingerprint is compared with SUSE's
  security keys page, Fedora's and EPEL's with the Fedora Project's security
  page. For openSUSE's, openSUSE Backports' and NVIDIA's no publication that
  the tool can read is known (openSUSE's page of its keys refuses automated
  reads), which the output says, as it does where keyserver.ubuntu.com
  holds no copy.
- **The packages of every apt release the lock pins** whose component comes
  from a vendor repository (Docker, the NVIDIA Container Toolkit, Incus from
  Zabbly, Tailscale), from the repository layout in
  `ansible/component-sources.yml`: the repository's `InRelease` must carry a
  valid signature of its key (checked with `gpgv` and that key alone; the
  Zabbly and Tailscale keys above, Docker's and the Toolkit's as the lock
  pins them, their fingerprints checked), name the components the layout
  uses, and list each package index with the hash it states (SHA256, or
  SHA512 where only that is stated; fetched by its hash first where the
  release file says `Acquire-By-Hash`, as apt does). Only the text gpgv
  verified is read, and a release file whose `Valid-Until` has passed is
  refused, naming the date. The
  newest version of each package the component installs is read for x86_64
  and aarch64, from every component the layout names (the Toolkit's flat
  repository has one release file per architecture; a flat repository with
  one index for every architecture counts each architecture's packages and
  those of `all`). A package whose two
  versions are the same gets one version; where they differ (Zabbly builds
  each architecture separately), the output prints
  `{x86_64: <version>, aarch64: <version>}`, a version per architecture, of
  which the play installs the host's, and says so.
- **The packages of every rpm release the lock pins** (`fedora-<n>`,
  `el-<n>`, `opensuse-leap-<version>`), for x86_64 and aarch64
  (`$basearch`), from the repositories `ansible/component-sources.yml`
  names: a vendor repository's `baseurl` (Docker, the NVIDIA Container
  Toolkit, Tailscale, the NVIDIA driver) and its `extra_repos` (EPEL beside
  NVIDIA's CUDA repository), and the distribution's own repositories for a
  component that comes from the distribution (Docker on openSUSE, Incus on
  Fedora and openSUSE Leap) and for a package the entry lists in
  `distro_packages` (openSUSE's signed kernel module of the driver, which is
  taken from the distribution's repositories only). The distribution's
  repositories are openSUSE Leap's default ones and Fedora's `updates` and
  release repositories. A signed repository's `repodata/repomd.xml` (the
  vendors' and openSUSE's) must carry a valid detached signature
  (`repomd.xml.asc`) of the repository's key (checked with `gpgv` and that
  key alone). Fedora's and EPEL's repositories do not sign `repomd.xml`: its
  sha256 must be one that Fedora's metalink (`mirrors.fedoraproject.org`,
  fetched over HTTPS) states, and it is read from the first of the
  metalink's HTTPS mirrors (of the first five it lists) that serves such a
  copy; no other metalink service is read. That is weaker than a signature:
  it rests on the HTTPS connection to Fedora's mirror service (and to any
  HTTPS host it redirects to; a redirect to plain HTTP is refused), not on a
  key, and the output marks each such repository `(no signature)`; dnf still
  checks every package's signature with the pinned key when it installs.
  Either way, the primary index `repomd.xml` names must have the hash it
  states for it (SHA256 or SHA512) and, decompressed, the hash it states for
  the decompressed index where it states one. The newest version of each
  package, as rpm orders versions, is read from the packages of the
  architecture and of `noarch`, and printed as for apt
  (`[epoch:]version-release`, the epoch left out where it is 0). `zstd` must
  be installed to read a zstd-compressed index (Docker's, Fedora's, EPEL's
  and some of openSUSE's).
- **The NVIDIA driver's packages** of every Ubuntu release the lock pins:
  the newest version in Ubuntu's restricted pocket (`-updates`, `-security`
  and the release suite), through the machine's Ubuntu archive keyring, for
  amd64 from Ubuntu's archive and for arm64 from its ports archive
  (`ports.ubuntu.com/ubuntu-ports`). The lock pins one driver version for
  every architecture, so each package's pin is the newest version both
  list; a package missing from either, or with no version both list, is not
  pinned. The rpm releases' driver packages (RHEL-compatible releases from
  NVIDIA's CUDA repository, openSUSE Leap from openSUSE's signed kernel
  module and NVIDIA's repository) take the release the Ubuntu pins name: a
  package that has builds of that branch is pinned to the newest build of
  the release (an rpm version equal to it, or for openSUSE's kernel module
  the release followed by `_` and the kernel), never a newer release; a
  package that belongs to no driver release (`dkms`, from EPEL) to its
  newest version; any other package without a build of the release is not
  pinned. When the Ubuntu pins name more than one release, the rpm
  releases' driver is not pinned.
- **The oldest kernel of a kernel module package built for one kernel**
  (`nvidia_driver_kernels`): for a release whose driver source names
  `kernel_symbols` in `ansible/component-sources.yml` (openSUSE Leap 16.0's
  signed kmp), the same signed primary index of the release's own
  repositories is read for the `ksym(...)` capabilities the pinned module
  build requires and those each build of the kernel package
  (`kernel-default`) provides; the oldest build, in rpm's order, from which
  on every build provides every one at the value the module requires is
  printed per architecture. When the newest build does not, it prints
  `NOT PINNED`. The play stops on an older
  running kernel.
- **Every pinned package version that is no longer in its index**, for each
  of the above: a package's one version is looked up in the indexes of both
  architectures read (it installs on both; one missing on aarch64 alone is
  named with `(aarch64)`), a version per architecture in its architecture's
  (the driver's in the `restricted` component only, where Ubuntu publishes
  it).
  The output names each one gone (`NOT IN THE INDEX`), still prints the new
  pin, and the run exits 1, as `make lock-check` fails on it. A verified pin
  outside these sources (the NVIDIA driver on Debian) is not covered.
- **The DCGM exporter image.** The newest release tag on nvcr.io, the digest
  of its image index and its platforms; the release's own
  `hack/versions.env` on GitHub must name the same exporter version, and its
  DCGM version is printed.
- **The lab images' sizes.** For every image of `containers.images`, the
  compressed size of each platform (the sum of its manifest's layers), read
  by the pinned digest; Docker Hub's images are read from Google's mirror
  `mirror.gcr.io` first, which holds the same digests, because Docker Hub
  limits anonymous reads. The requirements computation estimates the
  unpacked size from them.
- **The Incus base images of the golden image pipeline.** The newest dated
  build of Ubuntu's minimal cloud image on cloud-images.ubuntu.com, which
  must have a root file system for every pinned architecture. Its
  `SHA256SUMS` must be signed by a key of Ubuntu's cloud image keyring, and
  each downloaded root file system must have the sha256 given there. The
  fingerprint, the sha256 of the metadata and the root file
  system together, is computed with the metadata the images role writes
  ([How golden images are built](../explanation/golden-images.md)).
- **The GPU list of the NVIDIA driver** (`nvidia_driver_gpus`). For every
  driver release the lock pins for an Ubuntu release, NVIDIA's
  `supported-gpus.json` of that release is read from Ubuntu's
  `nvidia-kernel-common-<branch>` package: the `restricted` index of
  `<codename>-updates` must carry a valid signature of the Ubuntu archive
  keyring (`/usr/share/keyrings/ubuntu-archive-keyring.gpg`, checked with
  `gpgv`), the package's sha256 must match the index, and `dpkg-deb` reads
  the file out of it. The device IDs the open kernel module supports (the
  `kernelopen` feature, without a `legacybranch`) must equal NVIDIA's table
  in the open-gpu-kernel-modules README at the release tag and the
  `Modaliases` of `nvidia-driver-<branch>-open`; the IDs the release supports
  with either module must equal the `Modaliases` of `nvidia-driver-<branch>`.
  Any difference refuses the section. Automatic driver installs use only the
  open-module list ([Bare-metal hosts](../providers/baremetal.md#which-gpus-get-a-driver)).
- **GitHub's SSH host keys.** From GitHub's meta API, GitHub's documentation
  and the server itself (`ssh-keyscan`): at least two must be reachable,
  every reachable source must agree, and each fingerprint is computed from
  its key and compared with the one published next to it.

A section that cannot be pinned prints `NOT PINNED` with the reason and no
pins; the run then exits 1, and the other sections are still printed. The
last lines count the sections not pinned and the pinned versions not in
their index.

A release the lock leaves as `TODO(verify)` whose component has a verified
source for it (a package with no build to pin yet, such as Incus on
openSUSE Leap 16.0, which has no Incus package) is read like any other:
when its repositories check out but still have nothing to pin, it prints
`STILL NOT PINNABLE` with the reason, which is not a failure, and the last
lines count those releases; a repository, a key or an index that does not
check out is a failure as for any release. When it can be pinned, its pins
are printed, to replace the marker. A release whose source is not verified
(`verify` in `ansible/component-sources.yml`) is not read.

!!! note "Prerequisites"
    - A development checkout of the repository; the target sets up its own
      Python environment.
    - `gpgv` (Debian and Ubuntu install it by default), `zstd` (package
      `zstd`) for the rpm releases' zstd-compressed indexes, and for GitHub's
      keys `ssh-keyscan` (package `openssh-client`).
    - For the NVIDIA driver's pins, the GPU list and the Incus base images:
      an Ubuntu machine, for the keyrings of Ubuntu's archive and of its
      cloud images (package `ubuntu-keyring`), and for the GPU
      list `dpkg-deb` (package `dpkg`), which reads the zstd-compressed
      packages.
    - Network access to `download.docker.com`, `nvidia.github.io`,
      `pkgs.zabbly.com`, `pkgs.tailscale.com`, `nvcr.io`,
      `cloud-images.ubuntu.com`, `archive.ubuntu.com`, `keyserver.ubuntu.com`,
      `raw.githubusercontent.com`, `api.github.com`, `download.opensuse.org`,
      `www.suse.com`, `fedoraproject.org`, `src.fedoraproject.org`,
      `dl.fedoraproject.org`, `mirrors.fedoraproject.org` and the HTTPS
      mirrors its metalink lists, `developer.download.nvidia.com`,
      `download.nvidia.com`, and `github.com` on SSH port 22.

## Pin the sources

1. Run the target and keep its output:

    <!-- qa:skip reason="needs network access to the vendor sources" -->
    ```bash
    cd <checkout>
    make lock-pins > lock-pins.out
    echo "exit code: $?"
    ```

    `<checkout>` is the directory where you cloned the repository. Exit
    code 0 means every section was pinned and every pinned version is still
    in its index; 1 means at least one line says `NOT PINNED` or
    `NOT IN THE INDEX`.

2. Review the output: every fingerprint's sources, that the signed indexes
   and the image downloads checked out, the versions, the DCGM version, and
   the GPU list's cross-checks and its number of open-module device IDs.

3. Paste each block under the key its header names in `versions.lock.yml`
   (`repository_keys.keys`, `packages.docker`,
   `packages.nvidia_container_toolkit`, `packages.incus`,
   `packages.tailscale`, `packages.nvidia_driver`,
   `nvidia_driver_kernels.releases`, `containers.images`,
   each image's `sizes`, `incus_base_images.images`,
   `nvidia_driver_gpus.releases`, `github_ssh_host_keys`),
   set `verified_on` and `source` to the run, and remove the matching
   `verify` entries of `ansible/component-sources.yml` whose layout the run
   checked. Then run `make generate`.

4. Land the change only after `make lock-check lint test docs` and CI pass
   with the new pins.

## Verify the result

The lock check accepts the new pins and re-verifies the keys, the image
digests and sizes, the base images (it downloads each root file system and
checks its sha256, its size and the image's fingerprint), that every package
pin of an apt or rpm release is still in its index (signed, or for Fedora's
and EPEL's repositories stated by Fedora's metalink), and the GPU list (it
downloads the pinned package again and recomputes the list):

<!-- qa:skip reason="needs network access to the vendor sources and the registries" -->
```bash
cd <checkout>
make lock-check
make verify-todos
```

`<checkout>` is the directory where you cloned the repository. Neither
target reports a line of the sections you pinned. A base image that has left
its server is an error: a lab that exported it keeps working, but a new lab
cannot build its golden images until the pin is renewed with
`make lock-pins`.

The GPU list is checked offline too: every verified NVIDIA driver pin needs
the list of its release, so changing the driver pin without running
`make lock-pins` fails `make lock-check`. If the package the GPU list was
read from has left the archive, that is a warning: the list stays valid by
its sha256, and you renew it with `make lock-pins` when the driver pin
changes. The driver pin itself, like every package pin of an apt release,
must still be in its index: `make lock-check` fails otherwise.
