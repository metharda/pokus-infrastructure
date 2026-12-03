"""The lab root's identity: one rule, the same in preflight, the install record, uninstall, doctor.

The four copies of the rule are the same text (compared here), and one table of cases runs
through each. ``data/mountinfo/vm-linux-6.18.txt`` is ``/proc/self/mountinfo`` as a Linux 6.18
virtual machine wrote it (its lines naming the machine's own tool mounts left out); the lines a
lab root on a disk of its own adds are written in the same form.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pinka_install_record as record_mod
import pinka_uninstall as uninstall_mod
import pytest
from pinka_lab import checks as doctor_mod

from pinka_preflight.detect import conflicts as preflight_mod

ROOT = Path(__file__).resolve().parents[2]
COPIES = {
    "preflight": ROOT / "preflight/pinka_preflight/detect/conflicts.py",
    "install_record": ROOT / "ansible/roles/install_record/library/pinka_install_record.py",
    "uninstall": ROOT / "ansible/roles/uninstall/library/pinka_uninstall.py",
    "doctor": ROOT / "tools/pinka-lab/pinka_lab/checks.py",
}
MODULES: dict[str, Any] = {
    "preflight": preflight_mod,
    "install_record": record_mod,
    "uninstall": uninstall_mod,
    "doctor": doctor_mod,
}
REAL = (Path(__file__).parent / "data/mountinfo/vm-linux-6.18.txt").read_text(encoding="utf-8")
# A lab root on a disk of its own, as the kernel lists it (a space escaped as \040).
OWN_DISK = "48 27 254:96 / /srv/pinka rw,relatime shared:30 - ext4 /dev/vdg rw\n"
ESCAPED = "49 27 254:112 / /srv/lab\\040one rw,relatime - xfs /dev/vdh rw\n"
ID = "0123456789abcdef0123456789abcdef"
RECORDED = {
    "path": "/srv/pinka",
    "real": "/srv/pinka",
    "id": ID,
    "mount_point": True,
    "mount": {
        "point": "/srv/pinka",
        "source": "/dev/vdg",
        "fstype": "ext4",
        "major_minor": "254:96",
    },
}


def block(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index("# --- The lab root's identity")
    return text[start : text.index("# --- end of the lab root's identity", start)]


def test_the_four_copies_are_the_same_text() -> None:
    texts = {name: block(path) for name, path in COPIES.items()}
    assert len(set(texts.values())) == 1, sorted(texts)


@pytest.mark.parametrize("name", sorted(MODULES))
def test_the_recorded_real_mount_table_is_read(name: str) -> None:
    mod = MODULES[name]
    mounts = mod.lab_root_mounts(REAL)
    assert len(mounts) == len(REAL.splitlines())
    root = mod.lab_root_holding_mount(mounts, "/srv/pinka")
    assert root == {
        "id": "27",
        "parent": "1",
        "root": "/",
        "point": "/",
        "major_minor": "254:0",
        "fstype": "ext4",
        "source": "/dev/vda",
    }
    # The kernel lists /proc, /sys and /dev before /, their parent: the tree decides, not the
    # line order.
    for point in ("/proc", "/sys", "/dev", "/sys/fs/cgroup/cpu"):
        assert mod.lab_root_holding_mount(mounts, point)["point"] == point
    # The second /dev/pts is mounted on the first: the one stacked on top is reached.
    assert mod.lab_root_holding_mount(mounts, "/dev/pts/0")["major_minor"] == "0:26"
    own = mod.lab_root_mounts(REAL + OWN_DISK + ESCAPED)
    assert mod.lab_root_holding_mount(own, "/srv/pinka/state")["source"] == "/dev/vdg"
    assert mod.lab_root_holding_mount(own, "/srv/lab one")["fstype"] == "xfs"
    # A line without the separator, or a short one, is passed over.
    assert mod.lab_root_mounts("garbage\n1 2 3:4 / /x rw\n") == []
    # No root mount (the process's root missing from the table): nothing is reached.
    assert mod.lab_root_holding_mount(mod.lab_root_mounts(OWN_DISK), "/srv/pinka") == {}


# Uninstall's read-only guard binds a data directory onto itself: on the root file system,
# and on the lab root's own disk. A bind of another directory is a mount of its own.
GUARD_ON_ROOT = "60 27 254:0 /srv/pinka /srv/pinka ro,relatime - ext4 /dev/vda rw\n"
GUARD_ON_OWN = "61 48 254:96 / /srv/pinka ro,relatime shared:30 - ext4 /dev/vdg rw\n"
OTHER_BIND = "62 27 254:0 /data/other /srv/pinka rw,relatime - ext4 /dev/vda rw\n"


@pytest.mark.parametrize("name", sorted(MODULES))
def test_a_directory_bound_onto_itself_changes_nothing(name: str) -> None:
    mod = MODULES[name]
    plain = mod.lab_root_mounts(REAL + GUARD_ON_ROOT)
    assert mod.lab_root_holding_mount(plain, "/srv/pinka")["point"] == "/"
    own = mod.lab_root_mounts(REAL + OWN_DISK + GUARD_ON_OWN)
    assert mod.lab_root_holding_mount(own, "/srv/pinka")["id"] == "48"
    other = mod.lab_root_mounts(REAL + OTHER_BIND)
    assert mod.lab_root_holding_mount(other, "/srv/pinka")["id"] == "62"
    # A file system mounted over the lab root's own lies over it.
    over = mod.lab_root_mounts(
        REAL + OWN_DISK + "63 48 254:128 / /srv/pinka rw - xfs /dev/vdi rw\n"
    )
    assert mod.lab_root_holding_mount(over, "/srv/pinka")["source"] == "/dev/vdi"


# Mounted at /srv, then the lab root's disk at /srv/pinka, then another file system over /srv:
# the last covers the lab root's disk, which keeps its parent (mount 40).
COVERED = (
    "27 1 254:0 / / rw - ext4 /dev/vda rw\n"
    "40 27 254:16 / /srv rw - ext4 /dev/vdb rw\n"
    "48 40 254:96 / /srv/pinka rw - ext4 /dev/vdg rw\n"
    "70 40 254:32 / /srv rw - xfs /dev/vdc rw\n"
)


@pytest.mark.parametrize("name", sorted(MODULES))
def test_a_mount_over_a_parent_covers_the_lab_roots(name: str) -> None:
    mod = MODULES[name]
    reached = mod.lab_root_holding_mount(mod.lab_root_mounts(COVERED), "/srv/pinka")
    assert reached["source"] == "/dev/vdc"  # the lab root's disk is hidden below
    problems = mod.lab_root_problems(
        RECORDED, "/srv/pinka", "/srv/pinka", mod.lab_root_mounts(COVERED), (ID, "")
    )
    assert problems == [
        "/srv/pinka is no mount point now, and was one when pinka recorded it (ext4 /dev/vdg): "
        "is its file system mounted?"
    ]
    # Deeper first, then a mount over its parent's point: the same.
    nested = COVERED.replace("70 40 254:32 / /srv ", "71 40 254:32 / /srv/x ").replace(
        "48 40 254:96 / /srv/pinka ", "48 40 254:96 / /srv/x/pinka "
    )
    found = mod.lab_root_holding_mount(mod.lab_root_mounts(nested), "/srv/x/pinka")
    assert found["source"] == "/dev/vdc"


@pytest.mark.parametrize("name", sorted(MODULES))
@pytest.mark.parametrize(
    "table",
    [
        # Two root mounts (both parents missing): undecided, never the first by line order.
        "100 99 0:50 / / rw - tmpfs tmpfs rw\n27 1 254:0 / / rw - ext4 /dev/vda rw\n",
        # A mount id twice on the way down: never followed in a loop.
        "27 1 254:0 / / rw - ext4 /dev/vda rw\n40 27 254:16 / /srv rw - ext4 /dev/vdb rw\n"
        "27 40 254:32 / /srv/pinka rw - ext4 /dev/vdc rw\n",
        "27 1 254:0 / / rw - ext4 /dev/vda rw\n40 27 254:16 / /srv rw - ext4 /dev/vdb rw\n"
        "40 27 254:32 / /srv/pinka rw - ext4 /dev/vdc rw\n",
        # The root mount's own id twice.
        "27 1 254:0 / / rw - ext4 /dev/vda rw\n27 1 0:60 / /run/x rw - tmpfs tmpfs rw\n",
        # No root mount at all.
        OWN_DISK,
        "",
    ],
)
def test_a_table_without_one_root_mount_is_refused(name: str, table: str) -> None:
    mod = MODULES[name]
    mounts = mod.lab_root_mounts(table)
    assert mod.lab_root_holding_mount(mounts, "/srv/pinka") == {}
    problems = mod.lab_root_problems(RECORDED, "/srv/pinka", "/srv/pinka", mounts, (ID, ""))
    assert problems == [
        "the mount table (/proc/self/mountinfo) does not lead to it from one root mount (run "
        "this on the host itself, not in a chroot)"
    ]


@pytest.mark.parametrize("name", sorted(MODULES))
def test_an_id_twice_off_the_way_down_changes_nothing(name: str) -> None:
    # A read across an unmount and a mount elsewhere (ids are reused): the lab root's way is
    # still decided.
    mod = MODULES[name]
    churn = "90 27 0:60 / /run/x rw - tmpfs tmpfs rw\n90 27 0:61 / /run/y rw - tmpfs tmpfs rw\n"
    mounts = mod.lab_root_mounts(REAL + OWN_DISK + churn)
    assert mod.lab_root_holding_mount(mounts, "/srv/pinka")["id"] == "48"


@pytest.mark.parametrize("name", sorted(MODULES))
def test_a_lab_root_being_purged_is_refused_by_every_copy(name: str) -> None:
    mod = MODULES[name]
    problems = mod.lab_root_problems(
        {**RECORDED, "purging": True}, "/srv/pinka", "/srv/pinka", [], (ID, "")
    )
    assert problems == [
        "an uninstall with --purge-data was deleting it and did not finish: run the uninstall "
        "again with --purge-data"
    ]


def looker(table: Mapping[str, tuple[str | None, bool, int] | None]) -> Callable[[str], Any]:
    """A ``look`` from path to (link target, root's, mode), or None for a path that does not
    exist; a path not named is root's 0755."""

    def look(path: str) -> dict[str, object] | None:
        found = table.get(path, (None, True, 0o755))
        if found is None:
            return None
        link, root, mode = found
        return {"link": link, "root": root, "mode": mode}

    return look


def loose(directory: str, path: str) -> str:
    return (
        f"{directory}, on the way to {path}, is not root's alone (root's and writable by neither "
        "group nor others)"
    )


@pytest.mark.parametrize("name", sorted(MODULES))
def test_every_directory_on_the_way_and_every_link_are_roots_alone(name: str) -> None:
    mod = MODULES[name]
    safe = {"/srv": ("/data", True, 0o777), "/data": (None, True, 0o755)}
    assert mod.lab_root_link_problems("/srv/pinka", looker(safe)) == []
    assert mod.lab_root_link_problems("/srv/pinka", looker({})) == []  # no link at all
    # The link itself not root's.
    owned = {**safe, "/srv": ("/data", False, 0o777)}
    assert mod.lab_root_link_problems("/srv/pinka", looker(owned)) == [
        "the symbolic link /srv is not root's"
    ]
    # A directory on the way writable by group or others, or not root's: the one holding a link,
    # one above it, one on the way to a link's target, and one on a path with no link at all.
    for holder in ((True, 0o775), (True, 0o757), (False, 0o755), (True, 0o1777)):
        assert mod.lab_root_link_problems("/srv/pinka", looker({**safe, "/": (None, *holder)})) == [
            loose("/", "/srv/pinka")
        ], holder
        above = {"/home": (None, *holder), "/home/op/lab": ("/data/lab", True, 0o777)}
        assert mod.lab_root_link_problems("/home/op/lab/pinka", looker(above)) == [
            loose("/home", "/home/op/lab/pinka")
        ], holder
        target = {**safe, "/data": (None, *holder)}
        assert mod.lab_root_link_problems("/srv/pinka", looker(target)) == [
            loose("/data", "/srv/pinka")
        ], holder
        plain = {"/home/op": (None, *holder)}
        assert mod.lab_root_link_problems("/home/op/lab", looker(plain)) == [
            loose("/home/op", "/home/op/lab")
        ], holder
    # The lab root itself is not on the way to it.
    assert (
        mod.lab_root_link_problems("/srv/pinka", looker({"/srv/pinka": (None, False, 0o777)})) == []
    )
    # A link in a link's target is followed and judged the same: /data/pinka is another link,
    # and /mnt, on the way to its target, is judged too.
    chain = {
        "/srv": ("/data", True, 0o777),
        "/data/pinka": ("/mnt/lab", False, 0o777),
        "/data": (None, True, 0o1777),
        "/mnt": (None, False, 0o755),
    }
    assert mod.lab_root_link_problems("/srv/pinka", looker(chain)) == [
        loose("/data", "/srv/pinka"),
        "the symbolic link /data/pinka is not root's",
        loose("/mnt", "/srv/pinka"),
    ]
    # A relative target resolves against the link's own directory; ".." after a link against
    # the directory it led to: /srv/lab -> ../data/pinka, /data/pinka -> ./lab2 (in /data).
    relative = {
        "/srv/lab": ("../data/pinka", True, 0o777),
        "/data/pinka": ("./lab2", True, 0o777),
        "/data": (None, True, 0o775),
    }
    assert mod.lab_root_link_problems("/srv/lab", looker(relative)) == [loose("/data", "/srv/lab")]
    # A directory on the way that does not exist or cannot be looked at (look gives None for
    # both) is named, and the walk ends there: nothing past it is judged.
    gone = {"/srv": None, "/srv/pinka": (None, False, 0o777)}
    assert mod.lab_root_link_problems("/srv/pinka/x", looker(gone)) == [
        "/srv, on the way to /srv/pinka/x, does not exist or cannot be looked at"
    ]
    # Also on the way to a link's target; a gone lab root itself is the identity check's.
    dangling = {"/srv/pinka": ("/data/lab", True, 0o777), "/data": None}
    assert mod.lab_root_link_problems("/srv/pinka", looker(dangling)) == [
        "/data, on the way to /srv/pinka, does not exist or cannot be looked at"
    ]
    assert mod.lab_root_link_problems("/srv/pinka", looker({"/srv/pinka": None})) == []
    lost = {"/srv/pinka": ("/data/lab", True, 0o777), "/data/lab": None}
    assert mod.lab_root_link_problems("/srv/pinka", looker(lost)) == []
    # A lab root still to be created (the module's check mode): a missing directory on the way
    # ends the walk unnamed; what exists before it is judged as always.
    assert mod.lab_root_link_problems("/srv/pinka/x", looker(gone), creating=True) == []
    early = {"/": (None, False, 0o755), "/srv": None}
    assert mod.lab_root_link_problems("/srv/pinka", looker(early), creating=True) == [
        loose("/", "/srv/pinka")
    ]
    assert mod.lab_root_link_problems("/srv/pinka", looker(dangling), creating=True) == []
    # Unless a ".." follows the missing directory: a lookup cannot pass it.
    folded = {"/srv/l": ("missing/../x", True, 0o777), "/srv/missing": None}
    assert mod.lab_root_link_problems("/srv/l/pinka", looker(folded), creating=True) == [
        "/srv/missing, on the way to /srv/l/pinka, does not exist or cannot be looked at"
    ]
    later = {"/srv/missing": None}
    assert mod.lab_root_link_problems("/srv/missing/a/../b", looker(later), creating=True) == [
        "/srv/missing, on the way to /srv/missing/a/../b, does not exist or cannot be looked at"
    ]
    # A directory that cannot be looked at as a holder is not root's alone.
    assert mod.lab_root_link_problems("/srv/pinka", looker({"/": None})) == [
        loose("/", "/srv/pinka")
    ]
    # A loop ends.
    loop = {"/a": ("/b", True, 0o777), "/b": ("/a", True, 0o777)}
    assert mod.lab_root_link_problems("/a", looker(loop)) == [
        "more than 40 symbolic links lead to /a"
    ]


@pytest.mark.parametrize("name", sorted(MODULES))
def test_one_spelling_of_a_path_and_a_marker_size_limit(name: str) -> None:
    mod = MODULES[name]
    for spelled in ("/srv/pinka", "//srv/pinka", "///srv//pinka/", "/srv/x/../pinka"):
        assert mod.lab_root_path(spelled) == "/srv/pinka", spelled
    padding = " " * mod.LAB_ROOT_MARKER_MAX
    assert mod.lab_root_marker_id(f'{{"schema_version": 1, "id": "{ID}"{padding}}}') is None


CASES: list[tuple[str, dict[str, Any], list[str]]] = [
    ("the same lab root", {}, []),
    (
        "unmounted: the empty directory below the mount point",
        {"mounts": "real", "marker": (None, "missing")},
        [
            "/srv/pinka is no mount point now, and was one when pinka recorded it (ext4 "
            "/dev/vdg): is its file system mounted?",
            "its marker .pinka-lab-root is missing",
        ],
    ),
    (
        "another file system mounted there",
        {"marker": ("f" * 32, "")},
        ["its marker .pinka-lab-root is another lab's"],
    ),
    (
        "a link that leads elsewhere now",
        {"real": "/data/other"},
        [
            "its symbolic links lead to /data/other, and to /srv/pinka when pinka recorded it",
            "/data/other is no mount point now, and was one when pinka recorded it (ext4 "
            "/dev/vdg): is its file system mounted?",
        ],
    ),
    (
        "pinka_root changed",
        {"path": "/srv/other", "real": "/srv/other", "mounts": "real", "marker": (None, "missing")},
        [
            "the install record names the lab root /srv/pinka",
            "its symbolic links lead to /srv/other, and to /srv/pinka when pinka recorded it",
            "/srv/other is no mount point now, and was one when pinka recorded it (ext4 "
            "/dev/vdg): is its file system mounted?",
            "its marker .pinka-lab-root is missing",
        ],
    ),
    (
        "a mount point now where there was none",
        {"recorded": {**RECORDED, "mount_point": False}},
        ["/srv/pinka is a mount point now, and was none when pinka recorded it"],
    ),
    (
        "no mount table",
        {"mounts": None},
        ["the mount table (/proc/self/mountinfo) cannot be read"],
    ),
    (
        "a damaged entry",
        {"recorded": {"path": "/srv/pinka"}},
        ["the install record's lab_root entry is damaged"],
    ),
    (
        "an entry of another type",
        {"recorded": "x"},
        ["the install record's lab_root entry is damaged"],
    ),
    (
        "a mount_point that is no boolean",
        {"recorded": {**RECORDED, "mount_point": "false"}},
        ["the install record's lab_root entry is damaged"],
    ),
    ("a guard bind left on the lab root", {"mounts": "guarded"}, []),
]


@pytest.mark.parametrize("name", sorted(MODULES))
@pytest.mark.parametrize(("case", "change", "expected"), CASES, ids=[c[0] for c in CASES])
def test_every_copy_decides_the_same(
    name: str, case: str, change: dict[str, Any], expected: list[str]
) -> None:
    mod = MODULES[name]
    tables: dict[str, Callable[[], Any]] = {
        "real": lambda: mod.lab_root_mounts(REAL),
        "own": lambda: mod.lab_root_mounts(REAL + OWN_DISK),
        "guarded": lambda: mod.lab_root_mounts(REAL + OWN_DISK + GUARD_ON_OWN),
    }
    mounts = change.get("mounts", "own")
    problems = mod.lab_root_problems(
        change.get("recorded", RECORDED),
        change.get("path", "/srv/pinka"),
        change.get("real", "/srv/pinka"),
        tables[mounts]() if isinstance(mounts, str) else mounts,
        change.get("marker", (ID, "")),
    )
    assert problems == expected, case


@pytest.mark.parametrize("name", sorted(MODULES))
@pytest.mark.parametrize(
    ("text", "ident"),
    [
        (f'{{"schema_version": 1, "id": "{ID}"}}', ID),
        (f'{{"schema_version": 2, "id": "{ID}"}}', None),
        (f'{{"schema_version": 1, "id": "{ID.upper()}"}}', None),
        (f'{{"schema_version": 1, "id": "{ID}0"}}', None),
        ('{"schema_version": 1}', None),
        ("[]", None),
        ("not json", None),
        (None, None),
    ],
)
def test_every_copy_reads_the_marker_the_same(
    name: str, text: str | None, ident: str | None
) -> None:
    assert MODULES[name].lab_root_marker_id(text) == ident


def test_the_play_checks_the_lab_root_before_anything_changes() -> None:
    import yaml  # noqa: PLC0415 - only here

    site = (ROOT / "ansible/site.yml").read_text(encoding="utf-8")
    gate, record = site.index("name: preflight_gate"), site.index("name: install_record")
    assert gate < record < site.index("name: users_groups") < site.index("name: layout")
    tasks = yaml.safe_load((ROOT / "ansible/roles/preflight_gate/tasks/main.yml").read_text())
    names = [t["name"] for t in tasks]
    found = names.index("Find the fresh profile's lab root conflicts")
    stop = names.index("Stop when the lab root is refused")
    check = names.index("Check that the lab root is the one pinka recorded")
    module_stop = names.index("Stop when the install record module finds another lab root")
    assert found < stop < check < module_stop < names.index("Stop because the host changed")
    assert tasks[check]["pinka_install_record"] == {
        "path": "{{ install_record_path | default(omit) }}",
        "state": "lab_root",
        "pinka_root": "{{ pinka_root }}",
        "check_only": True,
    }
    # Its refusal is not lost: the next task stops with it, whatever made it fail.
    assert set(tasks[check]) == {"name", "pinka_install_record", "register", "failed_when"}
    assert tasks[check]["failed_when"] is False
    assert tasks[module_stop]["when"] == "preflight_gate_lab_root_check.msg is defined"
    assert tasks[module_stop]["vars"] == {
        "bootstrap_signal_code": 77,
        "bootstrap_signal_message": "{{ preflight_gate_lab_root_check.msg }}",
    }
    # A restore checks the same before it writes into the lab root.
    restore = yaml.safe_load((ROOT / "ansible/restore.yml").read_text())[0]
    steps = [t["name"] for t in restore["tasks"]]
    first = steps.index("Check that the lab root is the one pinka recorded")
    assert first < steps.index("Check that a backup repository is configured")
    assert restore["tasks"][first]["pinka_install_record"] == {
        "path": "{{ install_record_path | default(omit) }}",
        "state": "lab_root",
        "pinka_root": "{{ pinka_root }}",
        "check_only": True,
    }
    assert restore["tasks"][first]["failed_when"] is False
    assert steps[first + 1] == "Stop when the lab root is not the one pinka recorded"
    assert restore["tasks"][first + 1]["when"] == "restore_lab_root_check.msg is defined"
    assert restore["tasks"][first + 1]["vars"] == {
        "bootstrap_signal_code": 77,
        "bootstrap_signal_message": "{{ restore_lab_root_check.msg }}",
    }
    assert "selectattr('id', 'in', ['lab_root', 'kept_lab'])" in str(tasks[found])
    assert tasks[stop]["vars"]["bootstrap_signal_code"] == 77
    layout = yaml.safe_load((ROOT / "ansible/roles/layout/tasks/main.yml").read_text())
    names = [t["name"] for t in layout]
    recorded = names.index("Record or check the lab root's identity")
    assert names.index("Create the research space") == recorded - 1
    assert layout[recorded]["pinka_install_record"]["state"] == "lab_root"
