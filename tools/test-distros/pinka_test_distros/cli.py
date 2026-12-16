"""``python -m pinka_test_distros`` (``make test-distros``, ``make record-real-machine``)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from pinka_lockcheck import bundle
from pinka_preflight.detect.os_release import OsRelease
from pinka_preflight.matrix import load_matrix, match_arch, match_os
from pinka_test_distros import aliases, checkmode, harness, real_machine, results, targets
from pinka_test_distros.incus import Incus, IncusError, Runner, run_command

INFRA = Path(__file__).resolve().parents[3]
TARGETS = INFRA / "tests" / "distros" / "targets.yml"
RESULTS = INFRA / "tests" / "distros" / "results.yml"
REAL_MACHINE_RESULTS = INFRA / "tests" / "real-machine" / "results.yml"
ANSWERS = INFRA / "tests" / "answers" / "ci.yml"
AUTHKEY_ENV = "PINKA_TEST_TAILSCALE_AUTHKEY"


def build_parser() -> argparse.ArgumentParser:
    """The command line.

    Returns:
        The parser.
    """
    parser = argparse.ArgumentParser(
        prog="pinka-test-distros",
        description="Bootstrap the lab in disposable Incus VMs, one per test target.",
        epilog=f"The VMs join the test tailnet with the ephemeral auth key in ${AUTHKEY_ENV}.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list the test targets and their last results")
    run = sub.add_parser("run", help="test the given targets (all without --target)")
    run.add_argument("--target", action="append", default=[], help="target id (repeatable)")
    run.add_argument("--project", default="pinka-test-distros", help="Incus project of the VMs")
    run.add_argument("--profile", default="default", help="Incus profile with network and disk")
    run.add_argument(
        "--out",
        type=Path,
        default=INFRA / "build" / "test-distros",
        help="directory for logs (default: build/test-distros)",
    )
    run.add_argument(
        "--keep",
        choices=harness.KEEP,
        default="failed",
        help="keep VMs never, after a failed test (default) or always; kept VMs are stopped",
    )
    run.add_argument(
        "--keep-running",
        action="store_true",
        help="leave kept VMs running (then more than one test VM can run at a time)",
    )
    run.add_argument(
        "--accept-unverified-images",
        action="store_true",
        help="run although the image aliases are not verified yet",
    )
    run.add_argument(
        "--accept-experimental",
        action="store_true",
        help="consent to the experimental tier for the targets on it on this VM host "
        "(an aarch64 host): their bootstraps get --accept-experimental, and their results "
        "record it",
    )
    run.add_argument(
        "--no-record", action="store_true", help="do not write tests/distros/results.yml"
    )
    images = sub.add_parser(
        "images",
        help="check each target's arches against the image remote's index",
    )
    images.add_argument(
        "--index", type=Path, help="a saved copy of the index instead of fetching it"
    )
    real = sub.add_parser(
        "record-real-machine",
        help="add the result file of a full-install test on a real machine to "
        "tests/real-machine/results.yml",
    )
    real.add_argument("file", type=Path, help="the result file the test returned")
    check = sub.add_parser(
        "check-mode",
        help="CI fast lane: the provider-agnostic roles (or, extended, the whole play) "
        "in check mode in a container",
    )
    check.add_argument("--image", required=True, help="key under containers.ci_images")
    check.add_argument(
        "--extended",
        action="store_true",
        help="run the whole play and skip components whose sources are not verified "
        "(listed as not tested)",
    )
    check.add_argument(
        "--summary",
        type=Path,
        help="file the extended run appends its Markdown summary to "
        "(default: $GITHUB_STEP_SUMMARY when set)",
    )
    check.add_argument("--keep", action="store_true", help="keep the container afterwards")
    return parser


def _git(*args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed git arguments
        ["git", "-C", str(INFRA), *args],  # noqa: S607 - git from PATH
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def commit_of(commit: str) -> real_machine.Commit | None:
    """Look up a commit of this repository.

    Args:
        commit: Full commit hash.

    Returns:
        Its tree and day, or None if the repository does not have it or the
        hash is another object's (a tree's, a tag's).
    """
    try:
        # Neither a replace ref nor a signature check may change the line.
        shown = _git(
            "--no-replace-objects",
            "show",
            "--no-patch",
            "--no-show-signature",
            "--format=%H %T %ct",
            f"{commit}^{{commit}}",
        )
    except subprocess.CalledProcessError:
        return None
    found, tree, seconds = shown.split()
    if found != commit:
        return None
    day = dt.datetime.fromtimestamp(int(seconds), dt.UTC).date().isoformat()
    return real_machine.Commit(tree, day)


def cmd_record_real_machine(file: Path) -> int:
    """Record a result of the full-install test on a real machine.

    Args:
        file: The result file.

    Returns:
        0 when it was recorded, 2 when it was refused.
    """
    today = dt.datetime.now(dt.UTC).date().isoformat()
    try:
        new = real_machine.record(REAL_MACHINE_RESULTS, file, commit_of, today)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"refused: {exc}\n")
        return 2
    print(
        f"recorded: {new['result']} on a {new['role']} ({new['environment']}, {new['tested_on']},"
        f" commit {new['commit'][:12]}) in tests/real-machine/results.yml;"
        " run make generate and commit both"
    )
    return 0


def lab_running(run: Runner) -> bool:
    """Whether this host is a lab host whose lab is up (experiments may be running).

    Args:
        run: Command runner.

    Returns:
        True if ``pinka-lab.target`` is active.
    """
    if not Path("/etc/pinka/lab.json").exists():
        return False
    return run(["systemctl", "is-active", "--quiet", "pinka-lab.target"], timeout=30).ok


def repo_archive(directory: Path) -> Path:
    """A tar archive of a clone of the repository at HEAD (with .git, without uncommitted files).

    Args:
        directory: Where to write it.

    Returns:
        The archive.
    """
    clone = directory / "pinka"
    subprocess.run(  # noqa: S603 - fixed git arguments
        ["git", "clone", "--quiet", "--no-local", str(INFRA), str(clone)],  # noqa: S607 - git from PATH
        check=True,
    )
    archive = directory / "pinka.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(clone, arcname="pinka")
    return archive


def host_arch() -> str:
    """The VM host's architecture, which its VMs have too."""
    return platform.machine()


