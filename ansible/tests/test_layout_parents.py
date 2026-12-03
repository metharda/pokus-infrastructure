"""The layout role creates the lab root's missing parents root's alone.

A real ansible-playbook run, against localhost, of the layout role's tasks from
"Find where the lab root's path leads" to "Create the research space", taken
from its task file as they are, on a lab root below a temporary directory. The
test account cannot give a directory to root, so the run gives the new parents
to the test account's user and group instead (the test checks first that the
task names root:root), and the research space is only its root, the first
entry of pinka_layout, with the test account's user and group and its mode.
"""

from __future__ import annotations

import grp
import json
import os
import pwd
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

from ansible_testlib import ANSIBLE, GROUP_VARS, INFRA, ROLES, load_yaml

NAMES = (
    "Find where the lab root's path leads",
    "Find the lab root's parents that do not exist",
    "Create the lab root's missing parents",
    "Create the research space",
)


def layout_tasks() -> list[dict[str, Any]]:
    """The four tasks, as the layout role has them, one after the other."""
    tasks: list[dict[str, Any]] = load_yaml(ROLES / "layout" / "tasks" / "main.yml")
    names = [task["name"] for task in tasks]
    first = names.index(NAMES[0])
    assert tuple(names[first : first + len(NAMES)]) == NAMES
    return tasks[first : first + len(NAMES)]


def run(tmp_path: Path, pinka_root: Path | str, check: bool = False) -> list[str]:
    """Run the four tasks; the parents the create task made (or would make), top down."""
    tasks = layout_tasks()
    create = tasks[2]["ansible.builtin.file"]
    assert (create["owner"], create["group"], create["mode"]) == ("root", "root", "0755")
    user, group = pwd.getpwuid(os.geteuid()).pw_name, grp.getgrgid(os.getegid()).gr_name
    create["owner"], create["group"] = user, group
    space = load_yaml(GROUP_VARS)["pinka_layout"][0]
    assert (space["path"], space["mode"]) == ("", "2775")
    layout = [{**space, "owner": user, "group": group}]
    play = tmp_path / "play.yml"
    play.write_text(
        yaml.safe_dump([{"hosts": "localhost", "gather_facts": False, "tasks": tasks}]),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "ANSIBLE_CONFIG": str(ANSIBLE / "ansible.cfg"),
        "ANSIBLE_HOME": str(tmp_path / "home"),
        "ANSIBLE_COLLECTIONS_PATH": str(INFRA / ".ansible-collections"),
        "ANSIBLE_FILTER_PLUGINS": str(ANSIBLE / "filter_plugins"),
        "ANSIBLE_STDOUT_CALLBACK": "ansible.posix.json",
        "ANSIBLE_LOCALHOST_WARNING": "False",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    done = subprocess.run(
        [
            str(Path(sys.executable).with_name("ansible-playbook")),
            str(play),
            *(["--check"] if check else []),
            "-e",
            json.dumps({"pinka_root": str(pinka_root), "pinka_layout": layout}),
            "-e",
            f"ansible_python_interpreter={sys.executable}",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=ANSIBLE,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-4000:]
    results = json.loads(done.stdout)["plays"][0]["tasks"][2]["hosts"]["localhost"]["results"]
    return [r["path"] for r in results if r.get("changed")]


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def test_only_missing_parents_are_created_from_the_top_with_0755(tmp_path: Path) -> None:
    old = os.umask(0o077)  # the mode is the task's, whatever the umask
    try:
        (tmp_path / "srv").mkdir()
        (tmp_path / "srv").chmod(0o775)  # an existing parent is left as it is
        lab = tmp_path / "srv" / "data" / "deep" / "pinka"
        made = run(tmp_path, lab)
    finally:
        os.umask(old)
    assert made == [str(tmp_path / "srv" / "data"), str(tmp_path / "srv" / "data" / "deep")]
    for path in made:
        assert mode(Path(path)) == 0o755
    assert mode(tmp_path / "srv") == 0o775
    assert mode(lab) == 0o2775  # the research space's own
    assert run(tmp_path, lab) == []  # a second run changes nothing


def test_a_parent_through_a_symbolic_link_is_made_where_the_link_leads(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "data").symlink_to("real")
    assert run(tmp_path, tmp_path / "data" / "lab" / "pinka") == [str(tmp_path / "real" / "lab")]
    assert (tmp_path / "data").is_symlink()
    assert mode(tmp_path / "real" / "lab") == 0o755


def test_a_lab_root_that_is_a_link_gets_its_targets_parents_made(tmp_path: Path) -> None:
    # The research space follows the link and would make the target's parents itself.
    (tmp_path / "srv").mkdir()
    (tmp_path / "srv" / "pinka").symlink_to(tmp_path / "data" / "deep" / "pinka")
    made = run(tmp_path, tmp_path / "srv" / "pinka")
    assert made == [str(tmp_path / "data"), str(tmp_path / "data" / "deep")]
    for path in made:
        assert mode(Path(path)) == 0o755
    assert mode(tmp_path / "data" / "deep" / "pinka") == 0o2775
    assert (tmp_path / "srv" / "pinka").is_symlink()


def test_a_dangling_link_among_the_parents_gets_its_target_made(tmp_path: Path) -> None:
    (tmp_path / "data").symlink_to(tmp_path / "missing")
    made = run(tmp_path, tmp_path / "data" / "lab" / "pinka")
    assert made == [str(tmp_path / "missing"), str(tmp_path / "missing" / "lab")]
    assert (tmp_path / "data").is_symlink()
    assert mode(tmp_path / "missing") == 0o755
    assert mode(tmp_path / "missing" / "lab" / "pinka") == 0o2775


def test_a_chain_of_links_with_a_relative_target_is_followed_to_its_end(tmp_path: Path) -> None:
    (tmp_path / "srv").mkdir()
    (tmp_path / "srv" / "pinka").symlink_to("../data/pinka")  # relative, to a link
    (tmp_path / "data").symlink_to("store")  # a relative link to a missing directory
    made = run(tmp_path, tmp_path / "srv" / "pinka")
    assert made == [str(tmp_path / "store")]
    assert mode(tmp_path / "store") == 0o755
    assert mode(tmp_path / "store" / "pinka") == 0o2775
    assert (tmp_path / "srv" / "pinka").is_symlink() and (tmp_path / "data").is_symlink()


def test_unnormalized_paths_name_the_same_parents(tmp_path: Path) -> None:
    lab = f"{tmp_path}//srv/./data/pinka/"
    assert run(tmp_path, lab) == [str(tmp_path / "srv"), str(tmp_path / "srv" / "data")]


def test_check_mode_creates_nothing(tmp_path: Path) -> None:
    assert run(tmp_path, tmp_path / "srv" / "pinka", check=True) == [str(tmp_path / "srv")]
    assert not (tmp_path / "srv").exists()
