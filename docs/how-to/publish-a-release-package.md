---
title: How to publish a release package
type: how-to
audience: [developer]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Build and check the release package of a vX.Y.Z tag and let CI attach it to the GitHub release.
---

# How to publish a release package

The release package of a tag `vX.Y.Z` is what an operator installs
from when a host should not need a Git clone
([How to install from a release package](install-from-a-release-package.md)).
It holds the repository's tree at the tag (`git archive`) and
`release/RELEASE.json` with the tag, the commit and the tree's hash. The tree
holds the pinned Ansible collections too (`third_party/collections/`, see
[How to pin the Ansible collections](pin-ansible-collections.md)); the
package is built only when they match the tree's own `versions.lock.yml`. The
package is reproducible: the same tag gives the same bytes. Packages are
never committed; `release/` is ignored by Git.

Between releases, the `release-package` workflow builds the package of the
pushed commit twice, checks it and compares the two builds byte for byte, on
every push that changes the lock, the collections, `tools/lockcheck/`, the
`Makefile` or the release workflows, and weekly; it uploads nothing. Treat
a failure there like any other CI failure.

!!! note "Prerequisites"
    - A development checkout after `make setup`.
    - For a release: every collection pin equals Galaxy's artifact, so
      `make lock-collections-check` passes while Galaxy answers
      ([How to pin the Ansible collections](pin-ansible-collections.md)).
    - No unverified value left: `make lock-check` passes (no marker left in
      the lock), and the count in `tools/lockcheck/marker-count` has been
      lowered to 0. Between releases CI allows the recorded count; a release
      allows none ([How to update pinned versions](update-versions.md)).

## Build and check a package locally

1. Build the package of the checked-out commit, as a test before tagging:

    <!-- qa:run env=E0 -->
    ```bash
    make release-package
    ```

    Without a tag the package is named
    `build/release/pokus-infrastructure-0.0.0+<commit>.tar.gz`, where
    `<commit>` is the first twelve characters of the commit; next to it is
    its `.sha256` file. `REF=<ref>` builds another commit.

2. Check it as bootstrap and lock-check would:

    <!-- qa:run env=E0 -->
    ```bash
    make release-package-check PACKAGE=build/release/pokus-infrastructure-0.0.0+<commit>.tar.gz
    ```

    `<commit>` is the same twelve characters as in step 1. The check
    unpacks the package safely and compares the tree hash of its
    files with `RELEASE.json`, every collection artifact with the lock, and
    the collections' `NOTICE` with one built from them.

## Publish the package of a release tag

1. Tag the release commit and push the tag:

    <!-- qa:skip reason="creates and pushes a release tag" -->
    ```bash
    git tag -a v<version> -m "v<version>"
    git push origin v<version>
    ```

    `<version>` is the release, for example `1.2.0`.

2. The `release` workflow runs on the tag: it builds the package with
   `make release-package TAG=v<version>`, checks it with
   `make release-package-check`, creates the GitHub release of the tag if
   there is none, and uploads `pokus-infrastructure-<version>.tar.gz` and its
   `.sha256` file. It never replaces an asset that is already attached: a
   failed upload is fixed by deleting the asset by hand and re-running the
   workflow.

## Verify

1. Download the package and its `.sha256` from the release page of
   `v<version>`, and check both:

    <!-- qa:run env=E0 -->
    ```bash
    sha256sum -c pokus-infrastructure-<version>.tar.gz.sha256
    make release-package-check PACKAGE=pokus-infrastructure-<version>.tar.gz
    ```

    `sha256sum` prints `OK`, and the check passes.

2. Optionally build the same tag locally with
   `make release-package TAG=v<version>` and compare the two
   `.sha256` files: they are identical, because the package is reproducible.
