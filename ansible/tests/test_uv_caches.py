"""No other account can write where root's uv takes packages from.

uv installs what it finds unpacked in its cache without checking it against the
lock's hashes again, so whoever can write there chooses what root installs. Root
(bootstrap, the models role) and the platform builds, which run a release's code
as pinka-build, each have a cache of their own. They once shared one: the layout
role removes it, as root, from a directory that belonged to pinka-build.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml

from ansible_testlib import ANSIBLE, GROUP_VARS, INFRA, ROLES, load_yaml
from pinka_platform import deploy

SHARED = "/var/cache/pinka/uv"
REMOVE = "Remove the uv cache that root and the platform builds shared"


def root_caches() -> set[str]:
    """Every cache a uv that runs as root is given."""
    tooling = (INFRA / "bootstrap" / "lib" / "tooling.sh").read_text(encoding="utf-8")
    found = set(re.findall(r"^readonly UV_CACHE=(\S+)$", tooling, re.MULTILINE))
    assert 'UV_CACHE_DIR="$UV_CACHE"' in tooling
    for path in sorted(ROLES.rglob("*.yml")):
        found |= set(re.findall(r"UV_CACHE_DIR: (\S+)", path.read_text(encoding="utf-8")))
    return found


def test_root_and_the_builds_share_no_cache() -> None:
    owners = {
        e["path"]: (e["owner"], e["group"], e["mode"])
        for e in load_yaml(GROUP_VARS)["pinka_system_layout"]
    }
    (mine,) = root_caches()
    builds = str(deploy.Paths().uv_cache)
    assert owners[mine] == ("root", "root", "0700")
    assert owners[builds] == ("pinka-build", "pinka-build", "0700")
    assert len({mine, builds, SHARED}) == 3
    for one, other in ((mine, builds), (builds, mine)):
        assert PurePosixPath(other) not in PurePosixPath(one).parents
    # Nobody but root writes on the way to root's cache.
    for parent in PurePosixPath(mine).parents:
        owner, _, mode = owners.get(str(parent), ("root", "root", "0755"))
        assert owner == "root", parent
        assert int(mode, 8) & 0o022 == 0, parent


def test_bootstrap_makes_roots_cache_for_root_alone() -> None:
    # The mode of the layout, or every run would change it back and forth.
    tooling = (INFRA / "bootstrap" / "lib" / "tooling.sh").read_text(encoding="utf-8")
    assert re.findall(r"install -d .*\$UV_CACHE.*", tooling) == ['install -d -m 0700 "$UV_CACHE"']


def test_nothing_uses_the_shared_cache_any_more() -> None:
    users = []
    for top in ("ansible", "bootstrap", "tools", "installer", "preflight", "compose"):
        for path in sorted((INFRA / top).rglob("*")):
            if path.suffix in (".py", ".sh", ".yml", ".j2", ".json") and "tests" not in path.parts:
                text = path.read_text(encoding="utf-8")
                if re.search(rf"{SHARED}(?![\w-])", text):
                    users.append(path.relative_to(INFRA).as_posix())
    assert users == ["ansible/roles/layout/tasks/main.yml"]


def remove(tmp_path: Path, cache: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
    """Run the layout role's task, as it is, on another path."""
    tasks: list[dict[str, Any]] = load_yaml(ROLES / "layout" / "tasks" / "main.yml")
    (task,) = [t for t in tasks if t["name"] == REMOVE]
    assert task == {"name": REMOVE, "ansible.builtin.file": {"path": SHARED, "state": "absent"}}
    task["ansible.builtin.file"]["path"] = str(cache)
    play = tmp_path / "play.yml"
    play.write_text(
        yaml.safe_dump([{"hosts": "localhost", "gather_facts": False, "tasks": [task]}]),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "ANSIBLE_CONFIG": str(ANSIBLE / "ansible.cfg"),
        "ANSIBLE_HOME": str(tmp_path / "home"),
        "ANSIBLE_COLLECTIONS_PATH": str(INFRA / ".ansible-collections"),
        "ANSIBLE_STDOUT_CALLBACK": "ansible.posix.json",
        "ANSIBLE_LOCALHOST_WARNING": "False",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    playbook = str(Path(sys.executable).with_name("ansible-playbook"))
    return subprocess.run(
        [
            playbook,
            str(play),
            *(["--check"] if check else []),
            "-e",
            f"ansible_python_interpreter={sys.executable}",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=ANSIBLE,
        check=False,
    )


def changed(done: subprocess.CompletedProcess[str]) -> bool:
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-4000:]
    result = json.loads(done.stdout)["plays"][0]["tasks"][0]["hosts"]["localhost"]
    return bool(result["changed"])


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """What the links below lead to: it must survive."""
    directory = tmp_path / "outside"
    (directory / "deep").mkdir(parents=True)
    (directory / "deep" / "kept").write_text("kept\n")
    return directory


def untouched(outside: Path) -> bool:
    return (outside / "deep" / "kept").read_text() == "kept\n"


def test_the_shared_cache_goes_with_its_links_not_followed(tmp_path: Path, outside: Path) -> None:
    cache = tmp_path / "cache"
    (cache / "archive-v0" / "package").mkdir(parents=True)
    (cache / "archive-v0" / "package" / "module.py").write_text("")
    (cache / "to-directory").symlink_to(outside)
    (cache / "archive-v0" / "to-file").symlink_to(outside / "deep" / "kept")
    (cache / "dangling").symlink_to(tmp_path / "missing")
    assert changed(remove(tmp_path, cache, check=True))
    assert cache.is_dir()  # check mode removes nothing
    assert changed(remove(tmp_path, cache))
    assert not cache.exists()
    assert untouched(outside)
    assert not changed(remove(tmp_path, cache))


def test_a_shared_cache_that_is_a_link_goes_alone(tmp_path: Path, outside: Path) -> None:
    (tmp_path / "cache").symlink_to(outside)
    assert changed(remove(tmp_path, tmp_path / "cache"))
    assert not (tmp_path / "cache").is_symlink()
    assert untouched(outside)


def test_a_directory_swapped_for_a_link_while_it_goes_is_not_followed(
    tmp_path: Path, outside: Path
) -> None:
    """The account that owned the cache may still run and swap what root removes."""
    cache = tmp_path / "cache"
    for n in range(40):
        for m in range(40):
            (cache / f"{n:02}" / f"{m:02}").mkdir(parents=True)
            (cache / f"{n:02}" / f"{m:02}" / "file").write_text("")
    stop = threading.Event()
    swaps = 0

    def swap() -> None:
        nonlocal swaps
        while not stop.is_set():
            for n in range(40):
                victim, aside = cache / f"{n:02}", tmp_path / f"aside-{n:02}"
                try:
                    victim.rename(aside)
                    victim.symlink_to(outside)
                    swaps += 1
                    victim.unlink()
                    aside.rename(victim)
                except OSError:
                    continue

    thread = threading.Thread(target=swap)
    thread.start()
    try:
        for _ in range(3):
            # It may fail while the tree changes under it, but only in the module.
            done = remove(tmp_path, cache)
            assert done.returncode in (0, 2), done.stderr
            assert REMOVE in done.stdout
            assert untouched(outside)
    finally:
        stop.set()
        thread.join()
    assert swaps > 0
    assert remove(tmp_path, cache).returncode == 0
    assert not cache.exists()
    assert untouched(outside)
