"""The files the installer writes."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from installer_testlib import public_key
from ruamel.yaml import YAML
from ruamel.yaml.representer import RoundTripRepresenter
from test_answers import full_answers

from pinka_installer import answers as answers_mod
from pinka_installer import apply, cli, hostvars, keys, people, state, validators, vault
from pinka_installer.answers import Answers, Researcher
from pinka_installer.paths import INFRA, Paths
from pinka_installer.tui import model

PASSWORD = "vault-password-for-tests"  # noqa: S105 - test fixture
SECRETS = vault.Provided(tailscale_authkey="authkey-placeholder")


def counter() -> vault.Callable[[], str]:  # type: ignore[name-defined]
    """A predictable secret generator."""
    numbers = iter(range(1000))
    return lambda: f"generated-{next(numbers)}"


def test_host_vars_from_the_example(repo: Paths) -> None:
    answers = full_answers()
    example = repo.example_host_vars.read_text(encoding="utf-8")
    text = hostvars.render(answers, None, example)
    assert text.startswith("# Machine configuration of pinka-lab")
    assert "Managed by pinka (ansible/inventory/host_vars/example-machine.yml)" not in text
    assert "# production | staging." in text  # the example's explanations stay
    values = hostvars.load(text)
    assert values["machine_name"] == "pinka-lab"
    assert values["incus_pool_device"] == values["incus_pool_device_confirm"]
    assert values["incus_pool_source"] == "device"
    assert "inference_remote_node" not in values  # a full node has no peer
    assert values["vllm_default_deployment"] is None
    assert values["backup_schedule"] == "*-*-* 03:00:00"
    url = "git@github.com:example-org/example-platform.git"
    assert values["platform"] == {
        "repo": url,
        "ref": "example-v0.1.0",
        "path": "release",
        "tag_prefix": "example-v",
    }
    assert values["content"] == {
        "cases": {"repo": url, "ref": "cases-v1", "path": "cases", "tag_prefix": "cases-v"}
    }
    assert values["require_signed_tags"] is True
    assert values["pinka_allowed_signers"] == ["researcher1@example.com ssh-ed25519 AAAAexample"]
    assert values["pinka_source_known_hosts"] == ["git.example.com ssh-ed25519 AAAAexample"]
    assert values["platform_settings"] == {"ctl": {"job": "tunecpu"}}
    assert values["gpu_arbiter"] == {"after_boot": "idle", "restore_after_training": False}
    assert values["training_caps"]["memory_max"] == "8G"
    assert values["images_blueprints"] == ["base", "web-nginx-flask"]
    assert "# The platform release to deploy (contract v2)" in text  # the example's comment
    assert values["expected"] == {"memory_gib": 22, "cpu_threads": 20}
    assert "tailscale_tag" not in values  # the lab mode's default applies


def test_host_vars_round_trip(repo: Paths) -> None:
    answers = full_answers().normalized()
    text = hostvars.render(answers, None, repo.example_host_vars.read_text(encoding="utf-8"))
    back = hostvars.to_answers(hostvars.load(text), Answers(researchers=answers.researchers))
    for section in (
        "machine",
        "resources",
        "storage",
        "gpu",
        "remote_access",
        "platform",
        "content",
        "source_trust",
        "platform_settings",
        "gpu_arbiter",
        "training_caps",
        "images_build",
    ):
        assert getattr(back, section) == getattr(answers, section), section
    assert back.backups.schedule == answers.backups.schedule
    assert back.backups.retention == answers.backups.retention
    # Without a platform, host_vars say so ({}), and nothing of one is read back.
    answers.platform = answers_mod.Source()
    text = hostvars.render(answers, text, "")
    assert hostvars.load(text)["platform"] == {}
    assert not hostvars.to_answers(hostvars.load(text), Answers()).has_platform


def test_host_vars_modify_keeps_comments_and_drops_unanswered(repo: Paths) -> None:
    answers = full_answers()
    first = hostvars.render(answers, None, repo.example_host_vars.read_text(encoding="utf-8"))
    edited = first.replace("lab_mode: production", "lab_mode: production  # decided by the PI")
    answers.resources.cpuset_services = answers.resources.cpuset_targets = ""
    answers.machine.power_policy = "never_sleep"
    second = hostvars.render(answers, edited, "")
    assert "# decided by the PI" in second
    assert "cpuset_services" not in second
    assert "power_policy: never_sleep" in second
    assert hostvars.render(answers, second, "") == second  # stable


def test_host_vars_close_only_with_consent(repo: Paths) -> None:
    # Pre-existing access: the keys are written only when
    # the owner consented, so group_vars' defaults (nothing closed) apply.
    answers = full_answers()
    first = hostvars.render(answers, None, repo.example_host_vars.read_text(encoding="utf-8"))
    values = hostvars.load(first)
    assert values["firewall_close_listeners"] == ["tcp/8080", "udp/5353"]
    assert values["firewall_close_install_path"] is True
    answers.remote_access.close_listeners = []
    answers.remote_access.close_install_path = False
    second = hostvars.render(answers, first, "")
    assert "firewall_close" not in second
    back = hostvars.to_answers(hostvars.load(second), Answers())
    assert (back.remote_access.close_listeners, back.remote_access.close_install_path) == (
        [],
        False,
    )


HOST_VARS = "ansible/inventory/host_vars/pinka-lab.yml"
READERS = {
    "pinka user": [
        sys.executable,
        "-c",
        "import sys; from pinka_lab import commands; "
        "print(*commands.researcher_entries(open(sys.argv[1]).read().splitlines())[2], sep='\\n')",
    ],
    "bootstrap": ["bash", "-c", '. bootstrap/lib/stages.sh; researcher_names "$1"', "bash"],
}


def names_in(path: Path) -> list[str]:
    """The researchers that the other readers of a host_vars file find, the same for each."""
    found = []
    for argv in READERS.values():
        done = subprocess.run(
            [*argv, str(path)],
            cwd=INFRA,
            env={**os.environ, "PYTHONPATH": f"{INFRA}/tools/pinka-lab:{INFRA}/preflight"},
            capture_output=True,
            text=True,
            check=True,
        )
        found.append(done.stdout.split())
    assert found[0] == found[1]
    return found[0]


def test_researchers_go_to_host_vars(repo: Paths) -> None:
    answers = full_answers()
    answers.researchers = [
        Researcher("researcher1", True, "Researcher, \"One\" {name: x} # 'a'"),
        Researcher("alice2", grafana=False),
    ]
    answers.researchers_removed = [f"former{n}" for n in range(40)]  # never wrapped
    text = hostvars.render(answers, None, repo.example_host_vars.read_text(encoding="utf-8"))
    path = repo.host_vars("pinka-lab")
    path.write_text(text, encoding="utf-8")
    assert names_in(path) == ["researcher1", "alice2"]
    assert f"\nresearchers_removed: [{', '.join(answers.researchers_removed)}]\n" in text
    now = people.current(repo, "pinka-lab")
    assert (now.researchers, now.removed) == (answers.researchers, answers.researchers_removed)
    assert yaml.safe_load(text)["researchers"][0]["display_name"] == (
        answers.researchers[0].display_name
    )
    assert hostvars.render(answers, text, "", now) == text  # stable
    assert people.conflicts(answers, now) == []


def test_researchers_are_read_as_ansible_reads_them(repo: Paths) -> None:
    path = repo.host_vars("pinka-lab")
    path.write_text(
        "researchers:\n  - {name: alice2, admin: no, grafana: off}\n  - {name: bob, admin: yes}\n"
        '  - {name: carol, admin: "yes"}\n',
        encoding="utf-8",
    )
    found = people.current(repo, "pinka-lab").researchers
    assert [(r.name, r.admin, r.grafana) for r in found] == [
        ("alice2", False, False),
        ("bob", True, True),
        ("carol", False, True),  # the play compares with true, which no string is
    ]
    shared = repo.group_vars_main.read_text(encoding="utf-8")
    shared = shared.replace("researchers_removed: []", "researchers_removed: [carol]")
    repo.group_vars_main.write_text(shared, encoding="utf-8")
    now = people.current(repo, "pinka-lab")  # each list from host_vars, else from group_vars
    assert (len(now.researchers), now.removed, now.inherited) == (3, ["carol"], False)
    assert [r.name for r in now.active] == ["alice2", "bob"]  # the play locks carol
    path.write_text("researchers:\nresearchers_removed: [dave]\n", encoding="utf-8")
    now = people.current(repo, "pinka-lab")
    assert (now.researchers, now.removed, now.inherited) == ([], ["dave"], False)
    assert now.known
    for text, message in (
        ("researchers: [alice2]\n", "researchers in .*host_vars/pinka-lab.yml must be a list"),
        ("researchers:\nresearchers_removed: a\n", "_removed in .*host_vars/.* must be a list"),
        ("researchers: [{name: a1}, {name: a1}]\n", "names somebody twice"),
        ("researchers: [{name: a1\n", "pinka-lab.yml cannot be read as YAML"),
    ):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(people.PeopleError, match=message):
            people.current(repo, "pinka-lab")


def test_modify_keeps_what_an_operator_wrote_about_researchers(repo: Paths) -> None:
    answers = full_answers()
    paths = repo.host_vars(answers.machine.name)
    text = hostvars.render(answers, None, repo.example_host_vars.read_text(encoding="utf-8"))
    text = re.sub(
        r"- \{name: researcher1, .*\}",
        "- {name: researcher1, admin: false, shell: /bin/zsh, keys_file: users/one.pub, room: 12}",
        text,
    ).replace("\nresearchers:\n", "\nresearchers:  # the PI decides\n")
    paths.write_text(text, encoding="utf-8")
    answers.researchers[0].admin = True
    answers.researchers.append(Researcher("alice2"))
    after = hostvars.render(answers, text, "", people.current(repo, answers.machine.name))
    assert "\nresearchers:  # the PI decides\n" in after
    assert (
        "- {name: researcher1, admin: true, shell: /bin/zsh, keys_file: users/one.pub, "
        "display_name: " in after
    )
    assert "room: 12}" in after
    paths.write_text(after, encoding="utf-8")
    assert names_in(paths) == ["researcher1", "researcher2", "alice2"]
    before, rest = hostvars.load(text), hostvars.load(after)
    assert {k: v for k, v in before.items() if k != "researchers"} == {
        k: v for k, v in rest.items() if k != "researchers"
    }
    answers.researchers = answers.researchers[2:]  # a shorter list
    fewer = hostvars.render(answers, after, "", people.current(repo, answers.machine.name))
    assert fewer.count("\n") == after.count("\n") - 2 and "# the PI decides" in fewer


def earlier_version(repo: Paths) -> str:
    """Write a list into group_vars, which git tracks, as earlier versions did."""
    shared = repo.group_vars_main.read_text(encoding="utf-8")
    shared = re.sub(r"  - \{name: researcher3,.*\n", "", shared)
    shared = shared.replace(
        "bash, keys_file: users/researcher1", "zsh, room: 12, keys_file: users/1"
    )
    shared = shared.replace("researchers_removed: []", "researchers_removed: [former1]")
    repo.group_vars_main.write_text(shared, encoding="utf-8")
    return shared


def test_the_list_of_an_earlier_version_is_taken_over(repo: Paths) -> None:
    now = people.current(repo, "pinka-lab")
    assert (now.researchers, now.inherited) == ([], False)  # the placeholders are nobody
    shared = earlier_version(repo)
    found = model.existing_answers(repo, "pinka-lab")  # what the TUI shows
    assert [r.name for r in found.researchers] == ["researcher1", "researcher2"]
    assert found.researchers_removed == ["former1"]
    answers = full_answers()
    answers.researchers, answers.researchers_removed = found.researchers, []
    plan = apply.plan(answers, repo, SECRETS, PASSWORD)
    assert [w for w in plan.warnings if "no longer counts" in w]
    plan.write()
    assert repo.group_vars_main.read_text(encoding="utf-8") == shared  # never touched
    now = people.current(repo, "pinka-lab")
    assert (now.researchers, now.removed) == (found.researchers, ["former1"])  # still locked
    assert now.entries["researcher1"]["shell"] == "/bin/zsh"
    assert now.entries["researcher1"]["room"] == 12
    assert not now.inherited
    plan = apply.plan(answers, repo, SECRETS, PASSWORD)
    assert not [w for w in plan.warnings if "no longer counts" in w]


def apply_answers(repo: Paths, tmp_path: Path, answers: Answers) -> int:
    """``apply --answers``, as bootstrap runs it."""
    file = tmp_path / "answers.yml"
    file.write_text(answers_mod.dumps(answers), encoding="utf-8")
    password = tmp_path / "password"
    password.write_text(PASSWORD, encoding="utf-8")
    password.chmod(0o600)
    argv = ["--infra", str(repo.infra), "apply", "--answers", str(file)]
    return cli.main([*argv, "--vault-password-file", str(password)])


def plain_answers() -> Answers:
    """Answers that need no platform release and no provided secret."""
    answers = full_answers()
    answers.platform, answers.content = answers_mod.Source(), {}
    answers.platform_settings = {}
    answers.secrets.platform = {}
    answers.researchers_removed = []
    return answers


def test_applying_answers_leaves_the_checkout_clean(repo: Paths, tmp_path: Path) -> None:
    # Bootstrap refuses a checkout with changed files: the files an installation
    # writes must all be ones that git ignores.
    shutil.copy2(INFRA / ".gitignore", repo.infra / ".gitignore")
    git = ["git", "-C", str(repo.infra), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for argv in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "as published"]):
        subprocess.run([*git, *argv], check=True)
    assert apply_answers(repo, tmp_path, plain_answers()) == cli.EXIT_OK
    assert repo.host_vars("pinka-lab").is_file()
    status = [*git, "status", "--porcelain", "--untracked-files=normal"]
    assert subprocess.run(status, capture_output=True, text=True, check=True).stdout == ""


def test_modify_mode_never_brings_back_who_was_locked(repo: Paths) -> None:
    answers = plain_answers()
    apply.plan(answers, repo, SECRETS, PASSWORD).write()
    host_vars = repo.host_vars("pinka-lab")
    text = host_vars.read_text(encoding="utf-8")
    start = text.index("researchers:\n")
    for lists, active, locked in (
        ("researchers:\nresearchers_removed: [researcher1]\n", [], ["researcher1"]),
        (
            "researchers:\n  - {name: researcher1}\n  - {name: researcher2}\n"
            "researchers_removed: [researcher1]\n",
            ["researcher2"],
            ["researcher1"],
        ),
    ):
        host_vars.write_text(text[:start] + lists, encoding="utf-8")
        found = model.existing_answers(repo, "pinka-lab")
        assert [r.name for r in found.researchers] == active
        assert found.researchers_removed == locked
    # Without a list, the answers file's stays, but a lock is never lost.
    host_vars.write_text(text[:start] + "researchers_removed: [researcher2]\n", encoding="utf-8")
    found = model.existing_answers(repo, "pinka-lab")
    assert [r.name for r in found.researchers] == ["researcher1"]
    assert found.researchers_removed == ["researcher2"]
    # Older answers, such as a resumed session's: the Review screen shows what they give back.
    warnings = apply.plan(answers, repo, SECRETS, PASSWORD).warnings
    assert [w for w in warnings if w.startswith("researcher2 is locked on this machine")]


def test_a_list_that_cannot_be_read_stops_with_its_file(
    repo: Paths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.host_vars("pinka-lab").write_text("researchers: [alice2]\n", encoding="utf-8")
    assert apply_answers(repo, tmp_path, plain_answers()) == cli.EXIT_ACTION
    error = capsys.readouterr().err
    assert "researchers in ansible/inventory/host_vars/pinka-lab.yml must be a list of" in error
    assert repo.host_vars("pinka-lab").read_text(encoding="utf-8") == "researchers: [alice2]\n"


def test_a_replay_checks_the_list_of_an_earlier_version_too(
    repo: Paths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier_version(repo)
    answers = plain_answers()
    answers.researchers[1].name = "former1"
    assert apply_answers(repo, tmp_path, answers) == cli.EXIT_ACTION
    error = capsys.readouterr().err
    assert "former1 is locked on this machine" in error
    assert "researcher2 is a researcher on this machine (ansible/group_vars/all/main.yml)" in error
    assert not repo.host_vars("pinka-lab").exists()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            ("  - {name: researcher2,", "  - {name: alice2,"),
            f"alice2 is a researcher on this machine ({HOST_VARS})",
        ),
        (("admin: true,", "admin: false,"), "researcher1 has admin: false on this machine"),
        (
            ("name: researcher1, admin: true,", "name: researcher1, admin: true, grafana: no,"),
            f"researcher1 has grafana: false on this machine ({HOST_VARS}), and grafana: true in",
        ),
        (
            ("researchers_removed: []", "researchers_removed: [researcher2]"),
            "researcher2 is locked on this machine",
        ),
    ],
)
def test_a_replay_never_undoes_a_change_of_the_researchers(
    repo: Paths,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    change: tuple[str, str],
    message: str,
) -> None:
    answers = plain_answers()
    assert apply_answers(repo, tmp_path, answers) == cli.EXIT_OK
    assert apply_answers(repo, tmp_path, answers) == cli.EXIT_OK  # the same again
    host_vars = repo.host_vars("pinka-lab")
    text = host_vars.read_text(encoding="utf-8")
    assert text.count(change[0]) == 1
    host_vars.write_text(text.replace(*change), encoding="utf-8")
    edited = host_vars.read_text(encoding="utf-8")
    capsys.readouterr()
    assert apply_answers(repo, tmp_path, answers) == cli.EXIT_ACTION
    assert message in capsys.readouterr().err
    assert host_vars.read_text(encoding="utf-8") == edited  # nothing written


@pytest.mark.parametrize("machine", ["pinka-new", "pinka-old"])
def test_a_replay_under_another_machine_name_undoes_nothing_either(
    repo: Paths,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    machine: str,
) -> None:
    # The accounts are those of the lab installed here, whatever the answers call the machine.
    monkeypatch.setattr(Paths, "installed_machine", lambda _self: "pinka-lab")
    repo.host_vars("pinka-lab").write_text(
        "researchers:\n  - {name: alice2, admin: true}\n  - {name: researcher1, "
        "admin: no, shell: /bin/zsh}\n"
        "  - {name: researcher2, grafana: no}\nresearchers_removed: [former1]\n",
        encoding="utf-8",
    )
    # An old list in group_vars is not in force on this host: nobody of it is asked about.
    shared = earlier_version(repo).replace("{name: researcher2,", "{name: stale1,")
    repo.group_vars_main.write_text(shared, encoding="utf-8")
    old = repo.host_vars("pinka-old")  # a name the machine had once
    lines = "researchers:\n  - {name: bob3}\n  - {name: researcher1, admin: true}\n"
    old.write_text(f"{lines}researchers_removed: [alice2, former2]\n", encoding="utf-8")
    answers = plain_answers()
    answers.machine.name = machine
    answers.researchers = [
        Researcher("researcher1", admin=True),
        Researcher("researcher2"),
        Researcher("former1"),
    ]
    assert apply_answers(repo, tmp_path, answers) == cli.EXIT_ACTION
    found = capsys.readouterr().err
    lab = "(ansible/inventory/host_vars/pinka-lab.yml)"
    wanted = [
        f"former1 is locked on this machine {lab}, and active in the answers",
        f"researcher1 has admin: false on this machine {lab}, and admin: true in the answers",
        f"researcher2 has grafana: false on this machine {lab}, and grafana: true in the answers",
        f"alice2 is a researcher on this machine {lab}, and in neither list of the answers",
    ]
    if machine == "pinka-old":  # the answers would replace this list
        other = "(ansible/inventory/host_vars/pinka-old.yml)"
        wanted.append(
            f"bob3 is a researcher on this machine {other}, and in neither list of the answers"
        )
    assert [line[2:] for line in found.splitlines() if " on this machine " in line] == wanted
    assert old.read_text(encoding="utf-8").startswith(lines)
    assert not repo.host_vars("pinka-new").exists()
    # The same people, without what nobody may get back: who was locked stays so.
    answers.researchers = [Researcher("alice2", admin=True), Researcher("researcher1")]
    answers.researchers += [Researcher("researcher2", grafana=False), Researcher("bob3")]
    assert apply_answers(repo, tmp_path, answers) == cli.EXIT_OK
    written = yaml.safe_load(repo.host_vars(machine).read_text(encoding="utf-8"))
    assert "former1" in written["researchers_removed"]
    assert ("former2" in written["researchers_removed"]) == (machine == "pinka-old")
    assert written["researchers"][1]["shell"] == "/bin/zsh"


def test_answers_that_lock_somebody_say_so(repo: Paths) -> None:
    answers = plain_answers()
    apply.plan(answers, repo, SECRETS, PASSWORD).write()
    answers.researchers_removed = [answers.researchers.pop().name]
    warnings = apply.plan(answers, repo, SECRETS, PASSWORD).warnings
    assert "researcher2 is active on this machine and gets locked" in warnings


def test_the_lists_are_read_as_ansible_reads_them(repo: Paths) -> None:
    text = (
        "researchers:\n  - {name: a1, admin: y, grafana: n}\n"
        "  - {name: a2, admin: Yes, grafana: Off}\n"
        "  - {name: a3, admin: 'yes', grafana: 'no'}\n  - {name: a4, admin: 1, grafana: 0}\n"
    )
    repo.host_vars("pinka-lab").write_text(text, encoding="utf-8")
    found = people.current(repo, "pinka-lab").researchers
    plain = yaml.safe_load(text)["researchers"]  # the play: admin "is true", grafana by its truth
    assert [(r.admin, r.grafana) for r in found] == [
        (r["admin"] is True, bool(r["grafana"])) for r in plain
    ]
    assert [r.admin for r in found] == [False, True, False, False]
    assert [r.grafana for r in found] == [True, False, True, False]


def test_postgres_roles_come_from_the_release(repo: Paths) -> None:
    # The platform's roles are known only from its release: the vault
    # example shows their shape with placeholders, and the installer generates
    # them only from the release's inspection (release.Needs).
    example = YAML(typ="safe").load(repo.vault_example.read_text(encoding="utf-8"))
    assert list(example["vault_postgres_passwords"]) == [
        "<platform>_<service>",
        "<platform>_migrator",
        "<platform>_reader",
        "<platform>_grafana",
    ]
    assert vault.postgres_roles(repo.postgres_defaults) == []


def test_vault_build_generates_once_and_keeps_existing(repo: Paths) -> None:
    roles = vault.postgres_roles(repo.postgres_defaults)
    answers = full_answers()
    first = vault.build(
        answers, None, vault.Provided(), roles, counter(), platform_secrets=("ctl.api-token",)
    )
    data = first.data
    assert list(data) == list(vault.ORDER)
    assert data["vault_platform_secrets"] == {"ctl": {"api-token": "generated-0"}}
    assert set(data["vault_postgres_passwords"]) == set(roles)
    assert set(data["vault_grafana_user_passwords"]) == {"researcher1"}  # researcher2: no Grafana
    assert data["vault_restic_repository"] == "sftp:backup@backup.example.com:/srv/restic/pinka-lab"
    assert data["vault_tailscale_authkey"] == ""  # interactive login
    assert first.shown_once == [("restic password", data["vault_restic_password"])]
    answers.researchers.append(Researcher("alice2", grafana=True))
    second = vault.build(answers, data, vault.Provided(), roles, counter())
    assert second.generated == ["vault_grafana_user_passwords.alice2"]
    assert second.shown_once == []
    for key in (
        "vault_postgres_passwords",
        "vault_grafana_admin_password",
        "vault_restic_password",
    ):
        assert second.data[key] == data[key]


def test_vault_platform_secrets_from_the_release(repo: Paths) -> None:
    # One secret per name the manifest gives: provided (TUI or environment),
    # kept, or generated unless the answers call it provided.
    answers = full_answers()  # ctl.api-token: generate, ctl.webhook: provided
    keys = ("ctl.api-token", "ctl.webhook")
    roles = ["example_ctl", "example_migrator"]
    with pytest.raises(vault.VaultError, match="PINKA_SECRET_PLATFORM_CTL_WEBHOOK"):
        vault.build(answers, None, vault.Provided(), roles, counter(), platform_secrets=keys)
    environ = {"PINKA_SECRET_PLATFORM_CTL_WEBHOOK": "hook-secret", "PINKA_SECRET_X": "y"}
    provided = vault.Provided.from_environment(environ, keys)
    assert provided.platform == {"ctl.webhook": "hook-secret"}
    built = vault.build(answers, None, provided, roles, counter(), platform_secrets=keys)
    assert built.data["vault_platform_secrets"] == {
        "ctl": {"api-token": "generated-2", "webhook": "hook-secret"}
    }
    assert set(built.data["vault_postgres_passwords"]) == set(roles)
    assert "vault_platform_secrets.ctl.api-token" in built.generated
    assert "hook-secret" not in repr(provided)  # never shown
    again = vault.build(
        answers, built.data, vault.Provided(), roles, counter(), platform_secrets=keys
    )
    assert again.data == built.data and again.generated == []


def test_vault_provided_secrets(repo: Paths) -> None:
    roles = vault.postgres_roles(repo.postgres_defaults)
    answers = full_answers()
    answers.remote_access.tailscale_login = "auth_key"
    with pytest.raises(vault.VaultError, match="PINKA_SECRET_TAILSCALE_AUTHKEY"):
        vault.build(answers, None, vault.Provided(), roles)
    answers.secrets.grafana_admin = "provided"
    provided = vault.Provided(tailscale_authkey="authkey-placeholder")
    provided.grafana_admin_password = "short"  # noqa: S105 - test fixture
    with pytest.raises(vault.VaultError, match="8 or more"):
        vault.build(answers, None, provided, roles)
    provided.grafana_admin_password = "long-enough-admin"  # noqa: S105 - test fixture
    built = vault.build(answers, None, provided, roles)
    assert built.data["vault_grafana_admin_password"] == provided.grafana_admin_password
    assert built.data["vault_tailscale_authkey"] == "authkey-placeholder"
    assert "authkey-placeholder" not in repr(provided)  # never in logs or tracebacks
    env = vault.Provided.from_environment({"PINKA_SECRET_HF_TOKEN": "hf-placeholder"})
    assert env.values() == ["hf-placeholder"]


def test_vault_encryption_round_trip() -> None:
    data = {"vault_grafana_admin_password": "x" * 12, "vault_postgres_passwords": {"a": "b"}}
    text = vault.encrypt(data, PASSWORD)
    assert text.startswith("$ANSIBLE_VAULT;1.1;AES256")
    assert "x" * 12 not in text
    assert vault.decrypt(text, PASSWORD) == data
    with pytest.raises(vault.VaultError, match="wrong vault password"):
        vault.decrypt(text, "not-the-password")


def test_plan_writes_everything_and_is_idempotent(repo: Paths) -> None:
    answers = full_answers()
    key = keys.check(public_key(), use_ssh_keygen=False)
    plan = apply.plan(answers, repo, SECRETS, PASSWORD, {"researcher1": key})
    names = [c.path.relative_to(repo.infra).as_posix() for c in plan.changes]
    assert names == [
        "ansible/inventory/host_vars/pinka-lab.yml",
        "users/researcher1.pub",
        "ansible/group_vars/all/vault.yml",
        "installer-answers/pinka-lab.yml",
    ]
    assert plan.warnings == [
        "no SSH key file users/researcher2.pub: researcher2 gets no SSH access"
    ]
    vault_change = plan.changes[2]
    review = vault_change.diff(repo.infra)
    assert "(encrypted)" in review and "+ vault_restic_password (generated)" in review
    assert plan.shown_once[0][1] not in review
    assert plan.changes[0].diff(repo.infra).startswith("--- /dev/null")
    written = plan.write()
    assert len(written) == 4
    assert (repo.vault.stat().st_mode & 0o777) == 0o600
    again = apply.plan(answers, repo, SECRETS, PASSWORD, {"researcher1": key})
    assert [c.path for c in again.changes if c.changed] == []
    assert again.changes[2].summary == ["no secret changes"]


def test_written_files_do_not_depend_on_what_the_process_wrote_before(repo: Paths) -> None:
    # Every round-trip writer writes null out with its own representer. One registered on
    # ruamel's RoundTripRepresenter class would change what every later writer of the same
    # process writes: a TUI that planned the files twice and a replay in a fresh process
    # would disagree.
    assert RoundTripRepresenter.yaml_representers[type(None)] is RoundTripRepresenter.represent_none
    answers = full_answers()
    example = repo.example_host_vars.read_text(encoding="utf-8")
    first = hostvars.render(answers, None, example), answers_mod.dumps(answers)
    assert "\nvllm_default_deployment: null " in first[0]
    assert (hostvars.render(answers, None, example), answers_mod.dumps(answers)) == first
    assert RoundTripRepresenter.yaml_representers[type(None)] is RoundTripRepresenter.represent_none


def test_plan_needs_the_right_vault_password(repo: Paths) -> None:
    answers = full_answers()
    apply.plan(answers, repo, SECRETS, PASSWORD).write()
    with pytest.raises(vault.VaultError):
        apply.plan(answers, repo, SECRETS, "wrong-password")


def test_stored_vault_password_is_root_only(repo: Paths) -> None:
    answers = full_answers()
    answers.secrets.store_vault_password = True
    plan = apply.plan(answers, repo, SECRETS, PASSWORD)
    stored = plan.changes[-1]
    assert (stored.path, stored.mode, stored.chown, stored.secret) == (
        repo.stored_vault_pass,
        0o600,
        False,
        True,
    )


def test_split_smt_cores_are_a_warning(repo: Paths) -> None:
    answers = full_answers()
    services, targets = answers.resources.cpuset_services, answers.resources.cpuset_targets
    first = min(validators.parse_cpuset(services))
    last = max(validators.parse_cpuset(targets))
    split = [frozenset({first, last})]
    plan = apply.plan(answers, repo, SECRETS, PASSWORD, smt_cores=split)
    assert any(w.startswith("SMT siblings of one core are split") for w in plan.warnings)
    together = [frozenset({first, first + 1})]
    plan = apply.plan(answers, repo, SECRETS, PASSWORD, smt_cores=together)
    assert not any("SMT" in w for w in plan.warnings)


def test_files_go_to_the_invoking_user(repo: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int, int]] = []
    monkeypatch.setenv("SUDO_UID", "1000")
    monkeypatch.setenv("SUDO_GID", "1000")
    monkeypatch.setattr(os, "chown", lambda p, u, g: calls.append((str(p), u, g)))
    apply.plan(full_answers(), repo, SECRETS, PASSWORD).write()
    owned = {
        Path(p).name.lstrip(".").removesuffix(".tmp") for p, u, g in calls if (u, g) == (1000, 1000)
    }
    assert {"installer-answers", "pinka-lab.yml", "vault.yml"} <= owned


def test_read_password_file(tmp_path: Path) -> None:
    path = tmp_path / "vault-pass"
    path.write_text("secret-line\nignored\n", encoding="utf-8")
    path.chmod(0o600)
    assert apply.read_password_file(path) == "secret-line"
    path.chmod(0o644)
    with pytest.raises(vault.VaultError, match="chmod 600"):
        apply.read_password_file(path)
    path.write_text("", encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(vault.VaultError, match="empty"):
        apply.read_password_file(path)


def test_cli_describe_reports_the_mok_consent(
    repo: Paths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    loaded = answers_mod.load(repo.infra / "tests" / "answers" / "ci.yml")
    loaded.gpu.install_driver = "auto"
    loaded.gpu.accept_mok_enrollment = True
    path = tmp_path / "answers.yml"
    path.write_text(answers_mod.dumps(loaded), encoding="utf-8")
    assert "accept_mok_enrollment: true" in path.read_text(encoding="utf-8")
    base = ["--infra", str(repo.infra)]
    assert cli.main([*base, "describe", "--answers", str(path)]) == 0
    assert "accept_mok_enrollment=true" in capsys.readouterr().out.splitlines()
    text = path.read_text(encoding="utf-8")  # consent without auto is a contradiction
    path.write_text(text.replace("install_driver: auto", "install_driver: manual"), "utf-8")
    assert cli.main([*base, "describe", "--answers", str(path)]) == 1
    assert "gpu/accept_mok_enrollment" in capsys.readouterr().err


def test_cli_apply_replays_the_ci_answers(
    repo: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    password = tmp_path / "vault-pass"
    password.write_text(PASSWORD + "\n", encoding="utf-8")
    password.chmod(0o600)
    answers = repo.infra / "tests" / "answers" / "ci.yml"
    base = ["--infra", str(repo.infra)]
    assert cli.main([*base, "describe", "--answers", str(answers)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "machine=ci-placeholder",
        "mode=fresh",
        "snapshot=",
        "accept_mok_enrollment=false",
    ]
    replay = [*base, "apply", "--answers", str(answers), "--vault-password-file", str(password)]
    monkeypatch.delenv("PINKA_SECRET_TAILSCALE_AUTHKEY", raising=False)
    assert cli.main(replay) == 1
    assert "PINKA_SECRET_TAILSCALE_AUTHKEY" in capsys.readouterr().err
    monkeypatch.setenv("PINKA_SECRET_TAILSCALE_AUTHKEY", "authkey-placeholder")
    assert cli.main(replay) == 0
    out = capsys.readouterr().out
    assert "wrote ansible/inventory/host_vars/ci-placeholder.yml" in out
    assert "authkey-placeholder" not in out
    assert "keep a copy outside this host" in out  # the restic password was generated
    restic = vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD)[
        "vault_restic_password"
    ]
    assert restic not in out
    assert cli.main(replay) == 0
    assert "nothing to change" in capsys.readouterr().out
    assert cli.main([*replay, "--machine", "other"]) == 1
    data = vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD)
    assert data["vault_tailscale_authkey"] == "authkey-placeholder"


def test_cli_rejects_bad_answers(
    repo: Paths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yml"
    bad.write_text("schema_version: 1\n", encoding="utf-8")
    assert cli.main(["--infra", str(repo.infra), "validate", "--answers", str(bad)]) == 1
    assert "cannot be used" in capsys.readouterr().err
    assert cli.main(["--infra", str(repo.infra), "validate", "--answers", str(tmp_path / "x")]) == 1


def test_resume_state(tmp_path: Path) -> None:
    path = tmp_path / "installer" / "state.json"
    assert state.load(path) is None
    saved = state.State(screen="storage", answers={"mode": "fresh"}, phases_done=["preflight"])
    state.save(saved, path)
    assert (path.stat().st_mode & 0o777) == 0o600
    assert state.load(path) == saved
    path.write_text('{"schema_version": 99}', encoding="utf-8")
    assert state.load(path) is None
    state.clear(path)
    assert not path.exists()


def test_the_resume_state_is_not_written_with_a_control_character(tmp_path: Path) -> None:
    path = tmp_path / "installer" / "state.json"
    good = state.State(screen="storage", answers={"mode": "fresh"})
    state.save(good, path)
    before = path.read_bytes()
    bad = state.State(screen="platform", answers={"platform_settings": {"job": "a\x1bb"}})
    with pytest.raises(ValueError, match=r"answers/platform_settings/job: holds a control"):
        state.save(bad, path)
    assert path.read_bytes() == before  # the earlier state stays


def test_a_secret_with_a_control_character_is_refused_by_name(repo: Paths) -> None:
    answers = full_answers()  # ctl.webhook: provided
    keys = ("ctl.api-token", "ctl.webhook")
    roles = ["example_ctl"]
    environ = {
        "PINKA_SECRET_PLATFORM_CTL_WEBHOOK": "hook-secret\r",  # an env file with CRLF
        "PINKA_SECRET_GRAFANA_ADMIN_PASSWORD": "good-pass\twith-tab",
    }
    provided = vault.Provided.from_environment(environ, keys)
    with pytest.raises(vault.VaultError) as raised:
        vault.build(answers, None, provided, roles, counter(), platform_secrets=keys)
    message = str(raised.value)
    assert "vault_platform_secrets/ctl/webhook: holds a control character (U+000D at 11)" in message
    assert "hook-secret" not in message and "good-pass" not in message
    # An existing vault's value too.
    existing = {"vault_hf_token": "hf_abc\x1b"}
    good = vault.Provided.from_environment({"PINKA_SECRET_PLATFORM_CTL_WEBHOOK": "w"}, keys)
    with pytest.raises(
        vault.VaultError, match=r"vault_hf_token: holds a control character \(U\+001B at 6\)"
    ):
        vault.build(answers, existing, good, roles, counter(), platform_secrets=keys)
