# Managed by pinka (ansible/roles/images/files/pinka_launched_search.py). Local changes will be overwritten.
"""Search everything a launched instance can read for words it must not hold.

The images role sends this program to the standard input of the instance's own
python3 (standard library only), so that no file of it lies in the instance:
it runs in an instance of the finished image that has just booted, like a target.

It searches, in any letter case, the names and contents of every file (binary
files, ``/var`` and what gzip, bzip2, xz and zip files hold included), the targets of
symbolic links, the names and descriptions of the units, the journal, the
command line and the environment of every process and the host name. Of
``/proc``, ``/sys`` and ``/dev``, which show the host's kernel, it reads only
``/dev/shm`` and the names in ``/dev``. A file it cannot read, a damaged
compressed file and one compressed with zstd or lz4 are reported like a match.
A gzip, bzip2 or xz file that ends too early is searched as far as it can be
decompressed: a running program may still write it, as PostgreSQL's backup does.

It does not find text in any other form: base64, a compressed file inside
another one, a zip file with something before its first member.

ASCII text matches inside a longer word too. UTF-16 and UTF-32 text matches only
with no ASCII letter next to it: nothing the images install writes such text, and the
Unicode library's data holds place names of every language in it, one of which
begins with a searched word.

``--run-id`` is a value the instance was launched with in
``OTEL_RESOURCE_ATTRIBUTES``. It may stand only in the environment of the
processes and in the file the telemetry agent reads it from.
"""

from __future__ import annotations

import argparse
import bz2
import itertools
import lzma
import os
import socket
import stat
import subprocess
import sys
import time
import zipfile
import zlib
from collections.abc import Callable, Iterator, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Protocol

CHUNK = 4 << 20
SMALL = 64 << 10
CONTEXT = 40
WIDE = (2, 4)  # bytes of a letter in UTF-16 and UTF-32
SKIP_TREES = ("proc", "sys")
DEV_TREES = ("shm",)
RUN_ID_FILES = ("run/otel-agent/resource.env",)
COMPRESSED: tuple[tuple[bytes, Callable[[], Decompressor]], ...] = (
    (b"\x1f\x8b\x08", lambda: zlib.decompressobj(wbits=31)),
    (b"\xfd7zXZ\x00", lzma.LZMADecompressor),
    (b"BZh", bz2.BZ2Decompressor),
)
ZIP = b"PK\x03\x04"
ZIP_ERRORS = (  # damaged, encrypted or packed in an unknown way
    *(zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError, OSError),
    *(RuntimeError, ValueError, OverflowError),
)
CLOSED = {b"\x28\xb5\x2f\xfd": "zstd", b"\x04\x22\x4d\x18": "lz4"}
COMMANDS = {
    "unit": ("systemctl", "list-units", "--all", "--full", "--plain", "--no-legend", "--no-pager"),
    "unit file": ("systemctl", "list-unit-files", "--full", "--no-legend", "--no-pager"),
    "journal": ("journalctl", "--all", "--output=export", "--no-pager"),
}


class Decompressor(Protocol):
    """What the decompressors of the standard library share."""

    @property
    def eof(self) -> bool: ...  # noqa: D102
    @property
    def unused_data(self) -> bytes: ...  # noqa: D102
    def decompress(self, data: bytes, /) -> bytes: ...  # noqa: D102


