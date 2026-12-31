---
title: How golden images are built
type: explanation
audience: [operator, developer, scenario-author]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Blueprints, the build flow in the Incus build project, the leakage lint, cleaning, publishing and the exports that make rebuilds and restores possible.
---

# How golden images are built

Every benchmark target starts from a *golden image*: an Incus image that the
`images` role built from a recipe in the repository, tested, checked for
leaks, and published under a versioned alias. Targets therefore have the same
userland on every lab host, whatever distribution the host runs. This page
explains how a recipe becomes an image and what the pipeline guarantees.

## Blueprints

A blueprint is a directory `images/<blueprint>/`:

| File | Content |
| --- | --- |
| `image.yaml` | name, version, base (a pinned upstream image or another blueprint), type (`container` or `vm`; only a container's base can be pinned), `nesting`, packages, container images to preload by digest, services, the agent's `telemetry` settings, tests |
| `cloud-init.yaml` | user data of the build instance (kept minimal) |
| `provision.yml` | the playbook that turns the base into the blueprint |
| `files/` | files and templates the playbook installs |
| `tests/` | shell scripts that assert the result inside the instance |

The schema is `tools/lockcheck/schema/image-blueprint.schema.json`;
`make lint-schemas` checks every blueprint against it. A blueprint's name is
2 to 41 lower-case letters, digits and hyphens, starts with a letter and
does not end with a hyphen, so its build instance, `build-<blueprint>`,
passes Incus's instance name rule.

```mermaid
flowchart LR
  upstream["Ubuntu 24.04 minimal<br/>(pinned dated build)"] --> base["base/1.0.2"]
  base --> web["web-nginx-flask"]
  base --> pg["pg-primary"]
  base --> redis["redis-cache"]
  base --> docker["docker-host"]
  base --> probe["probe-client"]
```

`base` adds the OpenTelemetry agent (the pinned `otelcol-contrib` package),
common administration tools, a persistent journal, UTC, and disables
automatic package updates so that an image never changes after its build.
The other blueprints start from `base`. The images role builds the
blueprints of a run in the order of their bases, whatever order they are
listed in (`images_blueprints`, or the installer's ticked blueprints): a
blueprint after the one it starts from, which must be in the run too; a
missing base blueprint, or bases that form a cycle, are refused with their
names before anything is built.

Distribution packages are not pinned to versions: Ubuntu's archive keeps only
the current version of each package, so a pin would break every rebuild. The
build records every installed package (name, version and architecture) in
the export record `build.json`, and the pinned base fingerprint fixes
everything the build did not change. The environment fingerprint reports
each golden image with its type, its nesting and its package list, so every
result can be traced to the exact package versions of its targets: a rebuilt
image with one changed package gives another fingerprint hash. It reports
only the aliases of the lab's blueprints that pass the rule in
[Exports](#exports) below, verified against their export records, whose
record names a valid type and a boolean nesting, and takes the type and the
nesting from the record, never from the image's properties; any other alias
of the store, a platform's derived image among them, is left out. A record
without a valid package list is reported with `packages: null`.

## The build flow

The role builds a blueprint only when neither its alias `<blueprint>/<version>`
nor its export exist. The build runs in the Incus project `build`, the only
project whose network (`pinka-build0`) has NAT to the internet:

```mermaid
sequenceDiagram
  participant R as images role
  participant I as build instance
  R->>I: launch from the base (fingerprint), wait for cloud-init
  R->>I: leakage lint: scan (baseline)
  R->>I: provision.yml, then base/agent.yml (nested ansible-playbook)
  R->>I: tests/*.sh, record packages
  R->>I: leakage lint: check
  R->>I: clean, stop
  R->>R: incus publish --alias <blueprint>/<version>
  R->>R: incus image export, SHA256SUMS, build.json
```

The published image carries the properties of the
[integration contract](../contracts.md#incus): `pinka.recipe_commit` (the
repository commit, with `-dirty` when the repository had uncommitted changes),
`pinka.built_at` and `pinka.base_fingerprint`; `requirements.nesting` makes
Incus refuse to start a blueprint that needs nesting without it. A failed
build keeps its instance `build-<blueprint>` for inspection; the next run
replaces it.

## Telemetry inside the image

The agent reads the whole journal and, per blueprint, extra log files that
do not go to the journal (`telemetry.log_files`, for example nginx's access
log), and collects host metrics. It sends OTLP to `127.0.0.1:4317` inside a
container, which the platform connects to the lab's collector with a proxy
device, and to the collector's VM listener inside a VM
([telemetry](telemetry.md)). The image contains no identity of a run: at
launch the platform sets `OTEL_RESOURCE_ATTRIBUTES` (`potka.run_id`,
`potka.node`), and a small helper hands the value of the instance's init
process to the agent before it starts.

## The leakage lint

An agent that reads `/etc` must not learn which fault it is facing. The lint
fails the build when the build added a scenario-like identifier
(`[A-Z]+-[0-9]{3}`), or the strings `fault`, `inject`, `ground_truth` or
`scenario`, to a file name or file contents below `/etc`, `/opt`, `/srv` or
`/usr/local`, to a unit name or the host name, or when any `.git` directory
exists. Findings the base already had do not count, and a short list of
benign words (`default` contains `fault`) is cut out of each finding before
the patterns are applied again;
[ADR-0012](../adr/0012-leakage-lint.md) explains why. The patterns, the
directories and the benign words are role variables.

## Cleaning

Before the instance is stopped and published, the clean step removes the
package caches and lists, shell histories, logs and the journal,
logrotate's record of when it rotated them, cloud-init's state (so it
runs again on the first boot of every target), empties
`/etc/machine-id`, deletes the SSH host keys and the host name
(cloud-init creates new ones on first boot) and removes the build's own
files, among them the lint.

## Exports

Each image is exported to `/srv/pinka/images/<blueprint>/<version>/` with
`SHA256SUMS` and `build.json` (fingerprint, base, properties, files,
installed packages). The pinned upstream base is kept as an export too, in
`/srv/pinka/images/_upstream/<base>/<fingerprint>/`: a lab can rebuild a
blueprint years later from the same base, whatever the server still has.
When an alias is missing but its export exists (for example on a restored
host), the role checks the export's fingerprint and imports it instead of
building a different image.

Only an exported image is golden. The projects `build` and `bench` use the
default project's image store, so every client that may create images in
them, a platform controller's certificate restricted to those projects among
them, can create an alias `<blueprint>/<version>` for a version infra has not
built yet, or put a copy of an exported image into the store. A client
restricted to those projects can neither delete an image or an alias that
exists, nor point an alias elsewhere, nor change an image's files; it can
rewrite an image's record (its properties, `public`, `auto_update`, its
profiles in the client's project). The fingerprint is therefore the proof:
the role takes an alias as golden only when it points to the image its
export record names, without an update source. It refuses any other alias
of that form for the version a blueprint is at, it exports no image it did
not build, and it never gives the alias to a copy that is already in the
store: it deletes the copy and imports the export. The export record holds
every property the build published, read from the export's own files, which
a client cannot change; on every bootstrap the role puts back what a
client changed in the record of each exported version (it removes a
property the build did not set, such as a `requirements.*` key that would
stop every instance created from the image) and sets `public` and
`auto_update` to false. The image's profiles are not put back: infra's own
launches name theirs. On an Incus pinka installed no image of the default
project updates itself (its own `images.auto_update_interval` is 0; the
researchers' own projects keep refreshing theirs): Incus's periodic update
would otherwise move the aliases of a copy with an update source. For the
version a blueprint is at, and in a restore, a record of another schema
than 2, or one whose fingerprint is not 64 lowercase hexadecimal digits, is
refused until that version is built again.
Doctor's check `images.golden` applies the same rule to every alias of that
form, `images.properties` warns about a changed record, its smoke test
launches only golden images, and `pinka images list` marks the others `NOT
GOLDEN`.

Related: [How to build and export golden images](../how-to/build-golden-images.md),
[How benchmark targets are isolated](target-isolation.md).
