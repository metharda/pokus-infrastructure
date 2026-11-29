"""One check for control characters in every value that reaches a rendered file."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

INFRA = Path(__file__).resolve().parents[2]
COPIES = {
    "preflight": INFRA / "preflight/pinka_preflight/controlchars.py",
    "platform": INFRA / "tools/platform/pinka_platform/controlchars.py",
    "play": INFRA / "ansible/action_plugins/pinka_input_check.py",
    "arbiter": INFRA / "ansible/roles/gpu_arbiter/files/pinka_gpu_arbiter.py",
}
PLAYS = ("site", "rotate", "restore", "check-mode", "uninstall")


def load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"controlchars_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


MODULES = {name: load(name, path) for name, path in COPIES.items()}

CASES: list[tuple[Any, list[str]]] = [
    ({"a": "plain", "b": 1, "c": None, "d": True, "e": ["x", {"f": "y"}]}, []),
    ({"name": "ab\ncd"}, ["name: holds a control character (U+000A at 2)"]),
    ({"name": "abc\n"}, ["name: holds a control character (U+000A at 3)"]),
    ({"name": "\tx"}, ["name: holds a control character (U+0009 at 0)"]),
    ({"name": "a\rb"}, ["name: holds a control character (U+000D at 1)"]),
    ({"name": "a\x00"}, ["name: holds a control character (U+0000 at 1)"]),
    ({"name": "a\x1b[31m"}, ["name: holds a control character (U+001B at 1)"]),
    ({"name": "a\x7f"}, ["name: holds a control character (U+007F at 1)"]),
    ({"name": "a\x85"}, ["name: holds a control character (U+0085 at 1)"]),
    ({"name": "a\x9f"}, ["name: holds a control character (U+009F at 1)"]),
    # Not control characters: a no-break space, a letter, a line separator
    # (outside C0, C1 and DEL).
    ({"name": "a\xa0b\xe9\u2028"}, []),
    ({"bad\nkey": "x"}, ["(a key): holds a control character (U+000A at 3)"]),
    (
        {"outer": {"bad\x01key": {"deep": "a\nb"}}},
        ["outer/(a key): holds a control character (U+0001 at 3)"],
    ),
    ({"list": ["ok", {"k": "v\x0b"}]}, ["list/1/k: holds a control character (U+000B at 1)"]),
    ("top\n", ["(top): holds a control character (U+000A at 3)"]),
    ({"secret": "s3cr3t\x07"}, ["secret: holds a control character (U+0007 at 6)"]),
]


@pytest.mark.parametrize("name", sorted(COPIES))
@pytest.mark.parametrize(("value", "expected"), CASES)
def test_every_copy_refuses_the_same_strings(name: str, value: Any, expected: list[str]) -> None:
    assert MODULES[name].problems(value) == expected


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_problem_never_shows_the_value(name: str) -> None:
    found = MODULES[name].problems({"vault_x": "hunter2\n", "k": ["topsecret\x00"]})
    assert found and not any("hunter2" in f or "topsecret" in f for f in found)


@pytest.mark.parametrize("name", sorted(COPIES))
def test_an_exempt_path_is_left_to_its_own_check(name: str) -> None:
    value = {"pem": "-----BEGIN-----\nx\n-----END-----\n", "other": "a\nb"}
    assert MODULES[name].problems(value, exempt=["pem"]) == [
        "other: holds a control character (U+000A at 1)"
    ]


def _definitions(path: Path) -> dict[str, str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in ("problems", "_walk"):
            found[node.name] = ast.dump(node)
        elif isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "CONTROL" for t in node.targets
        ):
            found["CONTROL"] = ast.dump(node)
    return found


def test_the_three_copies_are_one_definition() -> None:
    definitions = {name: _definitions(path) for name, path in COPIES.items()}
    assert set(definitions["preflight"]) == {"problems", "_walk", "CONTROL"}
    assert definitions["platform"] == definitions["preflight"]
    assert definitions["play"] == definitions["preflight"]
    assert definitions["arbiter"] == definitions["preflight"]
    # pinka's key file check uses the same class of characters.
    lab = _definitions(INFRA / "tools/pinka-lab/pinka_lab/commands.py")
    assert lab["CONTROL"] == definitions["preflight"]["CONTROL"]


def test_the_play_check_leaves_out_only_ansibles_own_variables() -> None:
    play = MODULES["play"]
    task_vars = {
        "ansible_facts": {"cmdline": "a\nb"},
        "ansible_python_interpreter": "/usr/bin/python3",
        "hostvars": {"localhost": {"x": "\n"}},
        "groups": {"all": ["localhost"]},
        "omit": "__omit_place_holder__\n",
        "machine": "lab1",
        "researchers": [{"name": "r1\n"}],
        "host_profile": {"gpu": "x"},
    }
    assert sorted(play.given(task_vars)) == ["host_profile", "machine", "researchers"]
    assert play.problems(play.given(task_vars), exempt=play.EXEMPT) == [
        "researchers/0/name: holds a control character (U+000A at 2)"
    ]
    assert play.EXEMPT == ()


def test_ansibles_own_names_are_the_ones_ansible_core_sets() -> None:
    from ansible.inventory.manager import InventoryManager  # noqa: PLC0415 - heavy import
    from ansible.parsing.dataloader import DataLoader  # noqa: PLC0415
    from ansible.playbook.play import Play  # noqa: PLC0415
    from ansible.vars.manager import VariableManager  # noqa: PLC0415

    loader = DataLoader()
    inventory = InventoryManager(loader=loader, sources="localhost,")
    manager = VariableManager(loader=loader, inventory=inventory)
    data = {"hosts": "localhost", "gather_facts": False, "tasks": [{"debug": {"msg": "x"}}]}
    play = Play.load(data, variable_manager=manager, loader=loader)
    task = play.compile()[-1].block[0]
    names = {
        k
        for k in manager.get_vars(play=play, host=inventory.get_host("localhost"), task=task)
        if not k.startswith("ansible_")
    }
    own = MODULES["play"].ANSIBLE_OWN
    assert names <= own
    # The rest are set inside roles, by templating or with hostvars, and the
    # running task by the executor.
    assert own - names == {"_task", "hostvars", "omit", "role_name", "role_path", "role_uuid"}


def run_play(
    tmp_path: Path,
    extra: dict[str, Any],
    files: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    extra_files: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    play = tmp_path / "play.yml"
    vars_files = [*(files or {}), *(extra_files or [])]
    for name, text in (files or {}).items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    play.write_text(
        textwrap.dedent(
            f"""\
            - hosts: localhost
              gather_facts: false
              vars_files: {json.dumps(vars_files)}
              tasks:
                - pinka_input_check: {{}}
                - ansible.builtin.debug:
                    msg: after the check
            """
        ),
        encoding="utf-8",
    )
    (tmp_path / "ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    env = {
        **os.environ,
        "ANSIBLE_ACTION_PLUGINS": str(INFRA / "ansible/action_plugins"),
        "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg"),
        "ANSIBLE_LOCALHOST_WARNING": "false",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "false",
        **(env or {}),
    }
    return subprocess.run(
        [
            str(Path(sys.executable).with_name("ansible-playbook")),
            "-i",
            "localhost,",
            "-c",
            "local",
            str(play),
            "-e",
            json.dumps(extra),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        cwd=tmp_path,
    )


def test_a_play_with_a_control_character_stops_before_its_next_task(tmp_path: Path) -> None:
    files = {"host.yml": 'researchers:\n  - name: "r1\\u0085"\nok: plain\n'}
    res = run_play(tmp_path, {"machine": "lab1", "host_profile": {"note": "a\tb"}}, files)
    assert res.returncode != 0, res.stdout
    assert "researchers/0/name: holds a control character (U+0085 at 2)" in res.stdout
    assert "host_profile/note: holds a control character (U+0009 at 1)" in res.stdout
    assert "after the check" not in res.stdout
    res = run_play(tmp_path, {"machine": "lab1"}, {"host.yml": "ok: plain\n"})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "after the check" in res.stdout


@pytest.mark.parametrize("name", PLAYS)
def test_every_play_that_renders_checks_its_values_first(name: str) -> None:
    import yaml  # noqa: PLC0415

    play = yaml.safe_load((INFRA / "ansible" / f"{name}.yml").read_text(encoding="utf-8"))[0]
    first = play["pre_tasks"][0]
    assert first["pinka_input_check"] == {}
    assert first["tags"] == ["always"]


def _site_file_checks() -> list[dict[str, Any]]:
    import yaml  # noqa: PLC0415

    play = yaml.safe_load((INFRA / "ansible/site.yml").read_text(encoding="utf-8"))[0]
    tasks = [t for t in play["pre_tasks"] if "value" in (t.get("pinka_input_check") or {})]
    assert [t["pinka_input_check"]["name"] for t in tasks] == [
        "{{ item.keys_file }}",
        "models.lock.yml",
    ]
    return list(tasks)


def run_site_file_checks(tmp_path: Path, keys: str, lock: str) -> subprocess.CompletedProcess[str]:
    """Run site.yml's own file checks, as they are, on files in tmp_path."""
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys/r1.pub").write_text(keys, encoding="utf-8")
    (tmp_path / "models.lock.yml").write_text(lock, encoding="utf-8")
    tasks = [*_site_file_checks(), {"ansible.builtin.debug": {"msg": "after the check"}}]
    play = [
        {
            "hosts": "localhost",
            "gather_facts": False,
            "vars": {
                "pinka_dir": str(tmp_path),
                "researchers": [
                    {"name": "r1", "keys_file": "keys/r1.pub"},
                    {"name": "r2", "keys_file": "keys/missing.pub"},
                ],
            },
            "tasks": tasks,
        }
    ]
    (tmp_path / "play.yml").write_text(json.dumps(play), encoding="utf-8")
    (tmp_path / "ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    env = {
        **os.environ,
        "ANSIBLE_ACTION_PLUGINS": str(INFRA / "ansible/action_plugins"),
        "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg"),
        "ANSIBLE_LOCALHOST_WARNING": "false",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "false",
    }
    return subprocess.run(
        [
            str(Path(sys.executable).with_name("ansible-playbook")),
            "-i",
            "localhost,",
            "-c",
            "local",
            str(tmp_path / "play.yml"),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        cwd=tmp_path,
    )


# A key file's lines (the check reads characters only; not a real key).
KEY = "ssh-ed25519 not-a-real-key-only-its-characters-matter research"


def test_the_key_files_and_the_model_lock_are_checked_before_anything_renders(
    tmp_path: Path,
) -> None:
    res = run_site_file_checks(tmp_path, f"{KEY}\n{KEY}\n", "models: []\n")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "after the check" in res.stdout


def test_trailing_whitespace_controls_never_reach_the_role(tmp_path: Path) -> None:
    # The file lookup strips trailing whitespace (U+000D and U+0085 among it)
    # for the check and for the role's own lookups alike (users_groups
    # keys.yml), so a key file ending in one installs no such character.
    res = run_site_file_checks(tmp_path, f"{KEY}\r\n\x85", "models: []\n")
    assert res.returncode == 0, res.stdout + res.stderr


@pytest.mark.parametrize(
    ("keys", "lock", "expected"),
    [
        (
            f"{KEY}\n{KEY} a\x1bb\n",
            "models: []\n",
            "keys/r1.pub/1: holds a control character (U+001B at 64)",
        ),
        (
            f"{KEY}\r\n{KEY}\n",
            "models: []\n",
            "keys/r1.pub/0: holds a control character (U+000D at 62)",
        ),
        (
            f"{KEY}\x85{KEY}\n",
            "models: []\n",
            "keys/r1.pub/0: holds a control character (U+0085 at 62)",
        ),
        (
            f"{KEY}\n",
            'models:\n  - id: "m\\x01"\n',
            "models.lock.yml/models/0/id: holds a control character (U+0001 at 1)",
        ),
        (
            f"{KEY}\n",
            'models:\n  - "k\\t": x\n',
            "models.lock.yml/models/0/(a key): holds a control character (U+0009 at 1)",
        ),
    ],
)
def test_a_control_character_in_a_key_file_or_the_model_lock_stops_the_play(
    tmp_path: Path, keys: str, lock: str, expected: str
) -> None:
    res = run_site_file_checks(tmp_path, keys, lock)
    assert res.returncode != 0, res.stdout
    assert expected in res.stdout, res.stdout
    assert "after the check" not in res.stdout
    assert "not-a-real-key" not in res.stdout


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # Whitespace between the delimiters is syntax: nothing is written.
        ("{{ a\n   | default('x') }}", []),
        ("{%\tif a %}x{% endif %}", []),
        ("{# a\ncomment #}x", []),
        # Literal text and string literals are written.
        (
            "{{ a }}\n",
            ["v: holds a control character (U+000A in its template's text or string literals)"],
        ),
        (
            "x\x1b{{ a }}",
            ["v: holds a control character (U+001B in its template's text or string literals)"],
        ),
        # Inside {{ }} Ansible keeps a backslash as written (a regex
        # backreference stays one); inside {% %} it decodes escapes.
        ("{{ 'a\\nb' }}", []),
        ('{{ x | regex_replace("^(a)$", "[\\2]:\\1") }}', []),
        (
            "{% set x = 'a\\nb' %}{{ x }}",
            ["v: holds a control character (U+000A in its template's text or string literals)"],
        ),
        (
            '{% if "\\x85" %}{% endif %}',
            ["v: holds a control character (U+0085 in its template's text or string literals)"],
        ),
        (
            "{{ 'a\x07' }}",
            ["v: holds a control character (U+0007 in its template's text or string literals)"],
        ),
        # A template that does not parse is checked as it stands.
        ("{{ a\n", ["v: holds a control character (U+000A at 4)"]),
        # No template: as it stands.
        ("a\nb", ["v: holds a control character (U+000A at 1)"]),
    ],
)
def test_a_template_is_checked_by_what_it_writes(value: str, expected: list[str]) -> None:
    play = MODULES["play"]
    assert play.template_problems(play.given({"v": value})) == expected
    assert play.template_problems({"outer": [{"v": value}]}) == [
        f"outer/0/{line}" for line in expected
    ]


