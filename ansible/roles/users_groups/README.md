# users_groups

Groups and accounts (`docs/contracts.md`).

- Groups from `pinka_groups`.
- Infra accounts from `infra_accounts` (`pinka-build`, which runs platform
  builds, and `pinka-inference`, the inference control endpoint of an
  inference node): system users, shell `nologin`, home
  `/var/lib/pinka/<name>`, locked password, a primary group of the same name
  and exactly the listed supplementary groups. The active platform's
  accounts and groups come from the platform role, rendered from the
  manifest and the profiles.
- Before anything changes, a researcher named like an account or group of
  infra or of the active platform (`/etc/pinka/platform/rendered.json`, read
  by the `active_platform` role) is refused: the user module would otherwise
  turn that account into a human one.
- Researchers from `researchers`: members of `pinka` (admins also
  `pinka-admin`, with sudo through `/etc/sudoers.d/90-pinka-admin`, checked
  with `visudo -cf`). Incus's per-user group is added by the incus role.
  Non-admins and removed researchers are taken out of `pinka-admin`.
- `authorized_keys` comes exclusively from `users/<name>.pub`: a key removed
  from the file is removed from the host. Key files are never committed to
  the public project; a missing file leaves the account without SSH access
  and is reported.
- No researcher is in `docker` or `incus-admin`: the role removes them, except
  admins on the explicit `break_glass_docker` list (docker only), which is
  logged loudly.
- Removed researchers (`researchers_removed`) are locked: password locked,
  shell `nologin`, account expired. They are never deleted and their data is
  kept. A name that is no account is skipped and named in a message, never
  created.
- Accounts an uninstall without `--purge-data` kept locked with the lab's
  data, and that this lab names again (infra's accounts and `researchers`),
  get uninstall's lock undone as the install record noted it, before any
  task here changes them (`pinka_install_record`, `state: unlock`). A kept
  researcher this lab no longer names stays locked. A researcher named again
  gets that account back as it was, with its home, password and keys: a new
  person needs a new name.
- New researchers and pinka's ordinary groups get UIDs and GIDs above every
  one the record of removed accounts holds and every one kept with a lab
  root an uninstall kept under another path (the install record's
  `kept_lab_roots`), skipping those in use.

## Variables

See `meta/argument_specs.yml`; the account data lives in `group_vars/all/main.yml`.

## Feature flags

None.

## Idempotency

Declarative user and group modules; group removals run only for actual members.
