---
title: How to build, test and export golden images
type: how-to
audience: [operator, scenario-author]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Renew the upstream base image's pin, build the blueprints of images/, change a blueprint, handle a failed build, a leakage finding or a refused alias, and check the exports.
---

# How to build, test and export golden images

The `images` role builds every blueprint of `images/` that has no image yet,
runs its tests and the leakage lint, publishes it as `<blueprint>/<version>`
and exports it to `/srv/pinka/images/`. Bootstrap applies it on `full` and
`lab` hosts; this guide runs it on its own.
[How golden images are built](../explanation/golden-images.md) explains the
pipeline.

!!! note "Prerequisites"
    - A lab host provisioned at least once (Incus with the `build` project and
      the `pinka-build0` network), and an admin account on it (member of
      `pinka-admin`) in the checkout bootstrap runs from.
    - Internet access from the lab host: the build downloads the base image
      from `cloud-images.ubuntu.com`, Ubuntu packages, the agent package and
      preloaded container images.
    - Room in the Incus pool for one build instance at a time
      (`incus_build_instance.root_size`) and in `/srv/pinka/images` for every
      exported image and the exported base.

## Renew the upstream base image

The base is a dated build of Ubuntu's minimal cloud image, pinned in
`versions.lock.yml` (`incus_base_images`). The build stays on Canonical's
server, so a new lab needs no new pin. Renew it when you want the packages
of a newer build in the images:

1. Run `make lock-pins` and paste its block of `incus_base_images`, as
   described in [How to pin the vendor sources](pin-vendor-sources.md).
2. Raise the `version` of every blueprint: the base of each one changes, and
   the role does not rebuild a version that has an image.
3. Check the new pin, which downloads the root file system of each
   architecture:

    <!-- qa:skip reason="needs network access to the vendor sources and the registries" -->
    ```bash
    make lock-check
    ```

## Build the images

Run bootstrap with only the `images` tag:

<!-- qa:skip reason="builds images on the lab host" -->
```bash
sudo ./bootstrap/bootstrap.sh --machine <machine> --tags images
```

`<machine>` is the name of this lab host's host_vars file. The first run
builds `base` and then the other blueprints, each in its own instance
`image-build-<blueprint>` in the project `build`. Before an image gets its
alias, the run launches an instance of it (`boot-<blueprint>`) as a target
would be launched and checks it ([How golden images are
built](../explanation/golden-images.md#the-check-of-a-launched-instance)). A second run changes nothing.

## Change a blueprint

1. Edit the blueprint's files in `images/<blueprint>/` and raise `version`
   in its `image.yaml`. A blueprint that starts from a changed blueprint
   (`base: {blueprint: ...}`) needs a new version too.
2. Check the recipe:

    <!-- qa:run env=E1 -->
    ```bash
    make lint-schemas lint-ansible test
    ```

3. Commit the change and run bootstrap with `--tags images` again. The new
   version gets its own alias and export; the old version's image stays in
   the image store until you delete it.

To build the same version again (for example after a broken export),
set `images_rebuild: true` and `images_blueprints: [<blueprint>]` in
`ansible/inventory/host_vars/<machine>.yml`, run bootstrap with
`--tags images`, and remove both settings again. `<blueprint>` is the
blueprint's directory name.

## When a build fails

The failed build's instance stays in the project `build`. Open a shell in it:

<!-- qa:skip reason="needs a failed build on the lab host" -->
```bash
sudo incus exec --project build image-build-<blueprint> -- bash
```

`<blueprint>` is the blueprint's name (`image-build-base` for `base`). If the error
names a task about the launched instance, the instance is
`boot-<blueprint>`. The output of the provisioning run is in
`/var/lib/pinka/image-builds/<blueprint>/provision.log`. The next build of
the blueprint deletes the instance. After a failed `images_rebuild`, run the
rebuild again: the old image is still in place, so an ordinary run builds
nothing.

The search of the launched instance prints:

- `<kind> <path>: <text around the word>` for each of the project's names, the
  build instance's name and the random value it was launched with. Remove the
  name from the recipe; there is no allow rule. If it is the random value,
  something writes the telemetry agent's attributes: make it stop;
- `not read: <path>: <reason>` for a file it cannot read or decompress. Remove
  the file in the recipe, or unpack it there.

A run that is killed can leave an image without an alias. It takes disk space and
is never used. `sudo incus image list` shows it with an empty alias and the
blueprint's description; delete it with `sudo incus image delete <fingerprint>`.
Keep the pinned Ubuntu image, which has no alias either.

A leakage finding is printed as `leakage: <kind> <path>: <token>`. Remove what
leaks from the recipe. If the token is a harmless word that a package ships
(for example a new `default`-like word), add a benign word to
`images_leakage_allow` in the host_vars file, as narrow as possible:

<!-- qa:skip reason="example of a host_vars entry" -->
```yaml
images_leakage_allow:
  # The default rules of images_leakage_allow, all of them, then:
  - {match: "<word>", path: "<path>"}
```

`<word>` is a regular expression of the benign word and `<path>` one of the
file's path below the root, without the leading `/`. The setting replaces
the whole list, so copy the default rules from the [variables reference](../reference/ansible-variables.md)
first: without them `base` fails the lint.

## When the role refuses an alias

The role refuses a blueprint whose alias `<blueprint>/<version>` is not the
golden image of its export: the alias has no export record, or it points to
another image than the record names, or to an image with an update source.
A client of the shared image store (the projects `build` and `main`) can
create such an alias before the version is built, and a run that stopped
between the build and its export leaves an alias without a record. The role
neither exports nor uses such an image. What a client changed in a golden
image's properties, `public` or `auto_update` is no refusal: the role puts
it back.
[`images.golden`](fix-doctor-checks.md#check-images-golden) says how to
delete the alias and import or build the image again. To build the version
again at once instead:

<!-- qa:skip reason="builds an image on the lab host" -->
```bash
sudo pinka images build <blueprint> --rebuild
```

`<blueprint>` is the blueprint of the alias the message names.

## Verify the images

List the golden images with their properties:

<!-- qa:run env=E2 -->
```bash
sudo incus image list --format json \
  | jq -r '.[] | select(.aliases | length > 0) | [.aliases[0].name, .fingerprint[:12], .properties["pinka.built_at"]] | @tsv'
```

Every blueprint appears with its version, a fingerprint and the build time.
Check an export against its fingerprint and its sums:

<!-- qa:run env=E2 -->
```bash
cd /srv/pinka/images/<blueprint>/<version>
sudo /usr/local/libexec/pinka/image-files verify --dir . --fingerprint "$(sudo jq -r .fingerprint build.json)"
sudo sha256sum -c SHA256SUMS
```

`<blueprint>` and `<version>` name the export. The helper prints
`"ok": true`, and `sha256sum` prints `OK` for every file.

List the packages the build installed, which the environment fingerprint
reports for the image:

<!-- qa:run env=E2 -->
```bash
cd /srv/pinka/images/<blueprint>/<version>
sudo jq -r '.packages[] | [.name, .version, .architecture] | @tsv' build.json | head
```

`<blueprint>` and `<version>` name the export, as above. Each line names a
package, its version and its architecture.

`sudo pinka doctor` checks every alias of a blueprint against its export
(the check `images.golden`), and `sudo pinka images list` prints `exported`
for a golden image and `NOT GOLDEN` with the reason for any other alias.

Related: [How golden images are built](../explanation/golden-images.md),
[ADR-0012](../adr/0012-leakage-lint.md).