def test_the_repositorys_own_variables_pass_the_play_check() -> None:
    import yaml  # noqa: PLC0415

    play = MODULES["play"]
    variables: dict[str, Any] = {}
    for name in (
        "ansible/group_vars/all/main.yml",
        "ansible/group_vars/all/versions.yml",
        "ansible/inventory/host_vars/example-machine.yml",
    ):
        variables.update(yaml.safe_load((INFRA / name).read_text(encoding="utf-8")) or {})
    assert len(variables) > 50
    assert play.template_problems(play.given(variables), exempt=play.EXEMPT) == []


@pytest.mark.parametrize(
    "template",
    [
        "{{ 'a\\nb' }}",
        '{{ "a\\x85b" }}',
        "{% set y = 'a\\nb' %}{{ y }}",
        "{% set y = 'a\\x1bb' %}{{ y }}",
        "{{ a\n   | default('x') }}",
        "{{ a }}\n",
        "x\x07{{ a }}",
        "{%- if a %}\n{{ a }}{% endif %}",
        "{% raw %}a\tb{% endraw %}",
    ],
)
def test_what_a_template_writes_is_read_as_ansible_renders_it(template: str) -> None:
    from ansible.parsing.dataloader import DataLoader  # noqa: PLC0415 - heavy import
    from ansible.template import Templar, trust_as_template  # noqa: PLC0415

    play = MODULES["play"]
    rendered = Templar(loader=DataLoader(), variables={"a": "v"}).template(
        trust_as_template(template)
    )
    # The variable's own value ("v") holds none, so whatever control
    # character the rendering holds comes from the template's own text.
    assert bool(play.CONTROL.search(str(rendered))) == bool(
        play.template_problems({"t": template})
    ), repr(rendered)