def tier(target: targets.Target, arch: str) -> str:
    """A target's tier on a VM host, as preflight decides it there.

    The worse of its release's tier and the architecture's (a VM is a
    supported environment).

    Args:
        target: The target.
        arch: The VM host's architecture.

    Returns:
        The tier.
    """
    matrix = load_matrix()
    found = [
        str(match_os(matrix, OsRelease(id=target.os_id, version_id=target.version_id))["tier"]),
        str(match_arch(matrix, arch)["tier"]),
    ]
    order = list(matrix["tiers"])
    return max(found, key=order.index)


def cmd_images(index_file: Path | None, file: targets.TargetFile) -> int:
    """Check each target's ``arches`` against its remote's index.

    Args:
        index_file: A saved copy of the ``images`` index, or None to fetch it.
        file: The targets.

    Returns:
        0 when every target is as recorded, 1 when one differs, 2 when the
        index cannot be read.
    """
    try:
        if index_file is not None:
            index = json.loads(index_file.read_text(encoding="utf-8"))
            indexes = {"images": aliases.check(index, str(index_file))}
        else:
            indexes = {name: aliases.fetch(url) for name, url in aliases.INDEX.items()}
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"the image index cannot be read: {exc}\n")
        return 2
    found = aliases.differences(file, indexes)
    for line in found:
        print(line)
    if found:
        print(
            f"update arches in {TARGETS.relative_to(INFRA)}, and image_aliases"
            " (verified_on, source), to what the index has now"
        )
        return 1
    print(f"every target's arches match the index (recorded as verified on {file.verified_on})")
    return 0


def cmd_list(file: targets.TargetFile) -> int:
    """Print the targets and their last results on this host's architecture.

    Args:
        file: The targets.

    Returns:
        0.
    """
    recorded = results.latest(results.load(RESULTS), arch=host_arch())
    for t in file.targets:
        record = recorded.get(t.id)
        when = f" ({record['tested_on']})" if record else ""
        variant = t.firewall + (", SELinux enforcing" if t.selinux else "")
        print(f"{t.id:24} {t.image_ref:32} {variant:30} {results.status(record)}{when}")
    return 0


