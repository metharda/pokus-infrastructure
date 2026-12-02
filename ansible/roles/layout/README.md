# layout

Creates the research space (`pinka_root`, default `/srv/pinka`) and the lab's
host paths from one data structure in
`group_vars/all/main.yml`: `pinka_layout` (relative to `pinka_root`),
`pinka_system_layout` (absolute paths) and `pinka_layout_user_mode` for
`users/<name>/`. The same data renders the layout table of
`docs/architecture.md`, so the documentation cannot drift from what the role
creates.

Default ACLs (`default_acl`) give the `pinka` group read and write access to
new files in `datasets/` and `shared/`. `state/<service>/` directories are
created by the service roles with the container's user ID.

Right after it creates the research space, the role records the lab root's
identity in the install record (`pinka_install_record`, `state:
lab_root`): its path, where its symbolic links lead, whether it is a mount
point, and the id of a marker written inside it first (`.pinka-lab-root`,
root's, 0600); every symbolic link on the way must be root's (a link's own
mode means nothing on Linux), and every directory holding one root's and
writable by neither group nor others. Every later
run checks that the lab root is still that one
and fails, naming each difference, when it is not; preflight checks the
same before anything changes (`docs/how-to/uninstall.md`, "The lab root").

## Variables

See `meta/argument_specs.yml`.

## Feature flags

None.

## Idempotency

Declarative file and ACL modules.