# The repository's own data that roles read and render (the values the play
# is given are checked at run time; these are the defaults and data files
# that come with the checkout, whose changes the dirty-tree check covers).
DATA_FILES = (
    "ansible/group_vars/all/*.yml",
    "ansible/roles/*/defaults/*.yml",
    "ansible/roles/*/vars/*.yml",
    "ansible/component-sources.yml",
    "models.*.yml",
    "images/*/image.yaml",
    "images/*/cloud-init.yaml",
    "vllm/**/*.yml",
    "contract/*.yml",
    "preflight/*.yml",
)
# Strings that carry control characters on purpose, each with its reason;
# none reaches a rendered file. The package query formats of uninstall (a tab
# and a newline separate the fields and the packages) are arguments of the
# query commands, whose output the module reads back; nothing renders them.
_UNINSTALL = "ansible/roles/uninstall/vars"
DATA_EXEMPT = {
    f"{_UNINSTALL}/debian.yml": ("uninstall_family/list/3", "uninstall_family/conffiles/3"),
    f"{_UNINSTALL}/redhat.yml": (
        "uninstall_family/list/3",
        "uninstall_family/provides/3",
        "uninstall_family/unneeded/4",
    ),
    f"{_UNINSTALL}/suse.yml": ("uninstall_family/list/3", "uninstall_family/provides/3"),
}


