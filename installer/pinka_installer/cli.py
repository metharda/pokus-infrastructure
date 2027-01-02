"""``python -m pinka_installer``: the TUI, and the answers replay of ``bootstrap.sh --answers``.

Bootstrap runs these commands with the installer environment
(``/opt/pinka/installer-venv``) as root:

- ``describe --answers FILE`` prints the machine name, the mode, the
  snapshot to restore and the consent to MOK enrollment of an answers file as
  ``key=value`` lines;
- ``apply --answers FILE --vault-password-file FILE`` writes host_vars with the
  researchers, the vault and the answers file, unless the answers would undo a
  change of the researchers made on the machine since; with a
  platform it first inspects the release with the platform tool (its checks,
  and the database roles and secrets it needs in the vault);
- ``plan --machine NAME --output FILE`` writes the machine's requirements plan
  from host_vars, group_vars and models.lock.yml, which
  bootstrap passes to preflight (``--plan``) and to the play;
- ``tui`` starts the installer TUI on the terminal.

Exit status: 0 done, 1 operator action needed (the reason is printed), 2 usage.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path

from pinka_installer import answers as answers_mod
from pinka_installer import apply, people, release, vault
from pinka_installer import plan as plan_mod
from pinka_installer.answers import Answers
from pinka_installer.paths import Paths

EXIT_OK = 0
EXIT_ACTION = 1


def build_parser() -> argparse.ArgumentParser:
    """The command line.

    Returns:
        The parser.
    """
    parser = argparse.ArgumentParser(
        prog="pinka-installer",
        description="The pinka installer: TUI and answers replay (run by bootstrap.sh).",
    )
    parser.add_argument("--infra", type=Path, default=None, help="root of the checkout")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("validate", help="check an answers file")
    check.add_argument("--answers", type=Path, required=True, help="the answers file")
    describe = sub.add_parser(
        "describe", help="print machine, mode, snapshot and MOK consent of answers"
    )
    describe.add_argument("--answers", type=Path, required=True, help="the answers file")
    replay = sub.add_parser("apply", help="write the files of an answers file (non-interactive)")
    replay.add_argument("--answers", type=Path, required=True, help="the answers file")
    replay.add_argument("--machine", default="", help="must match the answers (from --machine)")
    replay.add_argument(
        "--vault-password-file",
        type=Path,
        required=True,
        help="file with the vault password (0600): encrypts a new vault or opens the existing one",
    )
    replay.add_argument(
        "--replace-platform",
        default="",
        metavar="NAME",
        help="the active platform the answers' platform may replace (from --replace-platform)",
    )
    requirements = sub.add_parser(
        "plan", help="write the machine's requirements plan for preflight --plan"
    )
    requirements.add_argument("--machine", required=True, help="the machine (host_vars/<name>.yml)")
    requirements.add_argument(
        "--output", type=Path, default=None, help="the plan file (default: standard output)"
    )
    tui = sub.add_parser("tui", help="start the installer TUI")
    tui.add_argument("--machine", default="", help="machine name given to bootstrap")
    tui.add_argument("--answers", type=Path, default=None, help="answers to start from")
    tui.add_argument(
        "--bootstrap-arg",
        action="append",
        default=[],
        help="option passed on to the non-interactive bootstrap the TUI runs (repeatable)",
    )
    return parser


def _load(path: Path, paths: Paths) -> answers_mod.Answers | None:
    try:
        return answers_mod.load(path, apply.context(paths))
    except answers_mod.AnswersError as exc:
        sys.stderr.write(f"pinka-installer: {path} cannot be used:\n")
        for problem in exc.problems:
            sys.stderr.write(f"  {problem}\n")
        return None
    except OSError as exc:
        sys.stderr.write(f"pinka-installer: cannot read {path}: {exc.strerror}\n")
        return None


def cmd_validate(args: argparse.Namespace, paths: Paths) -> int:
    """Check an answers file.

    Args:
        args: Parsed options.
        paths: Installer paths.

    Returns:
        Exit status.
    """
    loaded = _load(args.answers, paths)
    if loaded is None:
        return EXIT_ACTION
    print(f"{args.answers}: valid answers for {loaded.machine.name}")
    return EXIT_OK


def cmd_describe(args: argparse.Namespace, paths: Paths) -> int:
    """Print what bootstrap needs to know of an answers file (``key=value`` lines).

    Args:
        args: Parsed options.
        paths: Installer paths.

    Returns:
        Exit status.
    """
    loaded = _load(args.answers, paths)
    if loaded is None:
        return EXIT_ACTION
    print(f"machine={loaded.machine.name}")
    print(f"mode={loaded.mode}")
    print(f"snapshot={loaded.restore_snapshot if loaded.mode == 'restore' else ''}")
    consent = loaded.gpu.install_driver == "auto" and loaded.gpu.accept_mok_enrollment
    print(f"accept_mok_enrollment={'true' if consent else 'false'}")
    return EXIT_OK


def _people_agree(loaded: Answers, file: Path, paths: Paths) -> bool:
    """Whether the answers keep the machine's changes of its researchers; says what not."""
    try:
        undone = people.conflicts(loaded, people.on_host(paths, loaded.machine.name))
    except people.PeopleError as exc:
        sys.stderr.write(f"pinka-installer: {exc}\n")
        return False
    if undone:
        sys.stderr.write(f"pinka-installer: {file} and the machine do not agree:\n")
        sys.stderr.writelines(f"  {line}\n" for line in undone)
        sys.stderr.write(
            "  Make the same change in both (docs/how-to/manage-researchers.md); nothing was "
            "written.\n"
        )
    return not undone


