"""The pinned Ansible collections of ``make setup``, from the repository.

``make setup`` checks the installed collections against the lock with
``ansible-galaxy collection verify --offline`` (every file against its
``FILES.json``) and, when anything differs, installs them again with
:func:`install_collections`: the artifacts in ``third_party/collections/``,
each compared with its sha256 and size in ``ansible_collections.artifacts`` of
``versions.lock.yml`` and checked by :mod:`pinka_lockcheck.artifact`, the
check ``make lock-collections`` and bootstrap apply, before ``ansible-galaxy``
installs it offline without dependencies. Nothing is downloaded. The same
verification runs afterwards.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pinka_lockcheck import bundle, checks

Runner = Callable[[Sequence[str]], int]


def _run(argv: Sequence[str]) -> int:
    return subprocess.run(list(argv), stdin=subprocess.DEVNULL, check=False).returncode  # noqa: S603


def install_collections(
    doc: Mapping[str, Any], root: Path, dest: Path, *, galaxy: str, run: Runner = _run
) -> None:
    """Install the locked collections into ``dest``.

    Args:
        doc: Lock document.
        root: The repository.
        dest: The collections path (``-p``).
        galaxy: The ``ansible-galaxy`` command.
        run: ``argv -> exit status``.

    Raises:
        checks.FetchRefusedError: If an artifact is missing, differs from its
            pin or fails its check (nothing is installed then), or the install
            fails.
    """
    try:
        found = bundle.read_collections(root, doc)
    except bundle.PackageError as exc:
        raise checks.FetchRefusedError(str(exc)) from exc
    # Exactly the checked artifacts: --offline contacts no server, --no-deps
    # resolves nothing beyond them.
    argv = [galaxy, "collection", "install", "--force", "--offline", "--no-deps", "-p", str(dest)]
    if run([*argv, *(str(root / bundle.COLLECTIONS_DIR / b.file) for b in found)]) != 0:
        raise checks.FetchRefusedError("ansible-galaxy could not install the checked artifacts")