def test_the_repositorys_own_data_holds_no_control_character() -> None:
    import yaml  # noqa: PLC0415

    play = MODULES["play"]
    files = sorted({p for pattern in DATA_FILES for p in INFRA.glob(pattern)})
    assert len(files) > 80
    found = []
    for path in files:
        name = str(path.relative_to(INFRA))
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            exempt = DATA_EXEMPT.get(name, ())
            value = document if isinstance(document, dict) else {"(document)": document}
            found += [f"{name}: {p}" for p in play.template_problems(value, exempt=exempt)]
    assert found == []
    # Every exempt path is still there and needs its exemption.
    for name, paths in DATA_EXEMPT.items():
        data = yaml.safe_load((INFRA / name).read_text(encoding="utf-8"))
        for kept in paths:
            node: Any = data
            for part in kept.split("/"):
                node = node[int(part)] if isinstance(node, list) else node[part]
            assert play.CONTROL.search(node), f"{name}: {kept} needs no exemption"


def test_a_variable_is_checked_as_ansible_renders_it(tmp_path: Path) -> None:
    # Lookups, filters, facts and other variables: what the template renders
    # to is checked, nested values too.
    (tmp_path / "cert.pem").write_text("-----BEGIN-----\nAAAA\n-----END-----\n")
    files = {
        "host.yml": textwrap.dedent(
            """\
            from_file: "{{ lookup('ansible.builtin.file', playbook_dir ~ '/cert.pem') }}"
            from_b64: "{{ 'aGkKdGhlcmU=' | b64decode }}"
            from_json: {"deep": ["{{ '\\"a\\\\u0007\\"' | from_json }}"]}
            from_env: "{{ lookup('ansible.builtin.env', 'PINKA_TEST_CONTROL') }}"
            from_regex: "{{ 'ab' | regex_replace('a', '\\\\n') }}"
            from_other: "{{ plain_ok }}{{ from_b64 }}"
            plain_ok: fine
            later: "{{ set_by_a_later_task }}\\n"
            """
        )
    }
    res = run_play(tmp_path, {"machine": "lab1"}, files, env={"PINKA_TEST_CONTROL": "x\x1by"})
    assert res.returncode != 0, res.stdout
    for expected in (
        "from_file: holds a control character (U+000A at 15)",
        "from_b64: holds a control character (U+000A at 2)",
        "from_json/deep/0: holds a control character (U+0007 at 1)",
        "from_env: holds a control character (U+001B at 1)",
        "from_regex: holds a control character (U+000A at 0)",
        "from_other: holds a control character (U+000A at 6)",
        # Not renderable when the play starts: it cannot be checked, refused.
        "later: holds a control character (U+000A in its template's text or string literals)",
        "later: cannot be rendered when the play starts",
    ):
        assert expected in res.stdout, (expected, res.stdout)
    assert "plain_ok" not in res.stdout.split("refused before anything changes")[-1]
    assert "AAAA" not in res.stdout and "there" not in res.stdout