def cmd_apply(args: argparse.Namespace, paths: Paths) -> int:
    """Write the files of an answers file (``bootstrap.sh --answers``).

    Args:
        args: Parsed options.
        paths: Installer paths.

    Returns:
        Exit status.
    """
    loaded = _load(args.answers, paths)
    if loaded is None:
        return EXIT_ACTION
    if args.machine and args.machine != loaded.machine.name:
        sys.stderr.write(
            f"pinka-installer: --machine {args.machine} but the answers are for "
            f"{loaded.machine.name}\n"
        )
        return EXIT_ACTION
    if not _people_agree(loaded, args.answers, paths):
        return EXIT_ACTION
    needs = release.Needs()
    if loaded.has_platform:
        # The release's database roles and secrets (and its own checks) before any file.
        inspected = release.inspect(
            loaded, paths.versions_lock, full=True, replace=args.replace_platform
        )
        for line in inspected.problems or ([inspected.error] if inspected.error else []):
            sys.stderr.write(f"pinka-installer: the platform release: {line}\n")
        if not inspected.ok:
            return EXIT_ACTION
        needs = inspected.needs
        for warning in inspected.found.get("warnings", []):
            print(f"warning: {warning}")
    try:
        password = apply.read_password_file(args.vault_password_file)
        result = apply.plan(
            loaded,
            paths,
            apply.environment_secrets(needs.secrets),
            password,
            smt_cores=apply.read_smt_cores(),
            needs=needs,
        )
    except (OSError, vault.VaultError) as exc:
        sys.stderr.write(f"pinka-installer: {exc}\n")
        return EXIT_ACTION
    written = result.write()
    for path in written:
        shown = path.relative_to(paths.infra) if path.is_relative_to(paths.infra) else path
        print(f"wrote {shown}")
    if not written:
        print("nothing to change")
    for warning in result.warnings:
        print(f"warning: {warning}")
    if result.shown_once:
        print(
            "note: the generated restic password is in the vault (vault_restic_password); "
            "keep a copy outside this host: without it the backups cannot be restored"
        )
    return EXIT_OK


def cmd_plan(args: argparse.Namespace, paths: Paths) -> int:
    """Write the machine's requirements plan (``preflight --plan``).

    Args:
        args: Parsed options.
        paths: Installer paths.

    Returns:
        Exit status.
    """
    try:
        found = plan_mod.machine_plan(paths, args.machine)
    except (plan_mod.PlanError, OSError) as exc:
        sys.stderr.write(f"pinka-installer: the requirements plan: {exc}\n")
        return EXIT_ACTION
    text = json.dumps(found, indent=2, sort_keys=True) + "\n"
    if args.output is None:
        sys.stdout.write(text)
    else:
        args.output.write_text(text, encoding="utf-8")
    return EXIT_OK


def cmd_tui(args: argparse.Namespace, paths: Paths) -> int:
    """Start the installer TUI.

    Args:
        args: Parsed options.
        paths: Installer paths.

    Returns:
        Exit status of the installation.
    """
    from pinka_installer.tui.app import run  # noqa: PLC0415 - Textual only for the TUI

    return run(
        paths, machine=args.machine, answers=args.answers, bootstrap_args=list(args.bootstrap_arg)
    )


COMMANDS: dict[str, Callable[[argparse.Namespace, Paths], int]] = {
    "validate": cmd_validate,
    "describe": cmd_describe,
    "apply": cmd_apply,
    "plan": cmd_plan,
    "tui": cmd_tui,
}


def main(argv: list[str]) -> int:
    """Entry point.

    Args:
        argv: Arguments without the program name.

    Returns:
        Exit status.
    """
    args = build_parser().parse_args(argv)
    paths = Paths(infra=args.infra.resolve()) if args.infra else Paths()
    return COMMANDS[args.command](args, paths)
