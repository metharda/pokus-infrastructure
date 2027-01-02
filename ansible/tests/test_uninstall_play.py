"""The uninstall role's report, run by Ansible itself."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

INFRA = Path(__file__).resolve().parents[2]


def test_a_failed_item_is_no_failed_task(tmp_path: Path) -> None:
    """Ansible fails a task whose result has a key ``failed``, be it a count.

    Then the play would end before bootstrap reads the report, and uninstall
    would end with exit code 60 instead of 81, with /opt/pinka still there.
    """
    plan = {
        "schema_version": 1,
        "machine": "lab1",
        "purge_data": False,
        "items": [
            {"phase": "units", "kind": "unit", "name": n, "action": "remove", "reason": "pinka's"}
            for n in ("pinka-a.service", "pinka-b.service")
        ],
    }
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    done = {**plan["items"][0], "result": "removed"}  # type: ignore[index]
    play = [
        {
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "tasks": [
                {
                    "name": "Write the report",
                    "pinka_uninstall": {
                        "state": "report",
                        "root": str(tmp_path),
                        "plan_file": "/plan.json",
                        "report_file": "/report.json",
                        "results": [done],
                    },
                    "register": "report",
                },
                {
                    "name": "Show what uninstall did",
                    "ansible.builtin.assert": {
                        "that": ["report.counts.failed == 1", "report.counts.removed == 1"]
                    },
                },
            ],
        }
    ]
    (tmp_path / "play.yml").write_text(json.dumps(play))
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    env = {
        **os.environ,
        "ANSIBLE_LIBRARY": str(INFRA / "ansible/roles/uninstall/library"),
        "ANSIBLE_LOCAL_TEMP": str(tmp_path / "tmp"),
        "ANSIBLE_REMOTE_TEMP": str(tmp_path / "remote"),
        "ANSIBLE_PYTHON_INTERPRETER": sys.executable,
        "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    playbook = Path(sys.executable).with_name("ansible-playbook")
    ran = subprocess.run(
        [str(playbook), "-i", "localhost,", str(tmp_path / "play.yml")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    results = [i["result"] for i in json.loads((tmp_path / "report.json").read_text())["items"]]
    assert sorted(results) == ["failed", "removed"]
