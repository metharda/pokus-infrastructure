"""The pinned Ansible collections in the repository, and the release package.

``third_party/collections/`` holds Galaxy's artifact of every collection that
``ansible_collections.artifacts`` of ``versions.lock.yml`` pins, the same
bytes, so that nothing that installs them needs Galaxy; and ``NOTICE``, their
licenses, built from the files in each artifact (license texts,
``SPDX-License-Identifier`` lines, ``REUSE.toml`` annotations), not from the
licenses a collection declares; a declared license that no file carries is
listed as such. ``make lock-collections`` writes them along with the pins
(:func:`write_collections`); :func:`collection_problems` compares them with
the lock (``make lock-check``, the tests and the release package).

A release package is a tarball of the repository's tree at a ``vX.Y.Z`` tag
(``git archive``), which a CI job builds on each tag, with
``release/RELEASE.json`` added: the tag, the commit and the tree hash.
Bootstrap runs from the unpacked package without ``.git``: it computes the
tree hash of the unpacked files with git (a temporary index, the tree's own
``.gitignore`` and ``.gitattributes``, ``release/`` left out) and treats a
difference from ``RELEASE.json`` as a dirty tree. :func:`check_tree` checks
the same things here (``make release-package-check``, ``make lock-check``
inside an unpacked package, ``make test-distros``).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import posixpath
import re
import subprocess
import tarfile
import tempfile
import tomllib
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from pinka_lockcheck import artifact, checks

RELEASE_DIR = "release"
COLLECTIONS_DIR = "third_party/collections"
NOTICE = f"{COLLECTIONS_DIR}/NOTICE"
RELEASE_JSON = f"{RELEASE_DIR}/RELEASE.json"
PACKAGE_NAME = "pokus-infrastructure"
FORMAT = 1
# The first line of a license text is shown up to this many characters.
TITLE_WIDTH = 72
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)\Z")
HEX40_RE = re.compile(r"^[0-9a-f]{40}\Z")
SPDX_LINE_RE = re.compile(r"SPDX-License-Identifier:[ \t]*([^\r\n]+)")
REUSE_ID_RE = re.compile(r'SPDX-License-Identifier\s*=\s*"([^"]+)"')
SPDX_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]*\Z")
# Characters that end the identifier part of a comment line (closing markers).
SPDX_END_RE = re.compile(r"\s*(?:\*/|-->|#\}|%\}|\"\"\"|''').*\Z")


# What reading a damaged archive, JSON, YAML or text file raises.
UNREADABLE = (tarfile.TarError, zlib.error, EOFError, OSError, ValueError, yaml.YAMLError)


class PackageError(RuntimeError):
    """A pinned collection or a release package is refused; the message says why."""


@dataclass(frozen=True)
class Bundled:
    """One pinned collection artifact.

    Attributes:
        name: ``namespace.name``.
        version: Its locked version.
        url: Galaxy's download URL (the lock's pin).
        sha256: Its sha256 (the lock's pin).
        size: Its size in bytes.
        data: The artifact.
    """

    name: str
    version: str
    url: str
    sha256: str
    size: int
    data: bytes = field(repr=False)

    @property
    def file(self) -> str:
        """Its file name, as ``ansible-galaxy collection download`` names it."""
        return f"{self.name.replace('.', '-')}-{self.version}.tar.gz"


# --- what an artifact's files say about its licenses ------------------------------------------


def _ids(expression: str) -> list[str]:
    """The license identifiers of an SPDX expression (``A OR (B AND C)``).

    The expression is read token by token and ends at the first token that
    does not continue it, so prose after the identifier (a changelog that
    mentions ``SPDX-License-Identifier:``) names no license. An exception
    after ``WITH`` is not a license.
    """
    found: list[str] = []
    expect, exception = True, False
    for word in re.findall(r"[()]|[^\s()]+", expression):
        if word in "()":
            continue
        if expect:
            if not SPDX_ID_RE.fullmatch(word) or word in ("AND", "OR", "WITH"):
                break
            if not exception:
                found.append(word)
            expect, exception = False, False
        elif word in ("AND", "OR", "WITH"):
            expect, exception = True, word == "WITH"
        else:
            break
    return found


def _spdx(text: str) -> list[str]:
    found = []
    for match in SPDX_LINE_RE.finditer(text):
        found += _ids(SPDX_END_RE.sub("", match.group(1)))
    return found


@dataclass(frozen=True)
class Survey:
    """The license facts of one artifact, read from its files.

    Attributes:
        declared: ``collection_info.license`` of ``MANIFEST.json``.
        texts: License texts in the artifact (path and first line).
        named: Every license identifier its files name, with the number of
            files naming it (a file's own ``SPDX-License-Identifier`` line,
            its REUSE ``.license`` file, or a ``REUSE.toml`` annotation).
        uncarried: Declared licenses that no file names and no license text
            is named after.
        files: The number of files the artifact lists in ``FILES.json``.
        unnamed: Its files that name no license and are no license text.
    """

    declared: tuple[str, ...]
    texts: tuple[tuple[str, str], ...]
    named: tuple[tuple[str, int], ...]
    uncarried: tuple[str, ...]
    files: int
    unnamed: tuple[str, ...]


def survey(name: str, version: str, data: bytes) -> Survey:  # noqa: PLR0912 - one branch per kind of license fact
    """Read an artifact's license facts from its files.

    Args:
        name: ``namespace.name``.
        version: Its version.
        data: The artifact.

    Returns:
        The survey.

    Raises:
        artifact.ArtifactError: If the artifact does not pass its check.
    """
    info = artifact.check(name, version, data)
    files = artifact.members(data)
    texts = []
    for path in info["license_files"]:
        first = next((s.strip() for s in _text(files[path]).splitlines() if s.strip()), "")
        if len(first) > TITLE_WIDTH:
            first = first[: TITLE_WIDTH - 3].rstrip() + "..."
        texts.append((path, first))
    counts: dict[str, set[str]] = {}
    annotations: list[tuple[list[str], list[str]]] = []
    if "REUSE.toml" in files:
        try:
            reuse = tomllib.loads(_text(files["REUSE.toml"]))
        except tomllib.TOMLDecodeError:
            reuse = {}
        for entry in reuse.get("annotations") or []:
            paths = entry.get("path") or []
            paths = [paths] if isinstance(paths, str) else list(paths)
            ident = str(entry.get("SPDX-License-Identifier") or "")
            annotations.append(([str(p) for p in paths], _ids(ident)))
    unnamed: list[str] = []
    for path, content in files.items():
        if path in artifact.SPECIAL:
            continue
        if path.endswith(".license") and path.removesuffix(".license") in files:
            # A REUSE annotation, counted for the file it annotates.
            if not _spdx(_text(content)):
                unnamed.append(path)
            continue
        ids = _spdx(_text(content))
        if not ids and f"{path}.license" in files:
            ids = _spdx(_text(files[f"{path}.license"]))
        if not ids:
            for globs, annotated in annotations:
                if any(_glob(path, g) for g in globs):
                    ids = annotated
                    break
        for ident in ids:
            counts.setdefault(ident, set()).add(path)
        if not ids and path not in info["license_files"]:
            unnamed.append(path)
    declared = tuple(str(x) for x in info.get("license") or [])
    stems = {posixpath.splitext(posixpath.basename(p))[0] for p, _ in texts}
    uncarried = tuple(d for d in declared if d not in counts and d not in stems)
    named = tuple(sorted((ident, len(paths)) for ident, paths in counts.items()))
    total = sum(1 for path in files if path not in artifact.SPECIAL)
    return Survey(declared, tuple(texts), named, uncarried, total, tuple(sorted(unnamed)))


def _text(content: bytes) -> str:
    return content.decode("utf-8", errors="replace")


def _glob(path: str, pattern: str) -> bool:
    """REUSE.toml's path globs: ``*`` within a directory, ``**`` across them."""
    regex = re.escape(pattern).replace(r"\*\*", "\0").replace(r"\*", "[^/]*").replace("\0", ".*")
    return re.fullmatch(regex, path) is not None


def notice(bundled: Sequence[Bundled]) -> str:
    """``third_party/collections/NOTICE``: the licenses of the artifacts.

    Args:
        bundled: The artifacts, in the lock's order.

    Returns:
        The file's text.
    """
    lines = [
        "NOTICE: the Ansible collections in this directory",
        "",
        "These are the Ansible Galaxy artifacts pinned in versions.lock.yml",
        "(ansible_collections.artifacts), unchanged: the same bytes and the same",
        "sha256 as on Galaxy. make lock-collections writes them and this file; do",
        "not edit either. Each artifact keeps its own license texts inside it.",
        "",
        "This list is built from the files of each artifact (its license texts,",
        "the SPDX-License-Identifier lines of its files and its REUSE.toml",
        "annotations), not from the licenses it declares in its metadata.",
    ]
    for b in bundled:
        facts = survey(b.name, b.version, b.data)
        lines += [
            "",
            f"{b.name} {b.version}",
            f"  file: {b.file}",
            f"  sha256: {b.sha256}",
            f"  source: {b.url}",
            "  license texts in the artifact:",
        ]
        lines += [f"    {path}: {first}" for path, first in facts.texts] or ["    none"]
        lines.append("  licenses named by its files (SPDX identifiers, files naming each):")
        lines += [f"    {ident}: {count}" for ident, count in facts.named] or ["    none"]
        declared = ", ".join(facts.declared) or "none"
        lines.append(f"  licenses declared in its metadata (MANIFEST.json): {declared}")
        if facts.uncarried:
            lines.append(
                "  declared in its metadata but carried by no file in the artifact: "
                + ", ".join(facts.uncarried)
            )
        lines.append(f"  files in the artifact (FILES.json): {facts.files}")
        lines.append("  files naming no license and carrying no license text:")
        lines += [f"    {path}" for path in facts.unnamed] or ["    none"]
    return "\n".join(lines) + "\n"


# --- the collections of the lock --------------------------------------------------------------


# ``(name, version, url, sha256, size)``.
PinRow = tuple[str, str, str, str, int]


def pinned(doc: Mapping[str, Any]) -> tuple[list[PinRow], list[str]]:
    """The lock's pins, in the lock's order.

    Returns:
        The verified pins, and one line per locked collection without one.
    """
    section = checks.mapping(doc.get("ansible_collections"))
    collections = checks.mapping(section.get("collections"))
    artifacts = checks.mapping(section.get("artifacts"))
    if not collections:
        return [], ["the lock names no collections (ansible_collections.collections)"]
    found: list[PinRow] = []
    problems: list[str] = []
    for name, version in collections.items():
        entry = checks.mapping(artifacts.get(name))
        url, sha256, size = entry.get("url"), entry.get("sha256"), entry.get("size")
        if checks._verified(url, sha256) and isinstance(size, int):
            found.append((str(name), str(version), str(url), str(sha256), size))
        else:
            problems.append(f"{name} {version} has no verified artifact pin in the lock")
    return found, problems


def verify(  # noqa: PLR0917 - the fields of one pin, and the artifact
    name: str, version: str, url: str, sha256: str, size: int, data: bytes
) -> Bundled:
    """An artifact checked against its pin and with :func:`artifact.check`.

    Raises:
        PackageError: On any difference.
    """
    actual = hashlib.sha256(data).hexdigest()
    if actual != sha256:
        raise PackageError(f"{name} {version}: sha256 is {actual}, pinned {sha256}")
    if len(data) != size:
        raise PackageError(f"{name} {version}: size is {len(data)}, pinned {size}")
    try:
        artifact.check(name, version, data)
    except (artifact.ArtifactError, *UNREADABLE) as exc:
        raise PackageError(f"{name} {version}: the artifact is refused: {exc}") from exc
    return Bundled(name, version, url, sha256, size, data)


def _read(  # noqa: PLR0917 - the fields of one pin
    root: Path, name: str, version: str, url: str, sha256: str, size: int
) -> Bundled:
    """A pin's artifact in a tree's ``third_party/collections/``, checked.

    Raises:
        PackageError: If it is missing, differs from its pin or fails its check.
    """
    file = Bundled(name, version, url, sha256, size, b"").file
    try:
        data = (root / COLLECTIONS_DIR / file).read_bytes()
    except OSError as exc:
        raise PackageError(f"{name} {version}: {COLLECTIONS_DIR}/{file}: {exc}") from exc
    return verify(name, version, url, sha256, size, data)


def read_collections(root: Path, doc: Mapping[str, Any]) -> list[Bundled]:
    """The artifacts in a tree's ``third_party/collections/``, each checked against its pin.

    Args:
        root: The tree.
        doc: Lock document.

    Returns:
        The artifacts, in the lock's order.

    Raises:
        PackageError: If a pin is unverified, or an artifact is missing, differs
            from its pin or fails its check.
    """
    pins, problems = pinned(doc)
    if problems:
        raise PackageError("; ".join(problems))
    return [_read(root, *pin) for pin in pins]


def collection_problems(root: Path, doc: Mapping[str, Any]) -> list[str]:
    """Every difference between a tree's ``third_party/collections/`` and the lock.

    Args:
        root: The tree.
        doc: Lock document.

    Returns:
        One line per problem: a locked collection without a verified pin, an
        artifact that is missing, differs from its pin or fails its check, a
        file that is none of them, or a ``NOTICE`` that is not the one built
        from the artifacts (compared only when they are right).
    """
    pins, problems = pinned(doc)
    bundled: list[Bundled] = []
    for pin in pins:
        try:
            bundled.append(_read(root, *pin))
        except PackageError as exc:
            problems.append(str(exc))
    unpinned = bool(problems)
    wanted = {Bundled(*pin, b"").file for pin in pins} | {Path(NOTICE).name}
    directory = root / COLLECTIONS_DIR
    there = {p.name for p in directory.iterdir()} if directory.is_dir() else set()
    if extra := sorted(there - wanted):
        problems.append(f"{COLLECTIONS_DIR}: not pinned in the lock: {', '.join(extra)}")
    if unpinned or len(bundled) < len(pins):
        return problems
    try:
        text = (root / NOTICE).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        return [*problems, f"{NOTICE}: {exc}"]
    if text != notice(bundled):
        problems.append(f"{NOTICE} is not the notice built from the artifacts")
    return problems


def write_collections(root: Path, bundled: Sequence[Bundled]) -> None:
    """Write the artifacts and their ``NOTICE``, and delete the artifacts they replace.

    Args:
        root: The tree.
        bundled: Every pinned artifact, checked, in the lock's order.
    """
    text = notice(bundled)
    directory = root / COLLECTIONS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    for b in bundled:
        (directory / b.file).write_bytes(b.data)
    (root / NOTICE).write_text(text, encoding="utf-8")
    for old in set(directory.glob("*.tar.gz")) - {directory / b.file for b in bundled}:
        old.unlink()


# --- git ----------------------------------------------------------------------------------------


def _git(args: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None) -> bytes:
    done = subprocess.run(  # noqa: S603 - git with fixed arguments
        ["git", *args],  # noqa: S607 - git from PATH
        cwd=cwd,
        env=dict(env) if env is not None else None,
        capture_output=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    if done.returncode != 0:
        message = done.stderr.decode(errors="replace").strip()
        raise PackageError(f"git {' '.join(args[:2])}: {message}")
    return done.stdout


def _isolated_env(home: str) -> dict[str, str]:
    """Git without the user's or the system's configuration."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": home,
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def tree_hash(root: Path) -> str:
    """The git tree hash of an unpacked tree, ``release/`` left out.

    The same computation as bootstrap's: a temporary repository whose index
    takes every file the tree's ``.gitignore`` files do not ignore, with its
    ``.gitattributes``; no configuration of the user or the system applies.

    Args:
        root: The unpacked tree.

    Returns:
        The tree hash.

    Raises:
        PackageError: If git fails.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = _isolated_env(tmp)
        base = [
            "-c",
            f"safe.directory={root}",
            "-c",
            "core.fsmonitor=false",
            f"--git-dir={tmp}/git",
            f"--work-tree={root}",
        ]
        _git([*base, "init", "-q"], cwd=root, env=env)
        Path(tmp, "git", "info").mkdir(exist_ok=True)
        Path(tmp, "git", "info", "exclude").write_text(f"/{RELEASE_DIR}/\n", encoding="utf-8")
        _git([*base, "add", "-A"], cwd=root, env=env)
        return _git([*base, "write-tree"], cwd=root, env=env).decode().strip()


def _repo_root(start: Path) -> Path:
    return Path(_git(["rev-parse", "--show-toplevel"], cwd=start).decode().strip())


@dataclass(frozen=True)
class Source:
    """What a package is built from.

    Attributes:
        tag: The ``vX.Y.Z`` tag, or None for a test build of a commit.
        commit: The commit.
        tree: The repository's tree hash at the commit.
        time: The commit time (seconds), every member's mtime.
    """

    tag: str | None
    commit: str
    tree: str
    time: int

    @property
    def tree_ish(self) -> str:
        """The repository's tree at the commit, for ``git archive``."""
        return f"{self.commit}:"

    @property
    def version(self) -> str:
        """The package's version: the tag's ``X.Y.Z``, or ``0.0.0+<commit>``."""
        match = TAG_RE.match(self.tag or "")
        return ".".join(match.groups()) if match else f"0.0.0+{self.commit[:12]}"


def source(infra: Path, *, tag: str | None = None, ref: str = "HEAD") -> Source:
    """Resolve what to package.

    Args:
        infra: The root of a git checkout.
        tag: A ``vX.Y.Z`` tag (a release), or None.
        ref: The commit to package when no tag is given (test builds).

    Returns:
        The source.

    Raises:
        PackageError: On a malformed or unknown tag or ref, or a directory
            that is not the root of its checkout.
    """
    if tag is not None and not TAG_RE.match(tag):
        raise PackageError(f"{tag!r} is not a release tag (vX.Y.Z)")
    root = _repo_root(infra)
    if infra.resolve() != root.resolve():
        raise PackageError(f"{infra} is not the root of its git checkout ({root})")
    want = f"refs/tags/{tag}^{{commit}}" if tag else f"{ref}^{{commit}}"
    try:
        commit = _git(["rev-parse", "--verify", "--quiet", want], cwd=root).decode().strip()
    except PackageError:
        commit = ""
    if not HEX40_RE.match(commit):
        raise PackageError(f"{tag or ref} does not name a commit of this repository")
    tree = _git(["rev-parse", f"{commit}^{{tree}}"], cwd=root).decode().strip()
    time = int(_git(["show", "-s", "--format=%ct", commit], cwd=root).decode().strip())
    return Source(tag, commit, tree, time)


# --- the package ----------------------------------------------------------------------------------


def release_json(src: Source) -> str:
    """``release/RELEASE.json``: one key per line, so bootstrap reads it with sed."""
    record = {
        "format": FORMAT,
        "tag": src.tag,
        "version": src.version,
        "commit": src.commit,
        "infra_tree": src.tree,
    }
    return json.dumps(record, indent=2) + "\n"


def _normalized(info: tarfile.TarInfo, name: str, mtime: int) -> tarfile.TarInfo:
    info.name = name
    info.mtime = mtime
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.pax_headers = {}
    if info.isdir():
        info.mode = 0o755
    elif info.isfile():
        info.mode = 0o755 if info.mode & 0o111 else 0o644
    return info


def build(infra: Path, out: Path, *, tag: str | None = None, ref: str = "HEAD") -> Path:
    """Build the release package of a tag (or of a commit, for tests).

    The repository's tree comes from ``git archive`` (tracked files only). Its
    collections must match its own lock (:func:`collection_problems`). The
    tarball is reproducible: sorted members, the commit time as every mtime,
    owner root, no gzip timestamp.

    Args:
        infra: The root of a git checkout.
        out: Output directory; the package and its ``.sha256`` go there.
        tag: The release tag, or None.
        ref: The commit when no tag is given.

    Returns:
        The package.

    Raises:
        PackageError: If anything cannot be resolved or does not check out.
    """
    src = source(infra, tag=tag, ref=ref)
    root_dir = _repo_root(infra)
    archive = _git(["archive", "--format=tar", src.tree_ish], cwd=root_dir)
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        try:
            tar.extractall(tmp, filter="data")
            problems = collection_problems(Path(tmp), checks.load(Path(tmp, "versions.lock.yml")))
        except UNREADABLE as exc:
            raise PackageError(f"the tree at {src.commit}: {exc}") from exc
    if problems:
        raise PackageError("; ".join(problems))
    record = release_json(src)
    prefix = f"{PACKAGE_NAME}-{src.version}"
    out.mkdir(parents=True, exist_ok=True)
    package = out / f"{prefix}.tar.gz"
    members: list[tuple[tarfile.TarInfo, bytes | None]] = []
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for info in tar.getmembers():
            if info.type == tarfile.XGLTYPE:  # git archive's pax comment
                continue
            name = posixpath.normpath(f"{prefix}/{info.name}")
            extracted = tar.extractfile(info) if info.isfile() else None
            content = extracted.read() if extracted is not None else None
            members.append((_normalized(info, name, src.time), content))
    info = tarfile.TarInfo(f"{prefix}/{RELEASE_DIR}")
    info.type = tarfile.DIRTYPE
    members.append((_normalized(info, info.name, src.time), None))
    info = tarfile.TarInfo(f"{prefix}/{RELEASE_JSON}")
    info.size = len(record.encode())
    members.append((_normalized(info, info.name, src.time), record.encode()))
    members.sort(key=lambda m: m[0].name)
    raw = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w:", format=tarfile.PAX_FORMAT) as tar,
    ):
        for info, content in members:
            tar.addfile(info, io.BytesIO(content) if content is not None else None)
    package.write_bytes(raw.getvalue())
    digest = hashlib.sha256(raw.getvalue()).hexdigest()
    package.with_name(package.name + ".sha256").write_text(f"{digest}  {package.name}\n")
    return package


def unpack(package: Path, dest: Path) -> Path:
    """Unpack a package safely; the root directory of its tree.

    Raises:
        PackageError: If the tarball has more than one root, or a member
            that the ``data`` extraction filter refuses (absolute paths,
            ``..``, links leaving the tree, devices).
    """
    try:
        with tarfile.open(package, mode="r:gz") as tar:
            roots = {m.name.split("/", 1)[0] for m in tar.getmembers()}
            if len(roots) != 1:
                raise PackageError(
                    f"{package.name}: expected one top directory, found {sorted(roots)}"
                )
            tar.extractall(dest, filter="data")
    except UNREADABLE as exc:
        raise PackageError(f"{package.name}: {exc}") from exc
    return dest / roots.pop()


def check_tree(root: Path) -> list[str]:
    """Every problem of an unpacked package (empty: it checks out).

    Checks ``RELEASE.json`` against the tree (its tree hash), and the tree's
    collections against its own lock (:func:`collection_problems`).

    Args:
        root: The unpacked package.

    Returns:
        One line per problem.
    """
    problems: list[str] = []
    try:
        record = json.loads((root / RELEASE_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{RELEASE_JSON}: {exc}"]
    if not isinstance(record, dict):
        return [f"{RELEASE_JSON}: not a JSON object"]
    if record.get("format") != FORMAT:
        problems.append(f"{RELEASE_JSON}: format {record.get('format')!r}, expected {FORMAT}")
    tag = record.get("tag")
    if tag is not None and not TAG_RE.match(str(tag)):
        problems.append(f"{RELEASE_JSON}: tag {tag!r} is not vX.Y.Z")
    for key in ("commit", "infra_tree"):
        if not HEX40_RE.match(str(record.get(key) or "")):
            problems.append(f"{RELEASE_JSON}: {key} is not a 40-hex hash")
    try:
        actual = tree_hash(root)
    except PackageError as exc:
        problems.append(f"the tree hash cannot be computed: {exc}")
    else:
        if actual != record.get("infra_tree"):
            problems.append(
                f"the tree is {actual}, RELEASE.json records {record.get('infra_tree')}"
                " (files changed, added or removed)"
            )
    try:
        doc = checks.load(root / "versions.lock.yml")
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [*problems, f"versions.lock.yml: {exc}"]
    return problems + collection_problems(root, doc)


def check_package(package: Path) -> list[str]:
    """:func:`check_tree` of a package tarball, unpacked into a temporary directory."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            root = unpack(package, Path(tmp))
        except PackageError as exc:
            return [str(exc)]
        return check_tree(root)


def describe(problems: Iterable[str]) -> str:
    """One line per problem, for the command's output."""
    return "\n".join(f"package: {p}" for p in problems)