@dataclass
class Search:
    """The words, and what was found and read.

    Attributes:
        words: Lower-case words no place may hold.
        run_id: Lower-case value only its own places may hold; empty for none.
        findings: ``(kind, place, text around the match)``, each place and word once.
        files: Files read.
        size: Bytes read, decompressed.
        unread: Files that could not be read.
    """

    words: tuple[bytes, ...]
    run_id: bytes = b""
    findings: list[tuple[str, str, str]] = field(default_factory=list)
    files: int = 0
    size: int = 0
    unread: list[str] = field(default_factory=list)

    def text(self, kind: str, place: str, data: bytes, *, run_id: bool = True) -> None:
        """Search a text.

        Args:
            kind: What the text is.
            place: Where it is.
            data: The text.
            run_id: Whether the run's value is a finding here.
        """
        self.stream(kind, place, iter((data,)), run_id=run_id)

    def stream(self, kind: str, place: str, parts: Iterator[bytes], *, run_id: bool = True) -> None:
        """Search a text that comes in parts; a word across two parts is found.

        Args:
            kind: What the text is.
            place: Where it is.
            parts: The text.
            run_id: Whether the run's value is a finding here.
        """
        words = {*self.words, *((self.run_id,) if run_id and self.run_id else ())}
        left = set(words)
        # Enough for a word at the end of the data and two wide letters on each side of it.
        keep = 4 * (max((len(word) for word in words), default=0) + 4)
        rest = b""
        cut = False  # whether something before the data is no longer there
        for part in itertools.chain(filter(None, parts), (b"",)):
            self.size += len(part)
            data = rest + part.lower()
            for word in sorted(left):
                wide = (_wide_word(data, word, width, cut=cut, last=not part) for width in WIDE)
                at = max(data.find(word), *wide)
                if at >= 0:
                    left.discard(word)
                    around = data[max(0, at - CONTEXT) : at + len(word) + CONTEXT]
                    shown = "".join(
                        c if c.isprintable() else "." for c in around.decode("ascii", "replace")
                    )
                    self.findings.append((kind, place, shown))
            cut = cut or len(data) > keep
            rest = data[-keep:]


def _wide_word(data: bytes, word: bytes, width: int, *, cut: bool, last: bool) -> int:
    """Where a word stands in wide text with no ASCII letter next to it, or -1.

    In UTF-16 and UTF-32 the letters of a word stand ``width`` bytes apart with zeros
    between them, whatever the byte order; so does a letter next to the word.

    Args:
        data: Lower-case text.
        word: Lower-case word.
        width: Bytes of a letter.
        cut: Whether the text begins before the data. Then a word at its very start was
            judged with the part before.
        last: Whether the text ends with the data. If not, a word at its very end is left
            for the next part, which shows what follows it.
    """

    def letter(i: int) -> bool:
        """Whether an ASCII letter stands there: a byte with zeros around it."""
        around = data[max(0, i - width + 1) : i] + data[i + 1 : i + width]
        return data[i : i + 1].isalpha() and not around.strip(b"\0")

    zeros = bytes(width - 1)
    form = zeros.join(word[i : i + 1] for i in range(len(word)))
    at = data.find(form)
    while at >= 0:
        end = at + len(form)
        if end + 2 * (width - 1) >= len(data) and not last:
            return -1
        joined = (at >= width and letter(at - width)) or letter(end + width - 1)
        if not joined and not (cut and at < 2 * width - 1):
            return at
        at = data.find(form, at + 1)
    return -1


def _parts(stream: IO[bytes], size: int = CHUNK) -> Iterator[bytes]:
    while part := stream.read(size):
        yield part


def _decompressed(
    stream: IO[bytes], magic: bytes, new: Callable[[], Decompressor]
) -> Iterator[bytes]:
    """What a compressed file holds, one member after the other.

    What follows the last member is no compressed text: it was searched as it is.

    Args:
        stream: The file.
        magic: What a member begins with.
        new: Makes a decompressor.

    Raises:
        ValueError: If the file is damaged.
    """
    decompressor = new()
    data = b""
    for part in _parts(stream, SMALL):
        data += part
        while data:
            if decompressor.eof:
                data = data.lstrip(b"\0")  # padding
                if len(data) < len(magic):
                    break  # the next part shows whether another member follows
                if not data.startswith(magic):
                    return
                decompressor = new()
            try:
                yield decompressor.decompress(data)
            except (OSError, EOFError, zlib.error, lzma.LZMAError) as exc:
                raise ValueError("damaged compressed file") from exc
            data = decompressor.unused_data if decompressor.eof else b""


def namespace_files(mountinfo: Path) -> set[str]:
    """Files that stand for a namespace (Docker's in ``/run/docker/netns``): nobody can read them.

    Args:
        mountinfo: ``/proc/self/mountinfo``.

    Returns:
        Their paths without the leading ``/``.
    """
    mounts = (line.split() for line in mountinfo.read_text(encoding="utf-8").splitlines())
    return {m[4].lstrip("/") for m in mounts if m[m.index("-") + 1] == "nsfs"}