def cmd_run(  # noqa: PLR0911 - one exit per refusal
    args: argparse.Namespace, file: targets.TargetFile, run: Runner
) -> int:
    """Test the selected targets.

    Args:
        args: Parsed options.
        file: The targets.
        run: Command runner.

    Returns:
        0 if every test passed, 1 otherwise, 2 if the run was refused.
    """
    selected = file.select(args.target)
    if file.unverified and not args.accept_unverified_images:
        sys.stderr.write(f"refused: {file.unverified}; pass --accept-unverified-images\n")
        return 2
    arch = host_arch()
    imageless = [t for t in selected if arch not in t.arches]
    selected = [t for t in selected if arch in t.arches]
    tiers = {t.id: tier(t, arch) for t in selected}
    experimental = [t.id for t in selected if tiers[t.id] == "experimental"]
    if experimental and not args.accept_experimental:
        sys.stderr.write(
            f"refused: on this {arch} host, the experimental tier holds: {', '.join(experimental)};"
            " pass --accept-experimental to consent for them\n"
        )
        return 2
    if not selected:
        return not_run(imageless, arch, file)
    authkey = os.environ.get(AUTHKEY_ENV, "")
    if not authkey:
        sys.stderr.write(
            f"refused: set {AUTHKEY_ENV} to an ephemeral auth key of the test tailnet\n"
        )
        return 2
    if lab_running(run):
        sys.stderr.write("refused: the lab is running on this host; stop it first (pinka stop)\n")
        return 2
    if _git("status", "--porcelain"):
        sys.stderr.write("note: uncommitted changes are not tested; the VMs get HEAD\n")
    commit = _git("rev-parse", "HEAD")
    incus = Incus(run, args.project)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = args.out / stamp
    records = []
    with tempfile.TemporaryDirectory() as tmp:
        try:
            package = bundle.build(INFRA, Path(tmp, "release"), ref="HEAD")
        except bundle.PackageError as exc:
            sys.stderr.write(f"refused: the release package of HEAD: {exc}\n")
            return 2
        if problems := bundle.check_package(package):
            sys.stderr.write(bundle.describe(problems) + "\n")
            return 2
        secrets_env = Path(tmp, "secrets.env")
        secrets_env.touch(mode=0o600)
        secrets_env.write_text(f"PINKA_SECRET_TAILSCALE_AUTHKEY={authkey}\n", encoding="utf-8")
        settings = harness.Settings(
            repo_tar=repo_archive(Path(tmp)),
            package=package,
            answers=ANSWERS,
            commit=commit,
            out_dir=out_dir,
            secrets_env=secrets_env,
            profile=args.profile,
            keep=args.keep,
            keep_running=args.keep_running,
            arch=arch,
        )
        try:
            incus.ensure_project()
        except IncusError as exc:
            sys.stderr.write(f"incus: {exc}\n")
            return 2
        for target in selected:
            print(f"== {target.id}: {target.image_ref}", flush=True)
            test = harness.Test(target, incus, settings, tiers[target.id])
            record = test.run()
            records.append(record)
            kept = f" (kept: {test.name})" if test.kept else ""
            print(f"   {results.status(record)}{kept}; logs in {out_dir / target.id}", flush=True)
    if not args.no_record:
        results.update(RESULTS, records)
        print(
            f"recorded in {RESULTS.relative_to(INFRA)} (tested commit {commit[:12]});"
            " run make generate and commit both"
        )
    if imageless:
        return not_run(imageless, arch, file)
    return 0 if all(results.status(r) == "passed" for r in records) else 1


def not_run(imageless: list[targets.Target], arch: str, file: targets.TargetFile) -> int:
    """Name the targets not run for want of a VM image on this host's architecture.

    Args:
        imageless: Those targets.
        arch: The VM host's architecture.
        file: The targets.

    Returns:
        1 (they did not pass).
    """
    for t in imageless:
        print(
            f"== {t.id}: not run: the remote has no VM image of {t.image_ref} for {arch}"
            " (arches, "
            + (f"verified on {file.verified_on})" if file.verified_on else "not verified)"),
            flush=True,
        )
    return 1


def main(argv: list[str], run: Runner = run_command) -> int:
    """Entry point.

    Args:
        argv: Arguments without the program name.
        run: Command runner (tests replace it).

    Returns:
        Exit status.
    """
    args = build_parser().parse_args(argv)
    if args.command == "check-mode":
        step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
        summary = args.summary or (Path(step_summary) if step_summary else None)
        return checkmode.main(
            args.image,
            run,
            INFRA / "build" / "check-mode",
            extended=args.extended,
            commit=_git("rev-parse", "HEAD"),
            summary=summary,
            keep=args.keep,
        )
    if args.command == "record-real-machine":
        return cmd_record_real_machine(args.file)
    try:
        file = targets.load(TARGETS)
        if args.command == "list":
            return cmd_list(file)
        if args.command == "images":
            return cmd_images(args.index, file)
        return cmd_run(args, file, run)
    except targets.TargetError as exc:
        sys.stderr.write(f"pinka-test-distros: {exc}\n")
        return 2