def test_raw_c1_bytes_of_a_file_that_is_not_utf8_count_as_c1(tmp_path: Path) -> None:
    # Ansible reads such a file with surrogateescape and writes the raw byte
    # back: a Windows-1252 quote (0x93) is a C1 control character there.
    (tmp_path / "cp1252.txt").write_bytes(b"say \x93hi\x94\n")
    files = {
        "host.yml": textwrap.dedent(
            """\
            from_file: "{{ lookup('ansible.builtin.file', playbook_dir ~ '/cp1252.txt') }}"
            from_b64: "{{ 'kw==' | b64decode }}"
            """
        )
    }
    res = run_play(tmp_path, {"machine": "lab1"}, files)
    assert res.returncode != 0, res.stdout
    assert "from_file: holds a control character (U+0093 at 4)" in res.stdout
    assert "from_b64: holds a control character (U+0093 at 0)" in res.stdout
    play = MODULES["play"]
    assert play.as_written("a\udc9b\udca0b") == "a\x9b\udca0b"  # 0xA0 and up: no C1
    # A variables file that is not UTF-8: Ansible's YAML loader refuses it
    # before the play (names are read as written all the same).
    (tmp_path / "names.yml").write_bytes(b"name\x9b: x\n")
    res = run_play(
        tmp_path, {"machine": "lab1"}, {"host.yml": "ok: 1\n"}, extra_files=["names.yml"]
    )
    assert res.returncode != 0 and "surrogates not allowed" in res.stdout + res.stderr
    assert "after the check" not in res.stdout