def search_files(search: Search, root: Path, closed: AbstractSet[str] = frozenset()) -> None:
    """Search the names, links and contents of every file below the root.

    Args:
        search: The search.
        root: ``/`` in an instance.
        closed: Files without contents (:func:`namespace_files`).
    """

    def failed(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):  # a running system removes folders
            search.unread.append(f"{error.filename}: {error.strerror}")

    for folder, folders, names in os.walk(root, onerror=failed):
        here = Path(folder)
        if here == root:
            folders[:] = [name for name in folders if name not in SKIP_TREES]
        elif here == root / "dev":
            for name in folders:
                search.text("name", f"dev/{name}", os.fsencode(name))
            folders[:] = [name for name in folders if name in DEV_TREES]
        for name in (*folders, *names):
            path = here / name
            place = path.relative_to(root).as_posix()
            search.text("name", place, os.fsencode(name))
            try:
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    search.text("link", place, os.fsencode(path.readlink()))
                elif stat.S_ISREG(mode) and place not in closed:
                    _content(search, path, place)
            except FileNotFoundError:
                continue  # a running system removes files
            except OSError as exc:
                search.unread.append(f"{place}: {exc.strerror}")


def _content(search: Search, path: Path, place: str) -> None:
    run_id = place not in RUN_ID_FILES
    with path.open("rb") as stream:
        head = stream.read(6)
        stream.seek(0)
        search.files += 1
        search.stream("content", place, _parts(stream), run_id=run_id)
        for magic, new in COMPRESSED:
            if head.startswith(magic):
                stream.seek(0)
                parts = _decompressed(stream, magic, new)
                try:
                    search.stream("compressed content", place, parts, run_id=run_id)
                except ValueError as exc:
                    search.unread.append(f"{place}: {exc}")
    for magic, name in CLOSED.items():
        if head.startswith(magic):
            search.unread.append(f"{place}: {name} cannot be decompressed here")
    if head.startswith(ZIP):
        try:
            with zipfile.ZipFile(path) as archive:
                for member in archive.infolist():
                    with archive.open(member) as inside:
                        search.stream("compressed content", place, _parts(inside), run_id=run_id)
        except ZIP_ERRORS as exc:
            search.unread.append(f"{place}: {str(exc) or type(exc).__name__}")


def search_system(search: Search, proc: Path) -> None:
    """Search the units, the journal, the processes and the host name.

    Args:
        search: The search.
        proc: ``/proc``.

    Raises:
        OSError: If a program is missing.
        subprocess.CalledProcessError: If one fails.
    """
    for kind, command in COMMANDS.items():
        with subprocess.Popen(command, stdout=subprocess.PIPE) as process:  # noqa: S603 - fixed
            if process.stdout is not None:
                search.stream(kind, " ".join(command[:2]), _parts(process.stdout))
        if process.returncode != 0:
            raise subprocess.CalledProcessError(process.returncode, command)
    for process_dir in sorted(proc.glob("[0-9]*")):
        if process_dir.name == str(os.getpid()):
            continue  # the words stand in this program's own command line
        try:
            search.text("command line", str(process_dir), (process_dir / "cmdline").read_bytes())
            environ = (process_dir / "environ").read_bytes()
            search.text("environment", str(process_dir), environ, run_id=False)
        except (FileNotFoundError, ProcessLookupError):
            continue  # it ended
        except OSError as exc:
            search.unread.append(f"{process_dir}: {exc.strerror}")
    search.text("host name", "hostname", socket.gethostname().encode())


def main(argv: Sequence[str]) -> int:
    """Search the instance this runs in.

    Args:
        argv: Arguments without the program name.

    Returns:
        0 when nothing was found, 1 when something was or a place could not be read.
    """
    parser = argparse.ArgumentParser(prog="launched-search")
    parser.add_argument("--run-id", default="")
    parser.add_argument("words", nargs="+")
    args = parser.parse_args(list(argv))
    search = Search(
        words=tuple(word.lower().encode() for word in args.words),
        run_id=args.run_id.lower().encode(),
    )
    start = time.monotonic()
    search_files(search, Path("/"), namespace_files(Path("/proc/self/mountinfo")))
    search_system(search, Path("/proc"))
    for kind, place, text in search.findings:
        print(f"{kind} {place}: {text}")
    for problem in search.unread:
        print(f"not read: {problem}")
    print(
        f"{len(search.findings)} finding(s), {len(search.unread)} not read; {search.files} files,"
        f" {search.size >> 20} MiB, {time.monotonic() - start:.1f} s"
    )
    return 1 if search.findings or search.unread else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
