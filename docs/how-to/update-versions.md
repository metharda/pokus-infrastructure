---
title: How to update pinned versions
type: how-to
audience: [operator, developer]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Change a pin in versions.lock.yml, verify it, and regenerate everything that depends on it.
---

# How to update pinned versions

Every external artifact Pokus Infrastructure (pinka) installs (container images, binaries, packages,
repository keys, Python packages, Ansible collections) is pinned in
`versions.lock.yml`. Nothing is updated automatically: you change a pin
by hand, verify it, and regenerate the files derived from the lock. The
current pins are listed in [Pinned versions](../reference/versions.md).

At each maintenance update, also go through every other lock of the
repository and its security alerts:
[How to run a maintenance update of the locks](maintenance-update.md).

!!! note "Prerequisites"
    - A development checkout of the repository with `make setup` done.
    - Network access to the upstream source of the artifact you change.
    - `gpg` if you change a repository key (only to cross-check the fingerprint).
    - For the lock check's package pins: `gpgv` (package `gpgv`), and for the
      NVIDIA driver's pins Ubuntu's archive keyring (package `ubuntu-keyring`,
      installed on Ubuntu).

## Change a pin

1. Look at the procedure summary and the current state of the lock:

    <!-- qa:run env=E0 -->
    ```bash
    cd <checkout>
    make lock-update
    make verify-todos
    ```

    `<checkout>` is the directory where you cloned the repository.
    `make verify-todos` lists every value that is still marked `TODO(verify)`.

2. Find the new release at its upstream source and verify it there; never take
   a value from a third-party page:

    | Artifact | Where to verify |
    | --- | --- |
    | Container image | The registry: the digest of the image index for the tag, and that it contains `linux/amd64` (and `linux/arm64`); for a lab image also each platform's compressed size (`sizes`, the sum of its layers), which `make lock-pins` prints for every image of the lock. The DCGM exporter: `make lock-pins` ([How to pin the vendor sources](pin-vendor-sources.md)). |
    | Binary | The release page: download each archive, hash it with `sha256sum`, and compare with the checksum file of the release. |
    | Package | The repository index (apt `Packages`, rpm `repodata`) of each pinned release, for every architecture. Every package of an apt release (Docker, the NVIDIA Container Toolkit, Incus from Zabbly, Tailscale, the NVIDIA driver on Ubuntu) and every package of an rpm release (Docker, the NVIDIA Container Toolkit, Tailscale, Incus on Fedora and openSUSE Leap, the NVIDIA driver on the RHEL-compatible releases and openSUSE Leap): `make lock-pins`. |
    | Repository key | Download the key and compare its primary key fingerprint with the one the vendor documents. The keys of Zabbly, Tailscale, openSUSE, Fedora, EPEL and NVIDIA's driver repositories: `make lock-pins`. |
    | Incus base image | Canonical's `SHA256SUMS` of the dated build, checked with its signature, and the fingerprint computed from the download: `make lock-pins`. |
    | GitHub's SSH host keys | `make lock-pins`, which needs two agreeing sources (GitHub's meta API, its documentation, `ssh-keyscan`). |
    | NVIDIA driver | The package index of each pinned release (`make lock-pins`, whose rpm releases take the release the Ubuntu pins name); then `make lock-pins` for the GPU list of the new driver release (`nvidia_driver_gpus`), which `make lock-check` requires for every verified driver pin, and the oldest kernel from which on each openSUSE kernel module package pin loads into every build (`nvidia_driver_kernels`), which `make lock-check` recomputes from the signed index. |
    | Python package | PyPI; then run `make bootstrap-lock` to recompute the hashes. |
    | Ansible collection | The collection's release tag and its `requires_ansible` in `meta/runtime.yml`; then its artifact with `make lock-collections` ([How to pin the Ansible collections](pin-ansible-collections.md)). |