def test_only_the_repositorys_own_code_counts_as_code() -> None:
    from ansible._internal._datatag._tags import Origin  # noqa: PLC0415 - ansible-core's tag

    play = MODULES["play"]
    ansible = INFRA / "ansible"
    for path, code in (
        (ansible / "roles/base/defaults/main.yml", True),
        (ansible / "roles/base/vars/main.yml", True),
        (ansible / "check-mode.yml", True),
        (ansible / "roles/base/tasks/main.yml", False),
        (ansible / "group_vars/all/main.yml", False),
        (ansible / "inventory/host_vars/example-machine.yml", False),
        (ansible / "group_vars/all/vault.yml", False),
        (INFRA / "elsewhere.yml", False),
    ):
        assert play.from_code(Origin(path=str(path)).tag("{{ x }}")) is code, path
    assert play.from_code("{{ x }}") is False  # extra variables carry no origin


def test_the_check_mode_play_passes_its_first_task(tmp_path: Path) -> None:
    # Its roles' defaults read facts platform_facts sets later: code, so
    # checked by what their templates write, not refused. Run in check mode,
    # only the tasks tagged always (an unknown tag), nothing changes.
    profile = json.loads(
        (INFRA / "preflight/tests/fixtures/ubuntu2404-wsl2-gpu-nokvm/expected.json").read_text()
    )
    extra = tmp_path / "vars.json"
    extra.write_text(
        json.dumps({"machine": "example-machine", "host_profile": profile, "pinka_bootstrap": {}})
    )
    res = subprocess.run(
        [
            str(Path(sys.executable).with_name("ansible-playbook")),
            "-i",
            "localhost,",
            "-c",
            "local",
            "--check",
            "--tags",
            "no_such_tag",
            "check-mode.yml",
            "-e",
            f"ansible_python_interpreter={sys.executable}",
            "-e",
            f"@{extra}",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=INFRA / "ansible",
        env={
            **os.environ,
            "ANSIBLE_COLLECTIONS_PATH": str(INFRA / ".ansible-collections"),
            "ANSIBLE_LOCALHOST_WARNING": "false",
        },
    )
    check = res.stdout.split("TASK [Refuse control characters in the values the play is given]")
    assert len(check) == 2, res.stdout + res.stderr
    assert check[1].lstrip("* \n").startswith("ok: [localhost]"), res.stdout
    assert "cannot be rendered" not in res.stdout


class _Unrenderable:
    """A templar whose every template fails (a fact a later task sets)."""

    def template(self, value: Any) -> Any:
        raise ValueError("undefined until a later task")


def test_without_the_origin_api_or_tag_every_unrenderable_variable_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fail closed: the origin rule exempts nothing it cannot prove.
    from ansible._internal._datatag._tags import Origin  # noqa: PLC0415 - ansible-core's tag

    play = MODULES["play"]
    action = object.__new__(play.ActionModule)
    action._templar = _Unrenderable()
    default = Origin(path=str(INFRA / "ansible/roles/base/defaults/main.yml")).tag("{{ later }}")
    task_vars = {"base_x": default, "untagged": "{{ later }}"}
    _, pending, code = action._rendered(task_vars)
    assert sorted(pending) == ["base_x", "untagged"] and code == {"base_x"}
    assert [p.split(":")[0] for p in play.unchecked(pending, code)] == ["untagged"]
    monkeypatch.setattr(play, "Origin", None)  # the internal API is not there
    _, pending, code = action._rendered(task_vars)
    assert code == set()
    assert [p.split(":")[0] for p in play.unchecked(pending, code)] == ["base_x", "untagged"]


# The repository's own role defaults and vars whose templates produce text
# their own words do not hold (a lookup, a decoding filter, a regex
# replacement). When one cannot be rendered at the play's start it is
# checked by its template text only, so each is named here with why what it
# produces holds no control character; a new one fails until it is decided on.
PRODUCERS = {
    ("backup/vars/main.yml", "backup_paths"): "prefixes the lab's own paths (regex_replace '^')",
    ("images/vars/main.yml", "images_selected"): "an environment variable, rendered at the start",
    (
        "images/vars/main.yml",
        "images_rebuild_selected",
    ): "an environment variable, rendered at the start",
    (
        "platform/vars/main.yml",
        "platform_ssh_hosts",
    ): (
        "host names from the source URLs, which the platform tool's settings check "
        "refuses with a control character"
    ),
    ("platform/vars/main.yml", "platform_github_keys"): "the lock's verified GitHub host keys",
    (
        "users_groups/vars/main.yml",
        "users_groups_removed_entries",
    ): "uninstall's record of removed accounts, root's own file whose shape users_groups checks",
}
PRODUCING = re.compile(
    r"lookup\(|query\(|b64decode|from_json|from_yaml|urldecode|format\(|regex_replace"
)


def test_every_role_value_that_produces_text_is_named() -> None:
    import yaml  # noqa: PLC0415

    found = set()
    for path in sorted((INFRA / "ansible/roles").glob("*/*/*.yml")):
        if path.parent.name not in ("defaults", "vars"):
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for key, value in data.items() if isinstance(data, dict) else ():
            if PRODUCING.search(yaml.safe_dump(value)):
                found.add((str(path.relative_to(INFRA / "ansible/roles")), key))
    assert found == set(PRODUCERS)


def test_an_input_is_never_code_under_merge_or_outside_the_plays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ansible._internal._datatag._tags import Origin  # noqa: PLC0415 - ansible-core's tag

    play = MODULES["play"]
    default = Origin(path=str(INFRA / "ansible/roles/base/defaults/main.yml")).tag("{{ x }}")
    # Not a play: a data file at the top of ansible/, or one vars_files loaded.
    for name in ("component-sources.yml", "requirements.yml", "local.yml"):
        assert not play.from_code(Origin(path=str(INFRA / "ansible" / name)).tag("{{ x }}"))
    assert play.from_code(default)
    # hash_behaviour merge copies a role default's mapping with its origin.
    monkeypatch.setattr(play.constants, "DEFAULT_HASH_BEHAVIOUR", "merge")
    assert not play.from_code(default)


@pytest.mark.parametrize("machine", ["../../local", "lab/../x", "Lab1", "lab1\n"])
def test_a_machine_that_is_not_a_machine_name_is_refused(tmp_path: Path, machine: str) -> None:
    res = run_play(tmp_path, {"machine": machine}, {"host.yml": "ok: 1\n"})
    assert res.returncode != 0, res.stdout
    assert "machine: not a machine name" in res.stdout
    assert "after the check" not in res.stdout
