# images

Golden image pipeline (`docs/contracts.md`, golden
images), applied on `full` and `lab` nodes; tag `images`, skippable.

- Input: the blueprints `images/<blueprint>/` (`image.yaml`, schema
  `tools/lockcheck/schema/image-blueprint.schema.json`; `cloud-init.yaml`;
  `provision.yml`; `files/`; `tests/`) and the pins of `versions.lock.yml`:
  `incus_base_images` (the upstream base: its root file system by address,
  sha256 and size, and the image's fingerprint, per architecture),
  `binaries.otelcol_contrib` (the in-image agent package) and
  `containers.target_images` (container images that blueprints with a
  container engine pull by digest).
- The blueprints of the run (`images_blueprints`, or the selection of
  `pinka images build`) may be listed in any
  order: the role builds each after the blueprint it starts from
  (`base.blueprint`, filter `pinka_image_build_order`) and refuses a base
  blueprint that is not listed, or bases that form a cycle, naming them.
- Every listed blueprint that has neither the alias `<blueprint>/<version>`
  nor an export is built in the Incus project `build` (profile `build`,
  network `pinka-build0`), as instance `image-build-<blueprint>`:
  1. launch from the base (the pinned upstream fingerprint, or the image of
     the base blueprint), with the blueprint's `nesting` and cloud-init user
     data, and wait for cloud-init;
  2. record the leakage baseline of the base (`files/pinka_leakage_lint.py
     scan`, run inside the instance with its own `python3`);
  3. run `provision.yml` and then `images/base/agent.yml` (the agent
     configuration of the blueprint's `telemetry`) with a nested
     `ansible-playbook` over the `community.general.incus` connection;
  4. run the blueprint's tests and record the installed packages;
  5. run the leakage lint (`check`): the build fails on every finding the
     build added that no allow rule covers;
  6. clean (`files/image-clean.sh`: package caches, shell histories, logs
     and logrotate's record of them, cloud-init state, machine-id, SSH host
     keys, host name and the build's own files) and stop;
  7. `incus publish` without an alias, then delete the instance. The image
     gets the properties `pinka.recipe_commit` (the repository commit, `-dirty` appended when the repository had
     uncommitted changes), `pinka.built_at` and `pinka.base_fingerprint`,
     plus Incus's `requirements.nesting` (the blueprint's `nesting`) and
     `description` (a published image starts from its base's metadata, so
     these are always set rather than inherited);
  8. launch an instance of the image, `boot-<blueprint>`, with the
     environment of a target, check its units (`images/base/launched.sh`) and
     search everything in it for `images_forbidden_words` and the name of
     the build instance (`files/pinka_launched_search.py`); both programs come over standard
     input. Then delete it;
  9. give the image the alias `<blueprint>/<version>`. With `images_rebuild`
     the alias moves to it in one step, and the image it named is deleted if
     it is the one the export recorded and has no other alias then. A failed build
     deletes its image and keeps its instance (`image-build-<blueprint>` or
     `boot-<blueprint>`) for inspection; the next build of the blueprint
     replaces it.
- The image is exported to `/srv/pinka/images/<blueprint>/<version>/`: the
  image files, `SHA256SUMS` and `build.json` (written last), which lists
  every package the build installed (name, version, architecture) for the
  environment fingerprint. Only an image built in the same run is exported.
  The upstream base is fetched once into
  `/srv/pinka/images/_upstream/<base>/<fingerprint>/`, with `SHA256SUMS` and
  `source.json` (written last), and imported from there.
- `/usr/local/libexec/pinka/image-files fetch` downloads the base's root file
  system, checks its size and sha256, writes the metadata Incus needs
  (`meta-<fingerprint>.tar`: `metadata.yaml` and the cloud-init templates, the
  same bytes on every host) and checks the fingerprint of the two together. A
  transport error, a download that breaks off among them, is tried again, up
  to 3 attempts; a refused certificate and a file with another size or sha256
  never are.
- `/usr/local/libexec/pinka/image-files verify` recomputes an export's
  fingerprint (the sha256 of the tarball, or of the metadata followed by the
  root file system) and writes `SHA256SUMS`.
- Build instances and images are created and deleted with the `incus` CLI;
  the Incus objects of the incus role (pool, networks, projects, profiles,
  ACLs) are only read.

## Leakage lint

`images_leakage_patterns` (default: `[A-Z]+-[0-9]{3}`, and `fault`,
`inject`, `ground_truth`, `scenario`, `pokus`, `pinka` and `potka` in any
case) are searched in the
names and contents of the files below `images_leakage_paths`, in unit names
and the host name; any `.git` directory is a finding too. A finding is the
whole token around a match (letters, digits, `_`, `-`). Findings of the base
before provisioning (the baseline) do not count. An allow rule names a benign
word (`match`, a regular expression, optionally limited to the paths that
`path` matches); it is cut out of the token, and the token is allowed only if
no pattern matches what is left: `DefaultLimitCORE` is allowed by
`(?i)default`, `default_fault` is not.

## Variables

See `meta/argument_specs.yml`.

## Feature flags

None; applied on `node_role` `full` and `lab` in `site.yml`.

## Idempotency

A blueprint whose alias points to the image its `build.json` names is not
rebuilt or imported. `build.json` (schema 2) holds every property the build
published, read from the `metadata.yaml` of the export (the fingerprint
covers it; the build publishes with gzip, and the helper reads only that
first member, in memory, within a limit on the compressed and on the
uncompressed bytes); what a client of the store changed in the record of any
exported version (a property missing, changed or added, `public`,
`auto_update`) is put back from it (`pinka_golden_image_drifts`, as root with
a `PUT` of the record's properties over Incus's socket, its size bounded by
the record; nothing when nothing changed). For the version a blueprint is
at, and in a restore, a record of another schema, or one whose fingerprint
is not 64 lowercase hexadecimal digits, is refused until that version is
built again (`pinka_golden_record_problems`).
The image's profiles are not put back: infra's launches name theirs. A
missing alias is restored by importing the export; a copy of the image
already in the store is deleted first, never given the alias. Only a
blueprint with neither is built. `images_rebuild: true` builds the listed
blueprints again on every run.

An alias without its export, of another image or of an image with an update
source is refused, never exported or used (the filter
`pinka_golden_image_problems`; the restore applies it too): the projects
`build` and `main` share the image store, and a client allowed to create
images there (a platform controller's restricted certificate) can create the
alias of a version before it is built, put a copy of an exported image into
the store, and rewrite an image's record, but not change an image's files.
`pinka doctor`'s checks `images.golden` (the refusal) and `images.properties`
(a changed record, a warning) apply the same rules.

## Check mode

Check mode reports the planned action of each blueprint and changes nothing.
While Incus is not installed (`incus` is missing when the play starts), the
role ends before the blueprints in check mode.