3. Edit `versions.lock.yml`: change the value, and update `verified_on` and
   `source` of the entry or section so that someone else can repeat the
   verification. Only stable releases are pinned; tags such as `latest` are
   rejected by the schema. A package version serves every architecture; where
   the builds differ (Zabbly's Incus), the package takes
   `{x86_64: <version>, aarch64: <version>}`, as `make lock-pins` prints it,
   and the play installs the host's. The NVIDIA driver's packages take one
   release, which their GPU list belongs to: on an rpm release each package
   takes its build of it (openSUSE's kernel module names the kernel too,
   `<release>_k<kernel>`), and `dkms` its own version. A release the
   distribution or the vendor does not build for stays `TODO(verify)`, and
   the play installs nothing from it.

4. Regenerate the derived files. Recompile the Ansible environment's lock only
   if you changed `python.packages`:

    <!-- qa:run env=E0 -->
    ```bash
    make generate
    make bootstrap-lock
    ```

    `make generate` rewrites `bootstrap/lib/pins.sh`,
    `bootstrap/requirements.in`, `ansible/requirements.yml`,
    `ansible/group_vars/all/versions.yml` and this documentation's
    [Pinned versions](../reference/versions.md) page.

## Verify the change

1. Run the lock check. It validates the lock against its schema, fails on
   any remaining `TODO(verify)`, compares the Ansible collections in
   `third_party/collections/` with their pins, and re-verifies every pin over
   the network:
   each image digest exists in its registry with the recorded sizes, each
   binary has the pinned sha256, each repository key has the pinned
   fingerprint, and each package version of an apt release is still in the
   index apt installs it from (a package's one version in the amd64 and the
   arm64 indexes, since it installs on both; a version per architecture in
   its architecture's), read through the index's signed release file. Where
   the release file says `Acquire-By-Hash` (Ubuntu's archives do), the index
   is fetched by its hash first, as apt does: that copy is the index the
   release file names, whichever server of a mirror in the middle of an
   update answers. Only when it cannot be fetched (a server not updated yet)
   is the index fetched by its name, which can still be of another
   generation; an index whose hash differs from the one the release file
   states is an error either way. A release file whose `Valid-Until` has
   passed is refused with that date: a mirror that stopped updating, or an
   old release file served again, would otherwise pass for the current one.
   Ubuntu serves arm64 from its ports archive
   (`ports.ubuntu.com/ubuntu-ports`), signed with the same archive key, so
   the NVIDIA driver's pins are looked up there for arm64. A flat repository
   whose one index lists every architecture counts only each architecture's
   packages (and those of `all`). Each package version of an rpm release is
   looked up, for each architecture (`$basearch`, and the packages of
   `noarch`), in the primary indexes of the repositories it installs from: a
   vendor repository and its `extra_repos`, and the distribution's own for a
   component from the distribution or a package in the entry's
   `distro_packages`. Each index is read through `repodata/repomd.xml`,
   which states the index's hash (SHA256 or SHA512), and the decompressed
   index's hash where it states one. A signed repository's `repomd.xml` (the
   vendors' and openSUSE's) must have a detached signature
   (`repomd.xml.asc`) that verifies with the pinned key; one without it is
   refused. Fedora's and EPEL's repositories do not sign `repomd.xml`: its
   sha256 must be one that Fedora's metalink states, fetched over HTTPS from
   `mirrors.fedoraproject.org`. That is weaker than a signature, since it
   rests on the HTTPS connection to Fedora's mirror service (and to any
   HTTPS host it redirects to) and not on a key; dnf checks each package's
   signature with the pinned key when it installs. Unlike an apt release
   file, `repomd.xml` has no date after which it is out of date, so an old
   one served again cannot be told from the current one (dnf and zypper
   cannot tell either). A zstd-compressed index is decompressed with the
   `zstd` command (Ubuntu's package `zstd`):

    <!-- qa:run env=E0 -->
    ```bash
    make lock-check
    ```

    ```text title="Output"
    lock-check (network: containers, binaries, keys, images, gpus, packages): 0 error(s), 0 warning(s)
    ```

    A warning that a tag "now points to" another digest is expected over time:
    the pin keeps using its digest until you change it. So is a warning that
    Galaxy does not answer: nothing is installed from there. A package version that
    has left its index is an error: apt, dnf and zypper install only what an
    index lists, and some repositories list only their newest builds (Zabbly
    keeps two per release) or the newest version of a pocket (Ubuntu's
    `-updates`), so a pin can stop being installable without any change.
    The error names the pin and the index; renew the pin as in steps 2 to 4
    of [Change a pin](#change-a-pin).
    CI's weekly run checks the lock too, so this shows up without a commit.
    Each download of the check (a key, a release file, an index) is logged on
    standard error, a line per attempt and the error of a failed one; a
    transport error is tried again.

    CI's `lock-check` job runs the markers as a step of their own
    (`make lock-check-markers`): it passes while no more lines of the lock
    carry a marker than `tools/lockcheck/marker-count` records, and a test
    requires the two to be equal: when you verify a marked value, lower the
    count in the same commit; a new marker raises it, visibly. Every other
    check of the lock runs in the next step (`make lock-check-without-markers`),
    which must pass, and lists its warnings in the job summary.

2. Run the repository checks, then commit the lock together with the
   regenerated files:

    <!-- qa:run env=E0 -->
    ```bash
    make lint test docs
    git status --short
    ```
