---
title: How to record a full-install test on a real machine
type: how-to
audience: [developer]
applies_to: {infra: ">=0.1"}
last_verified: {date: null, rc: null, by: null}
description: Add the result file of a full-install test on a bare-metal, WSL2 or other machine to the repository, so that the environment's pending verification follows it.
---

# How to record a full-install test on a real machine

The full-install test installs the lab on a machine from scratch, resuming
bootstrap after a restart of WSL or of the machine where it asks for one, runs
bootstrap a second time, which must change nothing, and then `pinka doctor
--smoke`. It passed when the install finished, the second run reported
`changed=0` and doctor reported no failure and no warning the test does not
expect. It returns a result file; `make record-real-machine` adds it to
`tests/real-machine/results.yml`. While the latest result on a bare-metal
host passed, the environment `baremetal` is not pending verification; the
same holds for `wsl2` and a WSL2 host. The environment `vm` follows the
distribution tests instead
([How to test the distributions](test-distributions.md)).

!!! note "Prerequisites"
    - A checkout of pokus-infrastructure that has the tested commit.
    - The result file the test returned.

## Check the result file

The file holds exactly these fields, and nothing that identifies the machine:

```yaml
commit: "<the tested commit, 40 hex digits>"
tree: "<that commit's tree, 40 hex digits>"
role: bare-metal-host
environment: baremetal
tested_on: "2026-01-31"
result: passed
```

| Field | Values |
| --- | --- |
| `role` | `bare-metal-host`, `wsl2-host`, `vm-host` or `gpu-host` (one of the other three with a GPU). Only `bare-metal-host` and `wsl2-host` decide an environment's pending verification; results of the others are kept |
| `environment` | What preflight detected there: `baremetal`, `wsl2` or `vm`; it must fit the role |
| `tested_on` | The UTC day of the test, quoted: not after today, and not before the commit was made. The latest result is the one with the newest day; of one day, the one recorded last, so record them in the order the tests ran |
| `result` | `passed`, `failed` or `flaky` (it passed only on a retry, which does not count as passed). A test that was not run, or that its environment could not finish, has no result to record |

## Record it

1. Add the result after the earlier ones (none is replaced):

    <!-- qa:skip reason="needs the result file of a test on a real machine" -->
    ```bash
    make record-real-machine RESULT=<file>
    ```

    `<file>` is the result file. It is refused, and nothing is written, when a
    field is wrong or given twice, the checkout does not have the commit, the
    tree is not the commit's, the day cannot be true, or the same `passed`
    result is recorded already.

    Never edit `tests/real-machine/results.yml` by hand. To take back a
    wrong recording that is not committed yet, run
    `git checkout HEAD -- tests/real-machine/results.yml` and record every
    other result since the last commit again. To take back a committed one,
    revert every commit since then that changed the file, the newest first,
    and record the other results of those commits again.

2. Regenerate the support matrix:

    <!-- qa:run env=E0 -->
    ```bash
    make generate
    ```

3. When the pending verification of `baremetal` or `wsl2` changed, update what
   names it in the same commit, as for a distribution test
   ([Record the results](test-distributions.md#record-the-results), step 3).

4. Commit `tests/real-machine/results.yml` with what changed.

## Verify the result

The *Environments* table of `docs/support-matrix.md` shows `supported` for an
environment whose latest result passed, and `supported (pending
verification)` otherwise.
